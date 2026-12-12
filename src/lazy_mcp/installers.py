"""Self-installers and health checks for OpenCode, Claude Code, Antigravity, and Codex."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

from .gateway import is_server_disabled
from .manager import (
    _backup_once,
    command_binary_exists,
    import_servers,
    list_servers,
    load_json_tolerant,
    read_raw_config,
)

SUPPORTED_AGENTS = ("opencode", "claude", "agy", "codex")
MD_START = "<!-- lazy-mcp:start -->"
MD_END = "<!-- lazy-mcp:end -->"
TOML_START = "# lazy-mcp:start"
TOML_END = "# lazy-mcp:end"


def resolve_binary_path(explicit: str | None = None) -> str:
    """Resolve stable path to the lazy-mcp launcher without dereferencing bin symlinks."""
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    found = shutil.which("lazy-mcp")
    if found:
        return os.path.abspath(found)
    return str((Path(__file__).resolve().parent.parent.parent / "bin" / "lazy-mcp").resolve())


def render_agent_instructions(config_path: Path, agent: str) -> str:
    """Build concise idempotent markdown instructions from enabled servers."""
    raw = read_raw_config(config_path).get("servers", {})
    enabled = [(n, cfg) for n, cfg in raw.items() if isinstance(cfg, dict) and not is_server_disabled(cfg)]
    if agent == "opencode":
        tool_hint = "`lazy-mcp_mcp_find` then `lazy-mcp_mcp_call`"
    elif agent == "claude":
        tool_hint = "`mcp__lazy-mcp__mcp_find` then `mcp__lazy-mcp__mcp_call`"
    else:
        tool_hint = "`mcp_find` then `mcp_call` on `lazy-mcp`"

    lines = [
        MD_START,
        "## On-Demand MCP Tools (`lazy-mcp`)",
        f"Deferred MCP tools are exposed via {tool_hint}.",
        "Always check `mcp_find(query=\"...\")` first when a task needs capabilities in these wrapped servers instead of shelling out or falling back early:",
    ]
    if enabled:
        for name, cfg in enabled:
            desc = str(cfg.get("description") or "").strip() or "MCP server"
            lines.append(f"- `{name}`: {desc}")
    else:
        lines.append("- Use `lazy-mcp add <name> -- <cmd>` to register MCP servers.")
    lines.append(MD_END)
    return "\n".join(lines)


def _upsert_markdown_block(path: Path, block: str, dry_run: bool = False) -> str:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    pattern = re.compile(rf"{re.escape(MD_START)}.*?{re.escape(MD_END)}", re.DOTALL)
    if pattern.search(existing):
        updated = pattern.sub(block, existing, count=1)
    else:
        sep = "\n\n" if existing and not existing.endswith("\n\n") else ("\n" if existing and not existing.endswith("\n") else "")
        updated = existing + sep + block + "\n"
    if updated == existing:
        return "unchanged"
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        _backup_once(path)
        path.write_text(updated, encoding="utf-8")
    return "updated"


def _remove_markdown_block(path: Path, dry_run: bool = False) -> str:
    if not path.exists():
        return "absent"
    existing = path.read_text(encoding="utf-8")
    pattern = re.compile(rf"\n*{re.escape(MD_START)}.*?{re.escape(MD_END)}\n*", re.DOTALL)
    updated, count = pattern.subn("\n\n", existing, count=1)
    if not count:
        return "unchanged"
    updated = updated.strip() + "\n" if updated.strip() else ""
    if not dry_run:
        _backup_once(path)
        path.write_text(updated, encoding="utf-8")
    return "removed"


def _ensure_json_entry(path: Path, updater: Any, dry_run: bool = False) -> str:
    doc = load_json_tolerant(path) if path.exists() else {}
    before = json.dumps(doc, sort_keys=True)
    changed = updater(doc)
    after = json.dumps(doc, sort_keys=True)
    if not changed and before == after:
        return "unchanged"
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        _backup_once(path)
        path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return "updated"


def _agent_paths(agent: str, home: Path) -> dict[str, Path]:
    xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
    if agent == "opencode":
        base = xdg_cfg / "opencode"
        return {"config": base / "opencode.json", "alt": base / "opencode.jsonc", "instructions": base / "AGENTS.md"}
    if agent == "claude":
        return {"config": home / ".claude.json", "settings": home / ".claude" / "settings.json", "instructions": home / ".claude" / "CLAUDE.md"}
    if agent == "agy":
        base = home / ".gemini" / "antigravity-cli"
        return {"config": base / "mcp_config.json", "settings": base / "settings.json", "instructions": home / ".gemini" / "GEMINI.md"}
    if agent == "codex":
        base = home / ".codex"
        return {"config": base / "config.toml", "instructions": base / "AGENTS.md"}
    raise ValueError(f"Unsupported agent '{agent}'. Choose from: {', '.join(SUPPORTED_AGENTS)}")


def _install_opencode(paths: dict[str, Path], binary: str, dry_run: bool) -> dict[str, str]:
    def update(doc: dict[str, Any]) -> bool:
        mcp = doc.setdefault("mcp", {})
        mcp["lazy-mcp"] = {
            "type": "local",
            "command": [binary],
            "enabled": True,
            "codemode": False,
        }
        return True

    return {"config": _ensure_json_entry(paths["config"], update, dry_run=dry_run)}


def _install_claude(paths: dict[str, Path], binary: str, dry_run: bool) -> dict[str, str]:
    def update_cfg(doc: dict[str, Any]) -> bool:
        srvs = doc.setdefault("mcpServers", {})
        srvs["lazy-mcp"] = {"command": binary, "args": []}
        return True

    def update_settings(doc: dict[str, Any]) -> bool:
        perms = doc.setdefault("permissions", {})
        allow = perms.setdefault("allow", [])
        if "mcp__lazy-mcp__*" not in allow:
            allow.append("mcp__lazy-mcp__*")
            return True
        return False

    return {
        "config": _ensure_json_entry(paths["config"], update_cfg, dry_run=dry_run),
        "settings": _ensure_json_entry(paths["settings"], update_settings, dry_run=dry_run),
    }


def _install_agy(paths: dict[str, Path], binary: str, dry_run: bool) -> dict[str, str]:
    def update_cfg(doc: dict[str, Any]) -> bool:
        srvs = doc.setdefault("mcpServers", {})
        srvs["lazy-mcp"] = {"command": binary, "args": []}
        return True

    def update_settings(doc: dict[str, Any]) -> bool:
        perms = doc.setdefault("permissions", {})
        allow = perms.setdefault("allow", [])
        if "mcp(lazy-mcp/*)" not in allow:
            allow.append("mcp(lazy-mcp/*)")
            return True
        return False

    return {
        "config": _ensure_json_entry(paths["config"], update_cfg, dry_run=dry_run),
        "settings": _ensure_json_entry(paths["settings"], update_settings, dry_run=dry_run),
    }


def _install_codex(paths: dict[str, Path], binary: str, dry_run: bool) -> dict[str, str]:
    cfg_path = paths["config"]
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    escaped_bin = binary.replace("\\", "\\\\").replace('"', '\\"')
    block = "\n".join([
        TOML_START,
        "[mcp_servers.lazy-mcp]",
        f'command = "{escaped_bin}"',
        "args = []",
        "startup_timeout_sec = 30",
        TOML_END,
    ])
    marker_re = re.compile(rf"{re.escape(TOML_START)}.*?{re.escape(TOML_END)}", re.DOTALL)
    unmanaged_re = re.compile(r"^\[mcp_servers\.lazy-mcp\][^\[]*", re.MULTILINE)
    if marker_re.search(existing):
        updated = marker_re.sub(block, existing, count=1)
    elif unmanaged_re.search(existing):
        updated = unmanaged_re.sub(block + "\n", existing, count=1)
    else:
        sep = "\n\n" if existing and not existing.endswith("\n\n") else ("\n" if existing and not existing.endswith("\n") else "")
        updated = existing + sep + block + "\n"
    if updated == existing:
        return {"config": "unchanged"}
    if not dry_run:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        _backup_once(cfg_path)
        cfg_path.write_text(updated, encoding="utf-8")
    return {"config": "updated"}


def install_agent(
    agent: str,
    config_path: Path,
    cache_path: Path,
    binary: str | None = None,
    wrap_existing: bool = False,
    keep: set[str] | None = None,
    dry_run: bool = False,
    skip_instructions: bool = False,
    home: Path | None = None,
) -> dict[str, Any]:
    """Install lazy-mcp into one coding agent config + permissions + instructions."""
    if agent not in SUPPORTED_AGENTS:
        raise ValueError(f"Unsupported agent '{agent}'. Choose from: {', '.join(SUPPORTED_AGENTS)}")
    root = home or Path.home()
    paths = _agent_paths(agent, root)
    bin_path = resolve_binary_path(binary)

    import_res = None
    if wrap_existing and not dry_run:
        import_res = import_servers(
            agent,
            config_path=config_path,
            cache_path=cache_path,
            keep=keep,
            disable_source=True,
            run_index=True,
            home=root,
        )

    if agent == "opencode":
        actions = _install_opencode(paths, bin_path, dry_run)
    elif agent == "claude":
        actions = _install_claude(paths, bin_path, dry_run)
    elif agent == "agy":
        actions = _install_agy(paths, bin_path, dry_run)
    else:
        actions = _install_codex(paths, bin_path, dry_run)

    if not skip_instructions:
        md_block = render_agent_instructions(config_path, agent)
        actions["instructions"] = _upsert_markdown_block(paths["instructions"], md_block, dry_run=dry_run)

    return {
        "agent": agent,
        "binary": bin_path,
        "paths": {k: str(v) for k, v in paths.items()},
        "actions": actions,
        "imported": import_res,
        "dry_run": dry_run,
    }


def refresh_installed_instructions(config_path: Path, home: Path | None = None) -> list[str]:
    """Refresh managed instruction blocks in any agent file already containing markers."""
    root = home or Path.home()
    updated: list[str] = []
    for agent in SUPPORTED_AGENTS:
        md_path = _agent_paths(agent, root)["instructions"]
        if not md_path.exists():
            continue
        text = md_path.read_text(encoding="utf-8")
        if MD_START in text and MD_END in text:
            status = _upsert_markdown_block(md_path, render_agent_instructions(config_path, agent), dry_run=False)
            if status == "updated":
                updated.append(str(md_path))
    return updated


def uninstall_agent(agent: str, dry_run: bool = False, home: Path | None = None) -> dict[str, Any]:
    """Remove lazy-mcp config entry and managed instructions from one agent."""
    if agent not in SUPPORTED_AGENTS:
        raise ValueError(f"Unsupported agent '{agent}'")
    root = home or Path.home()
    paths = _agent_paths(agent, root)
    actions: dict[str, str] = {}

    if agent == "opencode" and paths["config"].exists():
        def rm_oc(doc: dict[str, Any]) -> bool:
            mcp = doc.get("mcp")
            if isinstance(mcp, dict) and "lazy-mcp" in mcp:
                del mcp["lazy-mcp"]
                return True
            return False

        actions["config"] = _ensure_json_entry(paths["config"], rm_oc, dry_run=dry_run)
    elif agent in ("claude", "agy") and paths["config"].exists():
        def rm_srv(doc: dict[str, Any]) -> bool:
            srvs = doc.get("mcpServers")
            if isinstance(srvs, dict) and "lazy-mcp" in srvs:
                del srvs["lazy-mcp"]
                return True
            return False

        actions["config"] = _ensure_json_entry(paths["config"], rm_srv, dry_run=dry_run)
    elif agent == "codex" and paths["config"].exists():
        existing = paths["config"].read_text(encoding="utf-8")
        pattern = re.compile(rf"\n*{re.escape(TOML_START)}.*?{re.escape(TOML_END)}\n*", re.DOTALL)
        updated, count = pattern.subn("\n", existing, count=1)
        if count:
            if not dry_run:
                _backup_once(paths["config"])
                paths["config"].write_text(updated.strip() + "\n" if updated.strip() else "", encoding="utf-8")
            actions["config"] = "removed"
        else:
            actions["config"] = "unchanged"

    actions["instructions"] = _remove_markdown_block(paths["instructions"], dry_run=dry_run)
    return {"agent": agent, "actions": actions, "dry_run": dry_run}


def detect_installed_agents(home: Path | None = None) -> list[str]:
    """Return agents whose config directory already exists on this host."""
    root = home or Path.home()
    found: list[str] = []
    for agent in SUPPORTED_AGENTS:
        paths = _agent_paths(agent, root)
        if paths["config"].parent.exists() or paths["config"].exists():
            found.append(agent)
    return found


def doctor_report(config_path: Path, cache_path: Path, home: Path | None = None) -> dict[str, Any]:
    """Run non-destructive health diagnostics for servers, cache, and agent wiring."""
    root = home or Path.home()
    servers = list_servers(config_path, cache_path)
    issues: list[str] = []
    for s in servers:
        if s["enabled"] and not command_binary_exists(s["command"]):
            issues.append(f"server '{s['name']}': executable '{s['command'][0]}' not found in PATH")
        if s["enabled"] and s.get("error"):
            issues.append(f"server '{s['name']}': last index error: {s['error']}")

    agents: dict[str, dict[str, Any]] = {}
    for agent in SUPPORTED_AGENTS:
        paths = _agent_paths(agent, root)
        present = paths["config"].exists()
        wired = False
        notes: list[str] = []
        if present:
            if agent == "opencode":
                doc = load_json_tolerant(paths["config"])
                entry = (doc.get("mcp") or {}).get("lazy-mcp")
                wired = isinstance(entry, dict) and entry.get("enabled") is not False
                if wired and entry.get("codemode") is not False:
                    notes.append("codemode is not false (OpenCode wraps lazy-mcp inside execute)")
                if paths.get("alt") and paths["alt"].exists():
                    alt_doc = load_json_tolerant(paths["alt"])
                    if "mcp" in alt_doc:
                        notes.append("opencode.jsonc also defines mcp keys alongside opencode.json")
            elif agent == "claude":
                doc = load_json_tolerant(paths["config"])
                wired = "lazy-mcp" in (doc.get("mcpServers") or {})
                sdoc = load_json_tolerant(paths["settings"])
                allow = ((sdoc.get("permissions") or {}).get("allow")) or []
                if wired and "mcp__lazy-mcp__*" not in allow:
                    notes.append("permissions.allow in ~/.claude/settings.json lacks mcp__lazy-mcp__*")
            elif agent == "agy":
                doc = load_json_tolerant(paths["config"])
                wired = "lazy-mcp" in (doc.get("mcpServers") or {})
                sdoc = load_json_tolerant(paths["settings"])
                allow = ((sdoc.get("permissions") or {}).get("allow")) or []
                if wired and "mcp(lazy-mcp/*)" not in allow:
                    notes.append("permissions.allow in AGY settings.json lacks mcp(lazy-mcp/*)")
            elif agent == "codex":
                txt = paths["config"].read_text(encoding="utf-8")
                wired = "[mcp_servers.lazy-mcp]" in txt

        md_has_block = paths["instructions"].exists() and MD_START in paths["instructions"].read_text(encoding="utf-8")
        if wired and not md_has_block:
            notes.append(f"{paths['instructions'].name} missing lazy-mcp instruction block")
        agents[agent] = {"present": present, "wired": wired, "notes": notes}
        for n in notes:
            issues.append(f"{agent}: {n}")

    return {
        "binary": resolve_binary_path(),
        "config_path": str(config_path),
        "cache_path": str(cache_path),
        "servers": servers,
        "agents": agents,
        "issues": issues,
    }
