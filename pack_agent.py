#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pack_agent.py - Package an agent into a portable dsh mode (preset) repository.

The packaged repo is itself a dsh preset. Installing it on another machine is as
simple as:

    git clone --depth 1 <repo-url> ~/.dsh/.agent-presets/<id>

or running the generated `install.sh`.

Sources supported:
  * dsh preset           --from-dsh <preset-id>
  * Claude Code          auto-detects ~/.claude.json, ~/.claude/skills, CLAUDE.md
  * Codex                auto-detects ~/.codex/config.toml, memory, skills
  * Generic / other      use a JSON/YAML manifest (--manifest)

By default (--source auto) the tool merges everything it can detect on the
current machine. Use --source to restrict to one family.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is required: pip install pyyaml")

# ---------------------------------------------------------------------------
# YAML helpers: preserve dsh's !!js expressions while editing compositions.
# ---------------------------------------------------------------------------

class JSExpr(str):
    """A string that should be emitted with the YAML !!js tag."""


class PreserveJSLoader(yaml.SafeLoader):
    pass


class PreserveJSDumper(yaml.SafeDumper):
    pass


def _js_constructor(loader: PreserveJSLoader, tag_suffix: str, node):
    if isinstance(node, yaml.ScalarNode):
        return JSExpr(loader.construct_scalar(node))
    return loader.construct_object(node, deep=True)


def _js_representer(dumper: PreserveJSDumper, data: JSExpr):
    return dumper.represent_scalar("tag:yaml.org,2002:js", str(data))


PreserveJSLoader.add_multi_constructor("tag:yaml.org,2002:js", _js_constructor)
PreserveJSDumper.add_representer(JSExpr, _js_representer)


def load_yaml_preserve(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.load(f, Loader=PreserveJSLoader)


def dump_yaml_preserve(data, path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(
            data,
            f,
            Dumper=PreserveJSDumper,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )


def dumps_yaml_preserve(data) -> str:
    """Like dump_yaml_preserve but returns the YAML text (used by --verbose)."""
    import io

    buf = io.StringIO()
    yaml.dump(
        data,
        buf,
        Dumper=PreserveJSDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Secret detection / redaction
# ---------------------------------------------------------------------------

# Secret-ish key names. The non-alphanumeric boundary guards keep compound
# keys such as `maxTokens` or `tokenUsage` from being treated as secrets while
# still matching `token`, `GITHUB_TOKEN`, `X-Api-Key`, `client_secret`, ...
SECRET_KEY_RE = re.compile(
    r"(^|[^a-z0-9])"
    r"(token|secret|password|passwd|key|credential|api[_-]?key|apikey|"
    r"access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"authorization|auth|private[_-]?key|session[_-]?key|"
    r"signing[_-]?key|encryption[_-]?key)"
    r"([^a-z0-9]|$)",
    re.IGNORECASE,
)

SECRET_VALUE_RE = re.compile(
    r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"glpat-[A-Za-z0-9_-]{20,}|"
    r"sk-(?:ant|proj|or|svcacct)?[-_]?[A-Za-z0-9_-]{16,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|"
    r"Bearer\s+[A-Za-z0-9._~+/=-]+)",
    re.IGNORECASE,
)

# Keys whose scalar values must never be treated as secrets just because they
# are long and token-looking (server names, commands, URLs, ...).
_NON_SECRET_VALUE_KEYS = {
    "name", "servername", "id", "command", "url", "transport",
    "cwd", "type", "path", "args", "arg", "env", "headers",
}

# Values that are obviously not secrets
_NON_SECRET_VALUE_RE = re.compile(
    r"^(true|false|yes|no|on|off|none|null|undefined|\d+|\d+\.\d+)$",
    re.IGNORECASE,
)


def _is_secret_key(key: str) -> bool:
    return bool(SECRET_KEY_RE.search(key))


def _is_secret_value(value: str) -> bool:
    if not isinstance(value, str):
        return False
    if _NON_SECRET_VALUE_RE.match(value.strip()):
        return False
    if SECRET_VALUE_RE.search(value):
        return True
    # Heuristic for keys that do not look like a token field but hold one:
    # a long, whitespace-free, mixed alphanumeric-ish string is almost
    # certainly a credential rather than prose or a path.
    stripped = value.strip()
    if (
        len(stripped) >= 24
        and re.fullmatch(r"[A-Za-z0-9_.~+/-]{24,}", stripped)
        and re.search(r"[A-Za-z]", stripped)
        and re.search(r"\d", stripped)
    ):
        return True
    return False


def _is_secret_scalar(key: str, value) -> bool:
    """Redaction decision for one scalar: key name wins, then value shape."""
    if _is_secret_key(key):
        return True
    if key.lower() in _NON_SECRET_VALUE_KEYS:
        return False
    return _is_secret_value(value)


def _env_name(server: str, key: str) -> str:
    clean_server = re.sub(r"[^A-Za-z0-9]+", "_", server).strip("_").upper()
    clean_key = re.sub(r"[^A-Za-z0-9]+", "_", key).strip("_").upper()
    if clean_server and clean_key.startswith(clean_server):
        clean = clean_key
    else:
        clean = f"{clean_server}_{clean_key}" if clean_server else clean_key
    return f"AGENT_MCP_{clean}"


def _redact_scalar(server: str, key: str, value):
    """Return (new_value, env_var_or_None)."""
    if isinstance(value, str) and _is_secret_scalar(key, value):
        env = _env_name(server, key)
        return (JSExpr(f"process.env.{env}"), env)
    return (value, None)


def redact_mcp_config(server_name: str, config: dict) -> tuple[dict, dict]:
    """Return (redacted_config, {env_var: description})."""
    out = {}
    env_vars: dict[str, str] = {}
    for key, value in config.items():
        if isinstance(value, dict):
            # env / headers are dicts of strings
            new_dict = {}
            for k, v in value.items():
                if isinstance(v, str) and _is_secret_scalar(k, v):
                    env = _env_name(server_name, k)
                    new_dict[k] = JSExpr(f"process.env.{env}")
                    env_vars[env] = f"{server_name} MCP {key}.{k}"
                else:
                    new_dict[k] = v
            out[key] = new_dict
        elif isinstance(value, list):
            out[key] = [_redact_scalar(server_name, key, v)[0] for v in value]
        else:
            new_value, env = _redact_scalar(server_name, key, value)
            if env:
                env_vars[env] = f"{server_name} MCP {key}"
            out[key] = new_value
    return out, env_vars


def load_toml(path: Path) -> dict:
    """Read a TOML file across Python versions (3.11+ or tomli)."""
    try:
        import tomllib
    except ImportError:
        try:
            import tomli
        except ImportError:
            raise RuntimeError(
                "TOML support needs Python 3.11+ or `pip install tomli` "
                f"(needed for {path})"
            ) from None
        with open(path, "rb") as f:
            return tomli.load(f)
    with open(path, "rb") as f:
        return tomllib.load(f)


def safe_out_path(base: Path, rel: str) -> Path:
    """Resolve a manifest/CLI relative destination without path traversal."""
    base = base.resolve()
    rel = rel.replace("\\", "/").strip()
    if not rel or rel.startswith("/") or "\x00" in rel:
        raise ValueError(f"invalid destination path: {rel!r}")
    parts = [seg for seg in rel.split("/") if seg not in ("", ".")]
    if any(seg == ".." for seg in parts):
        raise ValueError(f"destination may not escape output directory: {rel!r}")
    target = (base.joinpath(*parts)).resolve()
    if os.path.commonpath([str(base), str(target)]) != str(base):
        raise ValueError(f"destination escapes output directory: {rel!r}")
    return target


def _local_prefixes() -> list[str]:
    """Machine-local path prefixes (computed lazily; `home()` is defined later)."""
    prefixes = [
        str(home()),
        str(Path("/usr/local").resolve()),
        str(Path("/opt/homebrew").resolve()),
        str(Path("/opt/local").resolve()),
    ]
    if sys.platform == "win32":
        prefixes.append(str(Path(os.environ.get("USERPROFILE", "")).resolve()))
        prefixes.append(str(Path(os.environ.get("LOCALAPPDATA", "")).resolve()))
    return prefixes


def _under_local_prefix(value: str) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    p = Path(value).expanduser()
    if not p.is_absolute():
        return False
    try:
        resolved = str(p.resolve())
    except Exception:
        resolved = str(p.absolute())
    return any(
        resolved == prefix or resolved.startswith(prefix + os.sep)
        for prefix in _local_prefixes()
    )


def _is_local_mcp(cfg: dict) -> bool:
    """True when an MCP server is machine-local (not portable to another box)."""
    if _under_local_prefix(cfg.get("command")) or _under_local_prefix(cfg.get("cwd")):
        return True
    url = str(cfg.get("url") or "")
    return url.startswith(
        ("http://localhost", "https://localhost", "http://127.0.0.1", "http://[::1]", "http://0.0.0.0")
    )


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def home(*parts: str) -> Path:
    return Path(os.path.expanduser("~")).joinpath(*parts)


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def copy_tree(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True)
    else:
        ensure_dir(dst.parent)
        shutil.copy2(src, dst)


# ---------------------------------------------------------------------------
# Source discovery: dsh
# ---------------------------------------------------------------------------

def find_dsh_system_presets() -> list[Path]:
    candidates = [
        home(".local", "lib", "node_modules", "@deepseek-ai", "dsh", "config", "agent-presets"),
        Path("/usr/local/lib/node_modules/@deepseek-ai/dsh/config/agent-presets"),
        Path("/opt/homebrew/lib/node_modules/@deepseek-ai/dsh/config/agent-presets"),
    ]
    dsh_bin = shutil.which("dsh")
    if dsh_bin:
        real = Path(os.path.realpath(dsh_bin)).resolve()
        # .../bin/dsh -> .../lib/node_modules/@deepseek-ai/dsh/lib/bin.js
        # config is at .../lib/node_modules/@deepseek-ai/dsh/config/agent-presets
        p = real.parent.parent.parent / "config" / "agent-presets"
        candidates.append(p)
    seen = set()
    result = []
    for p in candidates:
        p = p.resolve()
        if p.is_dir() and p not in seen:
            seen.add(p)
            result.append(p)
    return result


def find_dsh_preset_dir(preset_id: str) -> Path | None:
    user_dir = home(".dsh", ".agent-presets", preset_id)
    if user_dir.is_dir():
        return user_dir
    for root in find_dsh_system_presets():
        p = root / preset_id
        if p.is_dir():
            return p
    return None


def load_dsh_composition(preset_id: str) -> list | None:
    d = find_dsh_preset_dir(preset_id)
    if not d:
        return None
    comp_path = d / "agent.cordis.yml"
    if not comp_path.is_file():
        return None
    return load_yaml_preserve(comp_path)


def list_dsh_presets() -> list[str]:
    ids = []
    user_dir = home(".dsh", ".agent-presets")
    if user_dir.is_dir():
        for p in sorted(user_dir.iterdir()):
            if p.is_dir() and (p / "agent.cordis.yml").is_file():
                ids.append(p.name)
    for root in find_dsh_system_presets():
        for p in sorted(root.iterdir()):
            if p.is_dir() and (p / "agent.cordis.yml").is_file():
                ids.append(p.name)
    return sorted(set(ids))


def extract_mcp_from_dsh(composition: list) -> list[dict]:
    servers = []
    if not isinstance(composition, list):
        return servers
    for row in composition:
        if not isinstance(row, dict):
            continue
        if row.get("name") == "@deepseek-ai/dsh-mcp-client":
            cfg = row.get("config") or {}
            if isinstance(cfg, dict) and cfg.get("serverName"):
                servers.append(cfg)
    return servers


# ---------------------------------------------------------------------------
# Source discovery: Claude Code
# ---------------------------------------------------------------------------

def find_claude_skill_roots() -> list[Path]:
    roots = []
    for p in [
        home(".claude", "skills"),
        home(".agents", "skills"),
        home(".dsh", "skills"),
    ]:
        if p.is_dir():
            roots.append(p)
    return roots


def find_claude_mcp_servers() -> dict:
    servers: dict[str, dict] = {}
    claude_json = home(".claude.json")
    if claude_json.is_file():
        try:
            data = json.loads(claude_json.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        # top-level mcpServers (newer Claude Code)
        for name, cfg in (data.get("mcpServers") or {}).items():
            if isinstance(cfg, dict):
                servers.setdefault(name, cfg)
        # per-project mcpServers
        for proj in (data.get("projects") or {}).values():
            if isinstance(proj, dict):
                for name, cfg in (proj.get("mcpServers") or {}).items():
                    if isinstance(cfg, dict):
                        servers.setdefault(name, cfg)
    # project-local .mcp.json
    for root in [Path.cwd(), home("Documents")]:
        mcp_json = root / ".mcp.json"
        if mcp_json.is_file():
            try:
                data = json.loads(mcp_json.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            for name, cfg in (data.get("mcpServers") or {}).items():
                if isinstance(cfg, dict):
                    servers.setdefault(name, cfg)
    return servers


def find_claude_agent_md_files() -> list[Path]:
    files = []
    candidates = [
        home("Documents", "Agent.md"),
        home(".claude", "CLAUDE.md"),
        home("CLAUDE.md"),
        home("AGENTS.md"),
        home(".dsh", "AGENTS.md"),
        Path.cwd() / "CLAUDE.md",
        Path.cwd() / "AGENTS.md",
    ]
    for p in candidates:
        if p.is_file():
            files.append(p)
    return files


# ---------------------------------------------------------------------------
# Source discovery: Codex
# ---------------------------------------------------------------------------

def find_codex_skill_roots() -> list[Path]:
    roots = []
    for p in [
        home(".codex", "skills"),
        home(".agents", "skills"),
        home(".dsh", "skills"),
    ]:
        if p.is_dir():
            roots.append(p)
    return roots


def find_codex_mcp_servers() -> dict:
    servers: dict[str, dict] = {}
    cfg = home(".codex", "config.toml")
    if not cfg.is_file():
        return servers
    try:
        data = load_toml(cfg)
    except Exception:
        return servers
    mcp = data.get("mcp_servers") or {}
    for name, raw in mcp.items():
        if not isinstance(raw, dict):
            continue
        server: dict = {}
        if raw.get("command"):
            server["transport"] = "stdio"
            server["serverName"] = name
            server["command"] = raw["command"]
            if raw.get("args"):
                server["args"] = raw["args"]
            if raw.get("env"):
                server["env"] = dict(raw["env"])
            if raw.get("cwd"):
                server["cwd"] = raw["cwd"]
        elif raw.get("url"):
            server["transport"] = "streamable-http"
            server["serverName"] = name
            server["url"] = raw["url"]
            if raw.get("headers"):
                server["headers"] = dict(raw["headers"])
        else:
            continue
        servers[name] = server
    return servers


def find_codex_memory_files() -> list[Path]:
    files = []
    auto_dir = home(".codex", "automations")
    if auto_dir.is_dir():
        for p in sorted(auto_dir.rglob("memory.md")):
            files.append(p)
    # Also include simple markdown memory files placed directly in .codex
    for p in sorted(home(".codex").glob("memory*.md")):
        if p.is_file():
            files.append(p)
    return files


def find_codex_agent_md_files() -> list[Path]:
    files = []
    for p in [home(".codex", "AGENTS.md"), home(".codex", "CLAUDE.md")]:
        if p.is_file():
            files.append(p)
    return files


# ---------------------------------------------------------------------------
# Source discovery: opencode / aider / cursor
# ---------------------------------------------------------------------------

def find_opencode_mcp_servers() -> dict:
    """OpenCode ~/.config/opencode/opencode.json `mcp` table."""
    servers: dict[str, dict] = {}
    cfg = home(".config", "opencode", "opencode.json")
    if not cfg.is_file():
        return servers
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except Exception:
        return servers
    for name, raw in (data.get("mcp") or {}).items():
        if not isinstance(raw, dict):
            continue
        server: dict = {"serverName": name}
        if str(raw.get("type", "local")).lower() == "remote":
            server["transport"] = "streamable-http"
            if raw.get("url"):
                server["url"] = raw["url"]
        else:
            server["transport"] = "stdio"
            command = raw.get("command") or []
            if isinstance(command, str):
                command = [command]
            if command:
                server["command"] = command[0]
                if command[1:]:
                    server["args"] = command[1:]
            if isinstance(raw.get("environment"), dict):
                server["env"] = dict(raw["environment"])
        servers[name] = server
    return servers


def find_cursor_mcp_servers() -> dict:
    """Cursor ~/.cursor/mcp.json (mcpServers)."""
    servers: dict[str, dict] = {}
    cfg = home(".cursor", "mcp.json")
    if not cfg.is_file():
        return servers
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except Exception:
        return servers
    for name, raw in (data.get("mcpServers") or {}).items():
        if isinstance(raw, dict):
            servers.setdefault(name, dict(raw))
    return servers


def find_aider_mcp_servers() -> dict:
    """Aider config files may carry `mcp` / `mcp_servers` tables."""
    servers: dict[str, dict] = {}
    for cfg in [
        home(".aider.conf.yml"),
        home(".aider.model.settings.yml"),
        home(".config", "aider", "aider.conf.yml"),
    ]:
        if not cfg.is_file():
            continue
        try:
            data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        for group_name in ("mcpServers", "mcp_servers", "mcp"):
            for name, raw in (data.get(group_name) or {}).items():
                if isinstance(raw, dict):
                    servers.setdefault(name, dict(raw))
    return servers


def find_vendor_agent_md_files() -> list[Path]:
    files = []
    for p in [
        home(".config", "opencode", "AGENTS.md"),
        home(".aider", "AGENTS.md"),
        home(".cursor", "AGENTS.md"),
        Path.cwd() / ".opencode" / "AGENTS.md",
        Path.cwd() / ".aider" / "AGENTS.md",
        Path.cwd() / ".cursor" / "AGENTS.md",
    ]:
        if p.is_file():
            files.append(p)
    return files


def find_aider_memory_files() -> list[Path]:
    files = []
    for p in [home(".aider.mem"), home(".config", "aider", "memory.md")]:
        if p.is_file():
            files.append(p)
    return files


# ---------------------------------------------------------------------------
# Generic skill roots / manifest
# ---------------------------------------------------------------------------

def find_generic_skill_roots() -> list[Path]:
    roots = []
    for p in [
        home(".agents", "skills"),
        home(".dsh", "skills"),
        home(".claude", "skills"),
        home(".codex", "skills"),
        home(".config", "opencode", "skills"),
        home(".config", "aider", "skills"),
        home(".config", "cursor", "skills"),
        Path.cwd() / ".agents" / "skills",
        Path.cwd() / ".dsh" / "skills",
        Path.cwd() / ".claude" / "skills",
        Path.cwd() / ".codex" / "skills",
        Path.cwd() / ".opencode" / "skills",
        Path.cwd() / ".aider" / "skills",
        Path.cwd() / ".cursor" / "skills",
    ]:
        if p.is_dir():
            roots.append(p)
    return roots


def load_manifest(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        return yaml.safe_load(text) or {}
    return json.loads(text)


# ---------------------------------------------------------------------------
# Skill collection
# ---------------------------------------------------------------------------

def discover_skills_in_root(root: Path) -> dict[str, Path]:
    """Return {skill_name: path_to_skill_dir_or_file}."""
    found = {}
    if not root.is_dir():
        return found
    for child in sorted(root.iterdir()):
        if child.is_dir():
            if (child / "SKILL.md").is_file():
                found[child.name] = child
        elif child.is_file() and child.suffix.lower() == ".md":
            found[child.stem] = child
    return found


def collect_skills(selected: list[str] | None, roots: list[Path], out_dir: Path, dry_run: bool = False) -> list[str]:
    """Copy skills into out_dir. Returns collected skill names.

    `selected=None` means "auto: all discovered"; `selected=[]` means "none".
    """
    if not dry_run:
        ensure_dir(out_dir)
    copied: list[str] = []
    all_skills: dict[str, Path] = {}
    for root in roots:
        for name, path in discover_skills_in_root(root).items():
            all_skills.setdefault(name, path)

    names = sorted(all_skills.keys()) if selected is None else list(selected)
    for name in names:
        src = all_skills.get(name)
        if src is None:
            # maybe a direct path was passed
            p = Path(name).expanduser()
            if p.is_dir() and (p / "SKILL.md").is_file():
                src = p
                name = p.name
            elif p.is_file() and p.suffix.lower() == ".md":
                src = p
                name = p.stem
        if src is None:
            print(f"  [warn] skill not found: {name}")
            continue
        dst = out_dir / name
        if not dry_run and dst.exists():
            print(f"  [skip] skill already copied: {name}")
            copied.append(name)
            continue
        if not dry_run:
            if src.is_dir():
                shutil.copytree(src, dst, symlinks=True)
            else:
                ensure_dir(dst)
                shutil.copy2(src, dst / "SKILL.md")
        copied.append(name)
        print(f"  [skill] {name}")
    return copied


# ---------------------------------------------------------------------------
# Memory collection
# ---------------------------------------------------------------------------

_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*[:=]\s*(.*)$")

# Credential-flavored substrings used by the token-level scan below.
_SECRET_WORD_RE = re.compile(
    r"(?i)(secret|token|passw(or)?d|api[_-]?key|apikey|credential|"
    r"access[_-]?key|refresh[_-]?token|client[_-]?secret|private[_-]?key)"
)


def _looks_like_secret_token(word: str) -> bool:
    """Heuristic for an inline credential-looking token in prose text.

    Conservative by design: long, letters+digits, no URL/path shape, and the
    word itself smells like a credential (contains secret/token/key/...).
    """
    if len(word) < 16 or len(word) > 200:
        return False
    if not re.fullmatch(r"[A-Za-z0-9_.~+-]{16,}", word):
        return False
    if not (re.search(r"[A-Za-z]", word) and re.search(r"\d", word)):
        return False
    if word.startswith(("http://", "https://", "/", "./", "../", "~/")):
        return False
    return bool(_SECRET_WORD_RE.search(word))


def redact_text_safe(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if SECRET_VALUE_RE.search(line):
            lines.append("[REDACTED]")
            continue
        m = _ASSIGNMENT_RE.match(line)
        if m and _is_secret_scalar(m.group(1), m.group(2)):
            lines.append(f"{m.group(1)}: [REDACTED]")
            continue
        # Token-level scan catches inline secrets like
        # "API key for staging: staging_secret_key_1234567890abc".
        if any(_looks_like_secret_token(w) for w in re.split(r"[\s,;|]+", line)):
            lines.append("[REDACTED]")
            continue
        lines.append(line)
    return "\n".join(lines)


def collect_memory(mode: str, selected_files: list[Path], out_agents_md: Path, dry_run: bool = False) -> None:
    """Append memory content to AGENTS.md according to mode."""
    if mode == "none":
        return
    files = list(selected_files)
    if not files:
        return
    chunks = ["", "## Memory", ""]
    for p in files:
        if not p.is_file():
            continue
        if dry_run:
            chunks.append(f"### From {p}")
            chunks.append(f"[dry-run: memory would be {'redacted' if mode == 'safe' else 'included in full'}]")
            chunks.append("")
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            print(f"  [warn] cannot read memory {p}: {e}")
            continue
        if mode == "safe":
            text = redact_text_safe(text)
        chunks.append(f"### From {p}")
        chunks.append(text)
        chunks.append("")
    if len(chunks) > 2 and not dry_run:
        with open(out_agents_md, "a", encoding="utf-8") as f:
            f.write("\n".join(chunks))


# ---------------------------------------------------------------------------
# Agent.md / AGENTS.md collection
# ---------------------------------------------------------------------------

def collect_agent_md(selected: list[Path] | None, auto_candidates: list[Path], out_path: Path, dry_run: bool = False) -> None:
    files = list(selected) if selected is not None else auto_candidates
    files = [p for p in files if p.is_file()]
    if dry_run:
        if files:
            for p in files:
                print(f"  [agent-md] {p}")
        else:
            print("  [agent-md] none")
        return
    if not files:
        # still create empty file so agent-instructions has a stable target
        out_path.write_text("", encoding="utf-8")
        return
    chunks = []
    for p in files:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            print(f"  [warn] cannot read {p}: {e}")
            continue
        chunks.append(f"<!-- from {p} -->")
        chunks.append(text)
        chunks.append("")
    out_path.write_text("\n".join(chunks), encoding="utf-8")


# ---------------------------------------------------------------------------
# Composition generation
# ---------------------------------------------------------------------------

BASE_COMPOSITION_FALLBACK = [
    {"id": "persona", "name": "@deepseek-ai/dsh-persona", "config": {"text": "You are a helpful software engineer assistant.", "complete": True, "includeRuntimeContext": False}},
    {"id": "agent-instructions", "name": "@deepseek-ai/dsh-agent-instructions", "config": {"maxBytes": 65536}},
    {"id": "tool-bash", "name": "@deepseek-ai/dsh-tool-bash", "disabled": JSExpr("process.platform === 'win32'")},
    {"id": "tool-pwsh", "name": "@deepseek-ai/dsh-tool-pwsh", "disabled": JSExpr("process.platform !== 'win32'")},
    {"id": "tool-fs", "name": "@deepseek-ai/dsh-tool-fs"},
    {"id": "tool-fs-search", "name": "@deepseek-ai/dsh-tool-fs-search", "config": {"sampleOverCapGlobResults": False}},
    {"id": "tool-jobs", "name": "@deepseek-ai/dsh-tool-jobs"},
    {"id": "skill-filesystem", "name": "@deepseek-ai/dsh-skill-filesystem", "config": {"customSkillDirs": []}},
    {"id": "tool-skill", "name": "@deepseek-ai/dsh-tool-skill"},
    {"id": "tool-goal", "name": "@deepseek-ai/dsh-tool-goal"},
    {"id": "planning", "name": "cordis:group", "group": True, "isolate": {"planMode": True}, "config": [{"id": "plan-mode", "name": "@deepseek-ai/dsh-plan-mode", "config": {"section": "You are in plan mode. Stay in plan mode until exit_plan_mode succeeds or the user switches the session mode."}}]},
    {"id": "compaction", "name": "cordis:group", "group": True, "isolate": {"compaction": True, "toolResultPruner": True}, "config": [
        {"id": "compaction-basic", "name": "@deepseek-ai/dsh-compaction-basic"},
        {"id": "command-compact", "name": "@deepseek-ai/dsh-command-compact"},
        {"id": "tool-result-pruner", "name": "@deepseek-ai/dsh-compaction-tool-result-pruner", "config": {"thresholdChars": 8192, "headChars": 4096, "tailChars": 1024}},
    ]},
]


def _find_row(rows: list, name: str):
    for i, row in enumerate(rows):
        if isinstance(row, dict) and row.get("name") == name:
            return i, row
    return None, None


def _js_preset_dir() -> JSExpr:
    return JSExpr("process.getBuiltinModule('node:url').fileURLToPath(new URL('.', baseUrl))")


def _js_skills_dir() -> JSExpr:
    return JSExpr("process.getBuiltinModule('node:url').fileURLToPath(new URL('skills/', baseUrl))")


def ensure_agent_instructions(rows: list) -> None:
    i, row = _find_row(rows, "@deepseek-ai/dsh-agent-instructions")
    if row is None:
        rows.insert(0, {"id": "agent-instructions", "name": "@deepseek-ai/dsh-agent-instructions", "config": {"maxBytes": 65536, "dshHome": _js_preset_dir()}})
        return
    cfg = row.setdefault("config", {})
    cfg["dshHome"] = _js_preset_dir()
    cfg.setdefault("maxBytes", 65536)


def ensure_skill_filesystem(rows: list, has_skills: bool) -> None:
    i, row = _find_row(rows, "@deepseek-ai/dsh-skill-filesystem")
    if row is None:
        if has_skills:
            rows.append({"id": "skill-filesystem", "name": "@deepseek-ai/dsh-skill-filesystem", "config": {"customSkillDirs": [_js_skills_dir()]}})
        return
    if has_skills:
        cfg = row.setdefault("config", {})
        dirs = cfg.setdefault("customSkillDirs", [])
        expr = _js_skills_dir()
        if expr not in [str(x) for x in dirs]:
            dirs.append(expr)
    # tool-skill is what makes skills visible; ensure it exists if skills exist
    if has_skills:
        _, tool = _find_row(rows, "@deepseek-ai/dsh-tool-skill")
        if tool is None:
            rows.append({"id": "tool-skill", "name": "@deepseek-ai/dsh-tool-skill"})


def _unique_row_id(rows: list, wanted: str) -> str:
    existing = {row.get("id") for row in rows if isinstance(row, dict)}
    if wanted not in existing:
        return wanted
    n = 2
    while f"{wanted}-{n}" in existing:
        n += 1
    return f"{wanted}-{n}"


def add_mcp_rows(rows: list, mcp_servers: list[dict]) -> None:
    for cfg in mcp_servers:
        server_name = cfg.get("serverName") or "mcp"
        # Do not duplicate MCP rows already present in the base composition.
        if any(
            isinstance(row, dict)
            and row.get("name") == "@deepseek-ai/dsh-mcp-client"
            and isinstance(row.get("config"), dict)
            and (row.get("config") or {}).get("serverName") == server_name
            for row in rows
        ):
            continue
        rows.append({
            "id": _unique_row_id(rows, f"mcp-{server_name}"),
            "name": "@deepseek-ai/dsh-mcp-client",
            "config": cfg,
        })


def add_custom_tool_rows(rows: list, tools: list) -> None:
    for tool in tools:
        if isinstance(tool, str):
            path = Path(tool)
            row = {"id": _unique_row_id(rows, f"tool-{path.stem}"), "name": f"./tools/{path.name}", "config": {}}
        elif isinstance(tool, dict):
            name = tool.get("name") or ""
            path = Path(tool.get("path", ""))
            cfg = tool.get("config", {})
            fallback_id = f"tool-{Path(name).stem}" if name else f"tool-{path.stem}"
            row = {"id": _unique_row_id(rows, tool.get("id", fallback_id)), "name": name or f"./tools/{path.name}", "config": cfg}
        else:
            continue
        rows.append(row)


def build_composition(base_composition: list | None, mcp_servers: list[dict], custom_tools: list, has_skills: bool) -> list:
    rows = list(base_composition) if base_composition else []
    if not rows:
        rows = [dict(r) for r in BASE_COMPOSITION_FALLBACK]
    ensure_agent_instructions(rows)
    ensure_skill_filesystem(rows, has_skills)
    add_mcp_rows(rows, mcp_servers)
    add_custom_tool_rows(rows, custom_tools)
    return rows


# ---------------------------------------------------------------------------
# Main packaging
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Package an agent as a portable dsh mode repo.")
    p.add_argument("--id", help="mode id (directory name, kebab-case). Default: derived from --out or 'my-agent'.")
    p.add_argument("--name", help="display name in dsh mode picker.")
    p.add_argument("--description", help="display description in dsh mode picker.")
    p.add_argument("--out", help="output directory. Default: ./dist/<id>")
    p.add_argument("--source", choices=["auto", "dsh", "claude", "codex", "opencode", "aider", "cursor", "generic"], default="auto", help="which agent source family to use. auto merges all detected.")
    p.add_argument("--from-dsh", metavar="PRESET_ID", help="use an installed dsh preset as the base (implies --source dsh).")
    p.add_argument("--manifest", metavar="PATH", help="JSON/YAML manifest describing a generic/other agent.")
    p.add_argument("--skills", nargs="*", help="skill names/paths to include; --skills with no values = include none. Default: all discovered.")
    p.add_argument("--mcp-config", action="append", default=[], metavar="PATH", help="extra JSON/YAML/TOML file with MCP servers (generic).")
    p.add_argument("--mcp-include", action="append", default=[], metavar="NAME", help="only include these MCP server names (repeatable or comma-separated).")
    p.add_argument("--mcp-exclude", action="append", default=[], metavar="NAME", help="exclude these MCP server names (repeatable or comma-separated).")
    p.add_argument("--exclude-local-mcp", action="store_true", help="exclude machine-local MCP servers (home/local paths, localhost URLs).")
    p.add_argument("--agent-md", action="append", default=[], metavar="PATH", help="Agent.md / CLAUDE.md / AGENTS.md file to include.")
    p.add_argument("--memory", choices=["auto", "full", "safe", "none"], default="auto", help="memory handling. safe redacts obvious secrets.")
    p.add_argument("--memory-files", action="append", default=[], metavar="PATH", help="extra memory files.")
    p.add_argument("--extra-file", action="append", default=[], metavar="SRC:DST", help="copy extra file/dir into assets/DST (e.g. scripts/foo.sh:foo.sh).")
    p.add_argument("--tool", action="append", default=[], metavar="PATH", help="custom local tool plugin file to bundle into tools/.")
    p.add_argument("--base-preset", default="standard", help="dsh preset used as base when source is not dsh. Default: standard.")
    p.add_argument("--dry-run", action="store_true", help="discover and print what would be packaged, without writing anything.")
    p.add_argument("--verbose", action="store_true", help="print detailed discovery/redaction output.")
    p.add_argument("--push", action="store_true", help="git init/commit and push to GitHub (requires gh or git remote).")
    p.add_argument("--repo", help="GitHub repo name for --push (default: <id>).")
    p.add_argument("--public", action="store_true", help="create a public GitHub repo (only with --push and gh).")
    p.add_argument("--private", action="store_true", help="create a private GitHub repo (only with --push and gh).")
    p.add_argument("--yes", action="store_true", help="answer yes to prompts.")
    return p.parse_args(argv)


def _read_extra_mcp_config(path: Path) -> dict:
    suffix = path.suffix.lower()
    if suffix == ".toml":
        data = load_toml(path)
        servers = {}
        for name, raw in (data.get("mcp_servers") or {}).items():
            if isinstance(raw, dict):
                server = dict(raw)
                server.setdefault("serverName", name)
                servers[name] = server
        return servers
    text = path.read_text(encoding="utf-8")
    if suffix in (".yaml", ".yml"):
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)
    servers = data.get("mcpServers") or data.get("mcp_servers") or {}
    out = {}
    for name, raw in servers.items():
        if isinstance(raw, dict):
            cfg = dict(raw)
            cfg.setdefault("serverName", name)
            out[name] = cfg
    return out


def _split_name_list(values: list[str]) -> list[str]:
    names = []
    for value in values or []:
        names.extend(n.strip() for n in str(value).split(",") if n.strip())
    return names


def filter_mcp_servers(
    servers: dict[str, dict],
    include: list[str] | None,
    exclude: list[str] | None,
    exclude_local: bool,
    source: str,
) -> dict[str, dict]:
    """Apply --mcp-include / --mcp-exclude / --exclude-local-mcp policies."""
    include_set = set(include or [])
    exclude_set = set(exclude or [])
    out: dict[str, dict] = {}
    for name, cfg in servers.items():
        if include_set and name not in include_set:
            print(f"  [mcp] skip {name} (not in --mcp-include)")
            continue
        if name in exclude_set:
            print(f"  [mcp] skip {name} (--mcp-exclude)")
            continue
        if exclude_local and _is_local_mcp(cfg):
            print(f"  [mcp] skip {name} (machine-local)")
            continue
        if not exclude_local and source == "auto" and _is_local_mcp(cfg):
            print(f"  [warn] MCP '{name}' looks machine-local; re-run with --exclude-local-mcp to skip it")
        out[name] = cfg
    return out


def normalize_mcp_server(name: str, cfg: dict) -> dict:
    out = dict(cfg)
    out.setdefault("serverName", name)
    if out.get("transport") is None:
        if out.get("command") or out.get("args") is not None:
            out["transport"] = "stdio"
        elif out.get("url"):
            out["transport"] = "streamable-http"
    return out


def run_git_push(out_dir: Path, repo: str, public: bool, private: bool, yes: bool) -> None:
    cmds = [
        ["git", "-C", str(out_dir), "init"],
        ["git", "-C", str(out_dir), "branch", "-M", "main"],
        ["git", "-C", str(out_dir), "add", "-A"],
        ["git", "-C", str(out_dir), "commit", "-m", "Pack agent as dsh mode"],
    ]
    for cmd in cmds:
        subprocess.run(cmd, check=False)
    gh = shutil.which("gh")
    if gh:
        vis = "--public" if public else "--private" if private else "--public"
        cmd = [gh, "repo", "create", repo, vis, "--source", str(out_dir), "--push"]
        print("Running:", " ".join(cmd))
        subprocess.run(cmd, check=False)
    else:
        # Fallback: assume user will set remote themselves
        print("gh CLI not found. Create a repo manually, then run:")
        print(f"  cd {out_dir}")
        print(f"  git remote add origin git@github.com:YOU/{repo}.git")
        print(f"  git push -u origin HEAD")


def main(argv=None):
    args = parse_args(argv)

    # Resolve output dir and id
    if args.id:
        agent_id = args.id
    elif args.out:
        agent_id = Path(args.out).name
    else:
        agent_id = "my-agent"
    # sanitize id
    agent_id = re.sub(r"[^a-z0-9-]", "-", agent_id.lower()).strip("-")
    if not agent_id:
        agent_id = "my-agent"
    out_dir = Path(args.out) if args.out else Path("dist") / agent_id
    out_dir = out_dir.expanduser().resolve()

    print(f"== Packaging agent as dsh mode: {agent_id} -> {out_dir}")
    if args.dry_run:
        print("   [dry-run] plan only — nothing will be written")
    else:
        if out_dir.exists():
            if not args.yes:
                ans = input(f"Output {out_dir} exists. Remove it? [y/N] ").strip().lower()
                if ans != "y":
                    print("Aborted.")
                    return 1
            shutil.rmtree(out_dir)
        ensure_dir(out_dir)

    # Manifest is loaded early so it can influence id/name/description,
    # skills, tools, memory and extra files before those sections run.
    manifest: dict = {}
    manifest_tools: list = []
    if args.manifest:
        manifest = load_manifest(Path(args.manifest).expanduser())
        if not args.id and manifest.get("id"):
            agent_id = re.sub(r"[^a-z0-9-]", "-", str(manifest["id"]).lower()).strip("-") or agent_id
        if not args.name and manifest.get("name"):
            args.name = str(manifest["name"])
        if not args.description and manifest.get("description"):
            args.description = str(manifest["description"])
        if manifest.get("skills"):
            if not args.skills:
                args.skills = [str(s) for s in manifest["skills"]]
        if manifest.get("agent_md"):
            args.agent_md.extend(str(p) for p in manifest["agent_md"])
        if manifest.get("memory_files"):
            args.memory_files.extend(str(p) for p in manifest["memory_files"])
        if manifest.get("tools"):
            for item in manifest["tools"]:
                if isinstance(item, dict):
                    manifest_tools.append(item)
                else:
                    manifest_tools.append(str(item))
        for item in (manifest.get("extra_files") or []):
            if isinstance(item, dict):
                args.extra_file.append(f"{item['src']}:{item['dst']}")

    # ---------------------------------------------------------------
    # 1. Base composition
    # ---------------------------------------------------------------
    base_composition = None
    source = args.source
    if args.from_dsh:
        source = "dsh"
    if source == "dsh":
        preset_id = args.from_dsh or args.base_preset
        base_composition = load_dsh_composition(preset_id) if preset_id else None
        if base_composition is None:
            print(f"  [warn] dsh preset '{preset_id}' not found; using built-in fallback.")
    elif source in ("claude", "codex", "generic", "opencode", "aider", "cursor", "auto"):
        base_composition = load_dsh_composition(args.base_preset)
        if base_composition is None:
            print(f"  [warn] dsh base preset '{args.base_preset}' not found; using built-in fallback.")
            base_composition = None

    # ---------------------------------------------------------------
    # 2. Skills
    # ---------------------------------------------------------------
    skill_roots: list[Path] = []
    if source in ("auto", "dsh", "generic"):
        skill_roots += find_generic_skill_roots()
    if source in ("auto", "claude"):
        skill_roots += find_claude_skill_roots()
    if source in ("auto", "codex"):
        skill_roots += find_codex_skill_roots()
    if source in ("auto", "opencode"):
        skill_roots += [home(".config", "opencode", "skills"), Path.cwd() / ".opencode" / "skills"]
    if source in ("auto", "aider"):
        skill_roots += [home(".config", "aider", "skills"), Path.cwd() / ".aider" / "skills"]
    if source in ("auto", "cursor"):
        skill_roots += [home(".config", "cursor", "skills"), Path.cwd() / ".cursor" / "skills"]
    # dedupe
    seen_roots = set()
    unique_roots = []
    for r in skill_roots:
        r = r.resolve()
        if r not in seen_roots:
            seen_roots.add(r)
            unique_roots.append(r)
    if args.verbose:
        for r in unique_roots:
            print(f"  [verbose] skill root: {r}")

    skills_dir = out_dir / "skills"
    copied_skills = collect_skills(
        args.skills if args.skills is not None else None,
        unique_roots,
        skills_dir,
        dry_run=args.dry_run,
    )

    # ---------------------------------------------------------------
    # 3. MCP servers
    # ---------------------------------------------------------------
    mcp_raw: dict[str, dict] = {}
    if source in ("auto", "dsh") or args.from_dsh:
        if base_composition is not None:
            for cfg in extract_mcp_from_dsh(base_composition):
                name = cfg.get("serverName") or "mcp"
                mcp_raw.setdefault(name, cfg)
    if source in ("auto", "claude"):
        for name, cfg in find_claude_mcp_servers().items():
            mcp_raw.setdefault(name, cfg)
    if source in ("auto", "codex"):
        for name, cfg in find_codex_mcp_servers().items():
            mcp_raw.setdefault(name, cfg)
    if source in ("auto", "opencode"):
        for name, cfg in find_opencode_mcp_servers().items():
            mcp_raw.setdefault(name, cfg)
    if source in ("auto", "aider"):
        for name, cfg in find_aider_mcp_servers().items():
            mcp_raw.setdefault(name, cfg)
    if source in ("auto", "cursor"):
        for name, cfg in find_cursor_mcp_servers().items():
            mcp_raw.setdefault(name, cfg)
    # --mcp-config is always honored for any source
    for path_str in args.mcp_config:
        for name, cfg in _read_extra_mcp_config(Path(path_str).expanduser()).items():
            mcp_raw.setdefault(name, cfg)

    # Manifest MCP servers are merged here (manifest itself was loaded earlier)
    for name, cfg in (manifest.get("mcp") or {}).items():
        mcp_raw.setdefault(name, cfg)

    # Apply --mcp-include / --mcp-exclude / --exclude-local-mcp policies
    mcp_raw = filter_mcp_servers(
        mcp_raw, args.mcp_include, args.mcp_exclude, args.exclude_local_mcp, source
    )

    # Normalize and redact MCP servers
    mcp_servers = []
    env_vars: dict[str, str] = {}
    for name, cfg in mcp_raw.items():
        norm = normalize_mcp_server(name, cfg)
        redacted, evs = redact_mcp_config(name, norm)
        mcp_servers.append(redacted)
        env_vars.update(evs)
    if mcp_servers:
        print(f"  [mcp] {len(mcp_servers)} server(s) collected")
    if args.verbose:
        for s in mcp_servers:
            print(f"  [verbose] MCP config for '{s.get('serverName', '?')}':")
            for line in dumps_yaml_preserve(s).splitlines():
                print(f"    {line}")
        for k, v in sorted(env_vars.items()):
            print(f"  [verbose] env {k}  <- {v}")

    # ---------------------------------------------------------------
    # 4. Agent.md / memory
    # ---------------------------------------------------------------
    agent_md_candidates = []
    if source in ("auto", "claude"):
        agent_md_candidates += find_claude_agent_md_files()
    if source in ("auto", "codex"):
        agent_md_candidates += find_codex_agent_md_files()
    if source in ("auto", "generic"):
        agent_md_candidates += [home("Documents", "Agent.md"), Path.cwd() / "AGENTS.md", Path.cwd() / "CLAUDE.md"]
    if source in ("auto", "opencode", "aider", "cursor"):
        agent_md_candidates += find_vendor_agent_md_files()

    selected_agent_md = [Path(p).expanduser() for p in args.agent_md] if args.agent_md else None
    agents_md_path = out_dir / "AGENTS.md"
    collect_agent_md(selected_agent_md, agent_md_candidates, agents_md_path, dry_run=args.dry_run)

    memory_mode = args.memory
    if memory_mode == "auto":
        memory_mode = "safe" if source in ("auto", "codex", "aider") else "none"
    memory_files = [Path(p).expanduser() for p in args.memory_files]
    if source in ("auto", "codex"):
        memory_files += find_codex_memory_files()
    if source in ("auto", "aider"):
        memory_files += find_aider_memory_files()
    if args.manifest and manifest.get("memory"):
        m = manifest["memory"]
        if isinstance(m, dict):
            if m.get("mode"):
                memory_mode = m["mode"]
            for p in (m.get("files") or []):
                memory_files.append(Path(str(p)).expanduser())
    # dedupe memory files
    memory_files = list(dict.fromkeys(memory_files))
    collect_memory(memory_mode, memory_files, agents_md_path, dry_run=args.dry_run)
    if memory_mode != "none" and memory_files:
        print(f"  [memory] included {len(memory_files)} file(s) in safe mode: {memory_mode}")
    if args.verbose:
        for p in memory_files:
            print(f"  [verbose] memory file: {p}")
        for p in agent_md_candidates:
            print(f"  [verbose] agent-md candidate: {p}")

    # ---------------------------------------------------------------
    # 5. Custom tools and extra files
    # ---------------------------------------------------------------
    tools_dir = out_dir / "tools"
    custom_tools = []
    tool_items = list(args.tool) + list(manifest_tools)
    for item in tool_items:
        if isinstance(item, dict):
            path_str = item.get("path") or item.get("src") or ""
            tool_id = item.get("id")
            row_name = item.get("name")
            tool_cfg = item.get("config", {})
        else:
            path_str = item
            tool_id = None
            row_name = None
            tool_cfg = {}
        src = Path(str(path_str)).expanduser()
        if not src.exists():
            print(f"  [warn] tool not found: {src}")
            continue
        if src.is_dir():
            name = src.name
            dst_dir = tools_dir / name
            if not args.dry_run:
                if dst_dir.exists():
                    print(f"  [warn] tool dir already exists: {dst_dir}")
                    continue
                shutil.copytree(src, dst_dir, symlinks=True)
            # entry point detection (probe src in dry-run, dst after copy)
            probe = src if args.dry_run else dst_dir
            rel = None
            for candidate in ("index.mjs", "index.js", "index.ts", "main.mjs", "main.js"):
                if (probe / candidate).is_file():
                    rel = f"./tools/{name}/{candidate}"
                    break
            if rel is None:
                pkg = probe / "package.json"
                if pkg.is_file():
                    try:
                        main = (json.loads(pkg.read_text(encoding="utf-8")) or {}).get("main")
                        if main and (probe / main).is_file():
                            rel = f"./tools/{name}/{main}"
                    except Exception:
                        pass
            if rel is None:
                print(f"  [warn] cannot determine entry point for tool dir: {src}")
                continue
            display = name
        else:
            if not args.dry_run:
                ensure_dir(tools_dir)
                dst = tools_dir / src.name
                shutil.copy2(src, dst)
            rel = f"./tools/{src.name}"
            display = src.name
        custom_tools.append({
            "id": tool_id or f"tool-{Path(rel).stem}",
            "name": row_name or rel,
            "config": tool_cfg,
        })
        print(f"  [tool] {display}")

    assets_dir = out_dir / "assets"
    for spec in args.extra_file:
        if ":" not in spec:
            print(f"  [warn] --extra-file expects SRC:DST, got '{spec}'")
            continue
        src_str, dst_str = spec.split(":", 1)
        src = Path(src_str).expanduser()
        if not src.exists():
            print(f"  [warn] extra file not found: {src}")
            continue
        dst = assets_dir / dst_str
        if src.is_dir():
            if not args.dry_run:
                shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True)
        else:
            if not args.dry_run:
                ensure_dir(dst.parent)
                shutil.copy2(src, dst)
        print(f"  [asset] {src} -> assets/{dst_str}")

    # ---------------------------------------------------------------
    # 6. Build composition
    # ---------------------------------------------------------------
    rows = build_composition(base_composition, mcp_servers, custom_tools, bool(copied_skills))

    # Dry run: report the plan without writing anything.
    if args.dry_run:
        print()
        print("== Dry-run plan ==")
        print(f"   - agent.cordis.yml: {len(rows)} composition row(s)")
        print(f"   - skills/: {len(copied_skills)} skill(s)")
        print(f"   - mcp: {len(mcp_servers)} server(s), {len(env_vars)} env var(s) -> .env.example")
        print(f"   - tools/: {len(custom_tools)} tool(s)")
        print(f"   - assets/: {len(args.extra_file)} item(s)")
        print(f"   - AGENTS.md: {'yes' if (selected_agent_md or agent_md_candidates) else 'no'}")
        print("== Nothing was written. ==")
        return 0

    comp_path = out_dir / "agent.cordis.yml"
    dump_yaml_preserve(rows, comp_path)

    # preset.yml
    preset_yml = {
        "name": args.name or agent_id.replace("-", " ").title(),
        "description": args.description or f"Packaged agent mode: {agent_id}",
    }
    (out_dir / "preset.yml").write_text(
        yaml.safe_dump(preset_yml, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    # .env.example
    env_lines = ["# Required environment variables for this dsh mode", "# Copy to your shell profile or dsh launch environment.", ""]
    if env_vars:
        for k in sorted(env_vars):
            env_lines.append(f"{k}=your-{k.lower()}-value  # {env_vars[k]}")
    else:
        env_lines.append("# No MCP tokens were found.")
    (out_dir / ".env.example").write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    # install.sh
    install_sh = f"""#!/usr/bin/env bash
set -euo pipefail
# Install this repo as a dsh mode (preset).
# Usage: ./install.sh [github-url] [mode-id]
REPO="${{1:-}}"
ID="${{2:-{agent_id}}}"
DEST="${{DSH_HOME:-$HOME/.dsh}}/.agent-presets/$ID"

if [ -d "$DEST" ]; then
  echo "dsh mode '$ID' already exists at $DEST" >&2
  exit 1
fi

mkdir -p "${{DSH_HOME:-$HOME/.dsh}}/.agent-presets"
if [ -n "$REPO" ]; then
  git clone --depth 1 "$REPO" "$DEST"
else
  cp -R "$(dirname "$0")" "$DEST"
  rm -rf "$DEST/.git"
fi

echo "Installed dsh mode: $ID -> $DEST"
echo "Restart dsh or pick it in the mode selector."
"""
    (out_dir / "install.sh").write_text(install_sh, encoding="utf-8")
    os.chmod(out_dir / "install.sh", 0o755)

    # README.md
    readme = f"""# {preset_yml['name']}

{preset_yml['description']}

## 这是什么

这是一个打包好的 dsh 模式（Agent preset）。仓库本身就是 dsh preset，包含：

- `agent.cordis.yml` —— dsh 组装文件
- `preset.yml` —— 模式名称/描述
- `AGENTS.md` —— Agent 指令
- `skills/` —— 自带 skills
- `tools/` —— 自定义工具（如有）
- `assets/` —— 其他必要文件
- `pack_agent.py` —— 打包器本身（可用于以后重新打包）

## 安装到 dsh

方式一（推荐，从 GitHub 安装）：

```bash
git clone --depth 1 <repo-url> ~/.dsh/.agent-presets/{agent_id}
```

方式二（仓库内脚本）：

```bash
./install.sh <repo-url> {agent_id}
```

安装后重启 dsh，或在模式选择器里选择 **{preset_yml['name']}**。

## 需要的环境变量

见 `.env.example`。MCP 的 token/密钥不会提交到仓库，安装后请自行配置这些环境变量。

## 重新打包

```bash
python3 pack_agent.py --from-dsh {agent_id} --out dist/{agent_id}
```
"""
    (out_dir / "README.md").write_text(readme, encoding="utf-8")

    # .gitignore
    (out_dir / ".gitignore").write_text(".DS_Store\n*.log\n.env\n", encoding="utf-8")

    # Include the packer itself so the packaged agent can re-pack later.
    try:
        packer_src = Path(__file__).resolve()
        if packer_src.exists():
            shutil.copy2(packer_src, out_dir / "pack_agent.py")
    except Exception as e:
        print(f"  [warn] could not copy packer into output: {e}")

    print()
    print(f"== Done. Packaged dsh mode at: {out_dir}")
    print(f"   Files: {len(list(out_dir.rglob('*')))}")

    if args.push:
        repo = args.repo or agent_id
        run_git_push(out_dir, repo, args.public, args.private, args.yes)

    return 0


if __name__ == "__main__":
    sys.exit(main())
