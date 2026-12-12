"""CLI entry point for lazy-mcp gateway, server management, and agent installers."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .gateway import (
    DEFAULT_CACHE,
    DEFAULT_CONFIG,
    DEFAULT_IDLE_TTL,
    LazyGateway,
    build_index,
    search_index,
    serve,
)
from .installers import (
    SUPPORTED_AGENTS,
    detect_installed_agents,
    doctor_report,
    install_agent,
    refresh_installed_instructions,
    uninstall_agent,
)
from .manager import (
    add_server,
    import_servers,
    list_servers,
    parse_env_pairs,
    remove_server,
    set_server_enabled,
)


def run_self_test() -> int:
    """Quick built-in self-test validating stdio lifecycle, search, and error recovery."""
    import tempfile

    mock_server_py = (
        "import sys, json\n"
        "for line in iter(sys.stdin.readline, ''):\n"
        "  msg = json.loads(line)\n"
        "  m, i = msg.get('method'), msg.get('id')\n"
        "  if i is None: continue\n"
        "  if m == 'initialize':\n"
        "    res = {'protocolVersion':'2024-11-05','capabilities':{'tools':{}},'instructions':'Use alpha tools wisely.'}\n"
        "  elif m == 'tools/list':\n"
        "    res = {'tools':[\n"
        "      {'name':'echo_msg','description':'Echo text back','inputSchema':{'$schema':'x','type':'object','properties':{'text':{'type':'string'}},'required':['text']},'outputSchema':{'huge':'strip_me'}},\n"
        "      {'name':'web_lookup','description':'Search the web quickly','inputSchema':{'type':'object','properties':{'q':{'type':'string'}},'required':['q']}}\n"
        "    ]}\n"
        "  elif m == 'tools/call':\n"
        "    args = msg['params']['arguments']\n"
        "    res = {'content':[{'type':'text','text':'OK:' + str(args.get('text',''))}]}\n"
        "  else: res = {}\n"
        "  print(json.dumps({'jsonrpc':'2.0','id':i,'result':res}), flush=True)\n"
    )
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_path = tmp / "servers.json"
        cache_path = tmp / "index.json"
        cfg_path.write_text(json.dumps({
            "servers": {
                "alpha": {
                    "command": [sys.executable, "-c", mock_server_py],
                    "description": "echo and web test server",
                }
            }
        }), encoding="utf-8")

        gw = LazyGateway(cfg_path, cache_path, idle_ttl=0)
        try:
            init = gw.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
            assert init and init["result"]["protocolVersion"] == "2025-03-26"
            assert "alpha" in init["result"]["instructions"]
            assert gw.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

            tools = gw.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
            assert [t["name"] for t in tools] == ["mcp_find", "mcp_call"]
            assert len(gw.clients) == 0

            find_res = json.loads(gw.handle_request({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "mcp_find", "arguments": {"query": "echo text"}},
            })["result"]["content"][0]["text"])
            assert find_res["matches"][0]["tool"] == "echo_msg"
            assert "$schema" not in find_res["matches"][0]["inputSchema"]
            assert len(gw.clients) == 0

            call_res = gw.handle_request({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "mcp_call", "arguments": {"tool": "alpha:echo_msg", "arguments": {"text": "hi"}}},
            })["result"]
            assert call_res["content"][0]["text"] == "OK:hi"
            assert gw.clients["alpha"].is_alive()
        finally:
            gw.shutdown()
        assert not gw.clients.get("alpha") or not gw.clients["alpha"].is_alive()
    print("lazy-mcp self-test PASSED")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lazy-mcp",
        description="Universal 2-tool lazy-loading MCP gateway (mcp_find + mcp_call)",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--idle-ttl", type=int, default=DEFAULT_IDLE_TTL)
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("serve", help="Run stdio MCP gateway server (default)")
    sub.add_parser("index", help="Build or refresh tool index cache")

    p_find = sub.add_parser("find", help="Search indexed MCP tools")
    p_find.add_argument("query", nargs="?", default="*")
    p_find.add_argument("--server", default=None)
    p_find.add_argument("--limit", type=int, default=3)

    p_call = sub.add_parser("call", help="Call a deferred MCP tool directly")
    p_call.add_argument("server")
    p_call.add_argument("tool")
    p_call.add_argument("arguments", nargs="?", default="{}")

    p_add = sub.add_parser("add", help="Add or update a backend MCP server")
    p_add.add_argument("name", help="Server key name (e.g. playwright, github)")
    p_add.add_argument("--desc", "--description", dest="description", default="", help="Short capability summary")
    p_add.add_argument("-e", "--env", action="append", default=[], help="Environment variable KEY=VALUE (repeatable)")
    p_add.add_argument("--cwd", default=None, help="Working directory override")
    p_add.add_argument("--timeout", type=float, default=None, help="RPC timeout seconds (default 60)")
    p_add.add_argument("--from-json", default=None, help="JSON server definition snippet")
    p_add.add_argument("--no-index", action="store_true", help="Skip immediate probe/index")
    p_add.add_argument("command", nargs="*", help="Command tokens (pass `-- cmd args...` if command contains flags)")

    p_rm = sub.add_parser("remove", aliases=["rm"], help="Remove a configured backend MCP server")
    p_rm.add_argument("name")

    p_en = sub.add_parser("enable", help="Enable a backend MCP server")
    p_en.add_argument("name")

    p_dis = sub.add_parser("disable", help="Disable a backend MCP server")
    p_dis.add_argument("name")

    sub.add_parser("list", aliases=["ls"], help="List configured servers and indexed tool counts")

    p_imp = sub.add_parser("import", help="Import existing MCP servers from opencode/claude/agy/codex or JSON file")
    p_imp.add_argument("source", help="Agent name (opencode, claude, agy, codex) or JSON file path")
    p_imp.add_argument("--keep", default="", help="Comma-separated server names to keep untouched")
    p_imp.add_argument("--disable-direct", action="store_true", help="Disable/remove imported entries from source config")
    p_imp.add_argument("--include-disabled", action="store_true", help="Also import disabled entries")
    p_imp.add_argument("--no-index", action="store_true", help="Skip immediate probe/index")

    p_inst = sub.add_parser("install", help="Install lazy-mcp into one or more coding agents")
    p_inst.add_argument("agent", nargs="?", default="auto", help="opencode, claude, agy, codex, all, or auto")
    p_inst.add_argument("--binary", default=None, help="Explicit lazy-mcp executable path")
    p_inst.add_argument("--wrap-existing", action="store_true", help="Import & disable existing direct local MCPs in agent")
    p_inst.add_argument("--keep", default="context-mode", help="Comma-separated servers to keep direct when --wrap-existing is set")
    p_inst.add_argument("--no-instructions", action="store_true", help="Do not update AGENTS.md/CLAUDE.md/GEMINI.md")
    p_inst.add_argument("--dry-run", action="store_true", help="Print planned changes without editing files")

    p_uninst = sub.add_parser("uninstall", help="Remove lazy-mcp config from an agent")
    p_uninst.add_argument("agent", choices=SUPPORTED_AGENTS)
    p_uninst.add_argument("--dry-run", action="store_true")

    sub.add_parser("doctor", help="Check servers, binaries, cache health, and agent wiring")
    sub.add_parser("test", help="Run built-in self-test")
    return parser


def _refresh_if_default_config(config_path: Path) -> list[str]:
    if config_path.resolve() != DEFAULT_CONFIG.resolve():
        return []
    return refresh_installed_instructions(config_path)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    after_sep: list[str] = []
    if "--" in raw_argv:
        sep = raw_argv.index("--")
        after_sep = raw_argv[sep + 1 :]
        raw_argv = raw_argv[:sep]

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    cmd = args.cmd or "serve"

    if cmd == "test":
        return run_self_test()

    if cmd == "index":
        prev = LazyGateway(args.config, args.cache, idle_ttl=0)._load_cached_index()
        data = build_index(args.config, args.cache, existing=prev)
        total = 0
        for name, srv in data["servers"].items():
            cnt = len(srv.get("tools", []))
            total += cnt
            err = f" ERROR: {srv['error']}" if srv.get("error") else ""
            print(f"{name}: {cnt} tools{err}")
        size = args.cache.stat().st_size if args.cache.exists() else 0
        print(f"Indexed {total} tools -> {args.cache} ({size} bytes)")
        return 0

    if cmd == "find":
        gw = LazyGateway(args.config, args.cache, idle_ttl=0)
        res = search_index(gw._ensure_index(), args.query, args.server, args.limit)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if cmd == "call":
        gw = LazyGateway(args.config, args.cache, idle_ttl=0)
        try:
            res = gw._call_local_tool("mcp_call", {"server": args.server, "tool": args.tool, "arguments": args.arguments})
            print(json.dumps(res, indent=2, ensure_ascii=False))
        finally:
            gw.shutdown()
        return 0

    if cmd == "add":
        cmd_tokens = after_sep if after_sep else list(args.command)
        env = parse_env_pairs(args.env) if args.env else None
        _entry, info = add_server(
            args.config,
            args.cache,
            args.name,
            command=cmd_tokens or None,
            description=args.description,
            env=env,
            cwd=args.cwd,
            timeout=args.timeout,
            from_json=args.from_json,
            run_index=not args.no_index,
        )
        updated_md = _refresh_if_default_config(args.config)
        if info is None:
            print(f"Added '{args.name}' -> {args.config} (index skipped)")
        elif info.get("error"):
            print(f"Added '{args.name}' -> {args.config} (probe failed: {info['error']})")
        else:
            print(f"Added '{args.name}' ({len(info.get('tools', []))} tools indexed) -> {args.config}")
        for md in updated_md:
            print(f"Refreshed instructions: {md}")
        return 0

    if cmd in ("remove", "rm"):
        if not remove_server(args.config, args.cache, args.name):
            print(f"Server '{args.name}' not found in {args.config}", file=sys.stderr)
            return 1
        _refresh_if_default_config(args.config)
        print(f"Removed '{args.name}' from {args.config}")
        return 0

    if cmd in ("enable", "disable"):
        enabled = cmd == "enable"
        try:
            set_server_enabled(args.config, args.name, enabled)
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        _refresh_if_default_config(args.config)
        print(f"{'Enabled' if enabled else 'Disabled'} '{args.name}' in {args.config}")
        return 0

    if cmd in ("list", "ls"):
        rows = list_servers(args.config, args.cache)
        if not rows:
            print(f"No servers configured in {args.config}")
            return 0
        for r in rows:
            state = "enabled" if r["enabled"] else "disabled"
            err = f" [ERROR: {r['error']}]" if r.get("error") else ""
            print(f"- {r['name']} ({state}, {r['tool_count']} tools): {r['description'] or ' '.join(r['command'])}{err}")
        return 0

    if cmd == "import":
        keep = {s.strip() for s in args.keep.split(",") if s.strip()}
        res = import_servers(
            args.source,
            args.config,
            args.cache,
            keep=keep,
            disable_source=args.disable_direct,
            include_disabled=args.include_disabled,
            run_index=not args.no_index,
        )
        _refresh_if_default_config(args.config)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if cmd == "install":
        targets: list[str]
        if args.agent == "all":
            targets = list(SUPPORTED_AGENTS)
        elif args.agent == "auto":
            targets = detect_installed_agents()
            if not targets:
                print("No supported agents detected; pass explicit target (opencode, claude, agy, codex).", file=sys.stderr)
                return 1
        else:
            targets = [args.agent]
        keep = {s.strip() for s in args.keep.split(",") if s.strip()}
        results: list[dict[str, Any]] = []
        for t in targets:
            results.append(install_agent(
                t,
                args.config,
                args.cache,
                binary=args.binary,
                wrap_existing=args.wrap_existing,
                keep=keep,
                dry_run=args.dry_run,
                skip_instructions=args.no_instructions,
            ))
        print(json.dumps(results if len(results) > 1 else results[0], indent=2, ensure_ascii=False))
        return 0

    if cmd == "uninstall":
        res = uninstall_agent(args.agent, dry_run=args.dry_run)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if cmd == "doctor":
        rep = doctor_report(args.config, args.cache)
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        return 0

    return serve(args.config, args.cache, args.idle_ttl)
