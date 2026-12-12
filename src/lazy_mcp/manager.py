"""Manage backend MCP server entries in servers.json and import from agent configs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

from .gateway import DEFAULT_CACHE, DEFAULT_CONFIG, LazyGateway, build_index, is_server_disabled, normalize_server_entry


def strip_jsonc(text: str) -> str:
    """Strip // comments, /* */ comments, and trailing commas outside string literals."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and nxt == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
        elif ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    cleaned = "".join(out)
    return re.sub(r",(\s*[}\]])", r"\1", cleaned)


def load_json_tolerant(path: Path) -> dict[str, Any]:
    """Load JSON or JSONC file into a dict; return empty dict if file does not exist."""
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = json.loads(strip_jsonc(raw))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def read_raw_config(config_path: Path) -> dict[str, Any]:
    """Read raw servers.json dict normalized to top-level {'servers': {...}}."""
    if not config_path.exists():
        return {"servers": {}}
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {config_path}")
    if "servers" not in data and "mcpServers" in data:
        data = {"servers": data["mcpServers"]}
    data.setdefault("servers", {})
    return data


def write_raw_config(config_path: Path, data: dict[str, Any]) -> None:
    """Write servers.json atomically."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(config_path)


def parse_env_pairs(pairs: list[str]) -> dict[str, str]:
    """Parse KEY=VALUE environment entries."""
    env: dict[str, str] = {}
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"Invalid env entry '{item}'; expected KEY=VALUE")
        k, v = item.split("=", 1)
        env[k.strip()] = v
    return env


def add_server(
    config_path: Path,
    cache_path: Path,
    name: str,
    command: list[str] | None = None,
    description: str = "",
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    timeout: float | None = None,
    from_json: str | None = None,
    run_index: bool = True,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Add or update a backend MCP server in servers.json and optionally probe it."""
    if from_json:
        parsed = json.loads(from_json)
        if not isinstance(parsed, dict):
            raise ValueError("--from-json must be a JSON object")
        if "mcpServers" in parsed and isinstance(parsed["mcpServers"], dict):
            if name in parsed["mcpServers"]:
                parsed = parsed["mcpServers"][name]
            elif len(parsed["mcpServers"]) == 1:
                parsed = next(iter(parsed["mcpServers"].values()))
        entry = _normalize_raw_entry_preserve(parsed, description, env, cwd, timeout)
    else:
        if not command:
            raise ValueError("Provide a server command after '--' or pass --from-json")
        entry = {"command": [str(x) for x in command]}
        if env:
            entry["environment"] = dict(env)
        if cwd:
            entry["cwd"] = cwd
        if description:
            entry["description"] = description
        if timeout is not None:
            entry["timeout"] = float(timeout)
        entry["disabled"] = False

    data = read_raw_config(config_path)
    data["servers"][name] = entry
    write_raw_config(config_path, data)

    idx_info: dict[str, Any] | None = None
    if run_index:
        prev = LazyGateway(config_path, cache_path, idle_ttl=0)._load_cached_index()
        idx_data = build_index(config_path, cache_path, only_servers={name}, existing=prev)
        idx_info = idx_data.get("servers", {}).get(name)
    return entry, idx_info


def _normalize_raw_entry_preserve(
    raw: dict[str, Any],
    description: str = "",
    env_override: dict[str, str] | None = None,
    cwd: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    cmd = raw.get("command")
    if isinstance(cmd, str):
        cmd = [cmd] + list(raw.get("args") or [])
    if not isinstance(cmd, list) or not cmd:
        raise ValueError("Server config must define 'command'")
    entry: dict[str, Any] = {"command": [str(x) for x in cmd]}
    env = dict(raw.get("env") or raw.get("environment") or {})
    if env_override:
        env.update(env_override)
    if env:
        entry["environment"] = {str(k): str(v) for k, v in env.items()}
    eff_cwd = cwd or raw.get("cwd")
    if eff_cwd:
        entry["cwd"] = str(eff_cwd)
    eff_desc = description or str(raw.get("description") or "").strip()
    if eff_desc:
        entry["description"] = eff_desc
    eff_timeout = timeout if timeout is not None else raw.get("timeout")
    if eff_timeout is not None:
        entry["timeout"] = float(eff_timeout)
    entry["disabled"] = is_server_disabled(raw)
    return entry


def remove_server(config_path: Path, cache_path: Path, name: str) -> bool:
    """Remove a backend server from servers.json and cached index."""
    data = read_raw_config(config_path)
    if name not in data["servers"]:
        return False
    del data["servers"][name]
    write_raw_config(config_path, data)
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("servers"), dict) and name in cached["servers"]:
                del cached["servers"][name]
                tmp = cache_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(cached, separators=(",", ":")), encoding="utf-8")
                tmp.replace(cache_path)
        except (OSError, json.JSONDecodeError):
            pass
    return True


def set_server_enabled(config_path: Path, name: str, enabled: bool) -> dict[str, Any]:
    """Enable or disable a configured backend server without removing its config."""
    data = read_raw_config(config_path)
    if name not in data["servers"]:
        raise KeyError(f"Unknown server '{name}'")
    entry = dict(data["servers"][name])
    entry.pop("enabled", None)
    entry["disabled"] = not enabled
    data["servers"][name] = entry
    write_raw_config(config_path, data)
    return entry


def list_servers(config_path: Path, cache_path: Path) -> list[dict[str, Any]]:
    """Return merged status view of servers.json and cached index counts/errors."""
    raw = read_raw_config(config_path)["servers"]
    cached_srvs: dict[str, Any] = {}
    if cache_path.exists():
        try:
            cached_srvs = json.loads(cache_path.read_text(encoding="utf-8")).get("servers", {})
        except (OSError, json.JSONDecodeError):
            pass
    rows: list[dict[str, Any]] = []
    for name, cfg in raw.items():
        disabled = is_server_disabled(cfg)
        c = cached_srvs.get(name, {})
        cmd = cfg.get("command")
        if isinstance(cmd, str):
            cmd = [cmd] + list(cfg.get("args") or [])
        rows.append({
            "name": name,
            "enabled": not disabled,
            "command": cmd or [],
            "description": str(cfg.get("description") or "").strip(),
            "tool_count": len(c.get("tools", [])) if isinstance(c, dict) else 0,
            "error": c.get("error") if isinstance(c, dict) else None,
        })
    return rows


def _extract_source_mcp_map(source: str, home: Path | None = None) -> tuple[Path, dict[str, dict[str, Any]], str]:
    """Locate and parse raw MCP server blocks from an agent name or JSON/TOML path."""
    root = home or Path.home()
    src = source.lower()
    if src == "opencode":
        path = Path(os.environ.get("XDG_CONFIG_HOME", root / ".config")) / "opencode" / "opencode.json"
        data = load_json_tolerant(path)
        raw_mcp = data.get("mcp", {})
        if "servers" in raw_mcp and isinstance(raw_mcp["servers"], dict) and len(raw_mcp) == 1:
            return path, raw_mcp["servers"], "opencode"
        return path, {k: v for k, v in raw_mcp.items() if isinstance(v, dict)}, "opencode"
    if src == "claude":
        path = root / ".claude.json"
        data = load_json_tolerant(path)
        return path, dict(data.get("mcpServers") or {}), "claude"
    if src == "agy":
        path = root / ".gemini" / "antigravity-cli" / "mcp_config.json"
        data = load_json_tolerant(path)
        return path, dict(data.get("mcpServers") or {}), "agy"
    if src == "codex":
        path = root / ".codex" / "config.toml"
        if not path.exists() or tomllib is None:
            return path, {}, "codex"
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        return path, dict(data.get("mcp_servers") or {}), "codex"

    path = Path(source).expanduser()
    data = load_json_tolerant(path)
    raw = data.get("servers") or data.get("mcpServers") or data.get("mcp") or {}
    return path, {k: v for k, v in raw.items() if isinstance(v, dict)}, "file"


def import_servers(
    source: str,
    config_path: Path,
    cache_path: Path,
    keep: set[str] | None = None,
    disable_source: bool = False,
    include_disabled: bool = False,
    run_index: bool = True,
    home: Path | None = None,
) -> dict[str, Any]:
    """Import stdio MCP servers from an agent config or file into servers.json."""
    keep_set = keep or set()
    src_path, raw_map, kind = _extract_source_mcp_map(source, home=home)
    data = read_raw_config(config_path)

    imported: list[str] = []
    skipped: list[tuple[str, str]] = []
    for name, cfg in raw_map.items():
        if name == "lazy-mcp":
            skipped.append((name, "gateway itself"))
            continue
        if name in keep_set:
            skipped.append((name, "kept direct (--keep)"))
            continue
        if is_server_disabled(cfg) and not include_disabled:
            skipped.append((name, "disabled in source"))
            continue
        if cfg.get("type") in ("remote", "sse", "http") or cfg.get("url"):
            skipped.append((name, "remote URL server (stdio supported only)"))
            continue
        norm = normalize_server_entry(cfg if include_disabled else {**cfg, "disabled": False, "enabled": True})
        if not norm:
            skipped.append((name, "no command defined"))
            continue
        data["servers"][name] = _normalize_raw_entry_preserve({**cfg, "disabled": False, "enabled": True})
        imported.append(name)

    if imported:
        write_raw_config(config_path, data)
        if disable_source and kind in ("opencode", "agy"):
            _disable_imported_in_json(src_path, kind, imported)
        elif disable_source and kind == "claude":
            _remove_imported_from_claude(src_path, imported)

    indexed_summary: dict[str, Any] = {}
    if run_index and imported:
        prev = LazyGateway(config_path, cache_path, idle_ttl=0)._load_cached_index()
        idx_data = build_index(config_path, cache_path, only_servers=set(imported), existing=prev)
        for name in imported:
            srv = idx_data.get("servers", {}).get(name, {})
            indexed_summary[name] = {"tools": len(srv.get("tools", [])), "error": srv.get("error")}

    return {
        "source": str(src_path),
        "imported": imported,
        "skipped": skipped,
        "indexed": indexed_summary,
    }


def _backup_once(path: Path) -> None:
    if path.exists():
        bak = path.with_name(path.name + ".bak")
        bak.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")


def _disable_imported_in_json(src_path: Path, kind: str, names: list[str]) -> None:
    doc = load_json_tolerant(src_path)
    changed = False
    if kind == "opencode" and isinstance(doc.get("mcp"), dict):
        for n in names:
            if isinstance(doc["mcp"].get(n), dict):
                doc["mcp"][n]["enabled"] = False
                changed = True
    elif kind == "agy" and isinstance(doc.get("mcpServers"), dict):
        for n in names:
            if isinstance(doc["mcpServers"].get(n), dict):
                doc["mcpServers"][n]["disabled"] = True
                changed = True
    if changed:
        _backup_once(src_path)
        src_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _remove_imported_from_claude(src_path: Path, names: list[str]) -> None:
    doc = load_json_tolerant(src_path)
    mcp_map = doc.get("mcpServers")
    if not isinstance(mcp_map, dict):
        return
    changed = False
    for n in names:
        if n in mcp_map:
            del mcp_map[n]
            changed = True
    if changed:
        _backup_once(src_path)
        src_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def command_binary_exists(cmd: list[str]) -> bool:
    """Return True if the server executable exists on PATH or as an explicit path."""
    if not cmd:
        return False
    exe = cmd[0]
    p = Path(exe).expanduser()
    if "/" in exe:
        return p.exists() and os.access(p, os.X_OK)
    return shutil.which(exe) is not None
