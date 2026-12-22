"""Comprehensive tests for lazy-mcp gateway, ranking, CLI management, and installers."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lazy_mcp.cli import main  # noqa: E402
from lazy_mcp.gateway import LazyGateway, build_index, format_ts_signature, search_index, validate_tool_arguments  # noqa: E402
from lazy_mcp.installers import doctor_report, install_agent, uninstall_agent  # noqa: E402
from lazy_mcp.manager import add_server, import_servers, remove_server, set_server_enabled  # noqa: E402


MOCK_PY = (
    "import sys, json\n"
    "for line in iter(sys.stdin.readline, ''):\n"
    "  msg = json.loads(line)\n"
    "  m, i = msg.get('method'), msg.get('id')\n"
    "  if i is None: continue\n"
    "  if m == 'initialize':\n"
    "    res = {'protocolVersion':'2024-11-05','capabilities':{'tools':{}},'instructions':'Mock instructions.'}\n"
    "  elif m == 'tools/list':\n"
    "    res = {'tools':[\n"
    "      {'name':'echo_msg','description':'Echo text back','inputSchema':{'$schema':'x','type':'object','properties':{'text':{'type':'string'}},'required':['text']}}\n"
    "    ]}\n"
    "  elif m == 'tools/call':\n"
    "    args = msg['params']['arguments']\n"
    "    res = {'content':[{'type':'text','text':'OK:' + str(args.get('text',''))}]}\n"
    "  else: res = {}\n"
    "  print(json.dumps({'jsonrpc':'2.0','id':i,'result':res}), flush=True)\n"
)


class LazyMcpTests(unittest.TestCase):
    def test_search_diversity_prevents_flooding(self) -> None:
        rea_tools = [
            {"name": f"procedure_xref_{i}", "description": "find callers dependency binary symbol", "inputSchema": {"type": "object"}}
            for i in range(50)
        ]
        idx = {
            "servers": {
                "rea": {"description": "reverse engineering binary analysis", "instructions": "", "tools": rea_tools},
                "codegraph": {
                    "description": "codebase graph, architecture, call paths, blast radius",
                    "instructions": "",
                    "tools": [{"name": "codegraph_explore", "description": "Explore call paths and dependencies", "inputSchema": {"type": "object"}}],
                },
                "playwright": {
                    "description": "browser automation, page navigation, screenshots, DOM",
                    "instructions": "",
                    "tools": [{"name": "browser_navigate", "description": "Navigate browser to URL", "inputSchema": {"type": "object"}}],
                },
            }
        }
        res_dep = search_index(idx, "find callers dependency", limit=3)
        servers_hit = [m["server"] for m in res_dep["matches"]]
        self.assertIn("codegraph", servers_hit)

        res_web = search_index(idx, "fetch webpage url", limit=3)
        self.assertEqual(res_web["matches"][0]["server"], "playwright")
        self.assertLessEqual(len(json.dumps(res_web, separators=(",", ":"))), 3600)

        res_cat = search_index(idx, "*", limit=5)
        self.assertEqual(res_cat["mode"], "catalog")
        self.assertEqual(res_cat["servers"]["rea"]["tool_count"], 50)
        self.assertLessEqual(len(res_cat["servers"]["rea"]["sample_tools"]), 8)

        res_generic = search_index(idx, "tool", limit=5)
        self.assertEqual(res_generic["mode"], "catalog")
        self.assertEqual(len(res_generic["sample_matches"]), 3)

    def test_gateway_instructions_and_shorthand_call(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = tmp / "servers.json"
            cache = tmp / "index.json"
            cfg.write_text(json.dumps({
                "servers": {
                    "alpha": {"command": [sys.executable, "-c", MOCK_PY], "description": "echo mock"},
                }
            }), encoding="utf-8")
            gw = LazyGateway(cfg, cache, idle_ttl=0)
            try:
                gw._ensure_index()
                init = gw.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"rootUri": tmp.as_uri()}})
                instr = init["result"]["instructions"]
                self.assertIn("alpha (1 tools): echo mock", instr)
                self.assertIn("echo_msg", instr)

                # Unambiguous bare tool name without server
                res = gw._call_local_tool("mcp_call", {"tool": "echo_msg", "arguments": {"text": "bare"}})
                self.assertEqual(res["content"][0]["text"], "OK:bare")

                # server:tool shorthand
                res2 = gw._call_local_tool("mcp_call", {"tool": "alpha:echo_msg", "text": "flat"})
                self.assertEqual(res2["content"][0]["text"], "OK:flat")

                # Typed signature returned by mcp_find
                found = json.loads(gw._call_local_tool("mcp_find", {"query": "echo_msg"})["content"][0]["text"])
                self.assertEqual(found["matches"][0]["signature"], "echo_msg(text: string)")

                # Pre-flight validation rejects missing required arg, wrong type, unknown key, unknown tool
                bad_req = gw._call_local_tool("mcp_call", {"tool": "alpha:echo_msg", "arguments": {}})
                self.assertTrue(bad_req.get("isError"))
                self.assertIn("missing required parameter", bad_req["content"][0]["text"])
                self.assertIn("Signature: echo_msg(text: string)", bad_req["content"][0]["text"])

                bad_type = gw._call_local_tool("mcp_call", {"tool": "alpha:echo_msg", "arguments": {"text": 123}})
                self.assertTrue(bad_type.get("isError"))
                self.assertIn("invalid type for 'text'", bad_type["content"][0]["text"])

                bad_key = gw._call_local_tool("mcp_call", {"tool": "alpha:echo_msg", "arguments": {"text": "hi", "extra": 1}})
                self.assertTrue(bad_key.get("isError"))
                self.assertIn("unknown parameter(s): ['extra']", bad_key["content"][0]["text"])

                bad_tool = gw._call_local_tool("mcp_call", {"server": "alpha", "tool": "nonexistent", "arguments": {}})
                self.assertTrue(bad_tool.get("isError"))
                self.assertIn("Unknown tool 'alpha:nonexistent'", bad_tool["content"][0]["text"])
            finally:
                gw.shutdown()

    def test_signature_and_validation_helpers(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "urls": {"type": "array", "items": {"type": "string"}},
                "mode": {"enum": ["fast", "deep"]},
                "limit": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            },
            "required": ["urls"],
        }
        self.assertEqual(
            format_ts_signature("web_fetch_exa", schema),
            'web_fetch_exa(urls: string[], mode?: "fast" | "deep", limit?: integer | null)',
        )
        self.assertEqual(validate_tool_arguments(schema, {"urls": ["https://a.com"], "limit": None}), [])
        self.assertTrue(validate_tool_arguments(schema, {"urls": [123]}))
        self.assertTrue(validate_tool_arguments(schema, {"urls": ["a"], "mode": "bad"}))

    def test_cache_recovery_after_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = tmp / "servers.json"
            cache = tmp / "index.json"
            cfg.write_text(json.dumps({
                "servers": {
                    "broken": {"command": ["/nonexistent-binary-xyz"], "description": "broken"}
                }
            }), encoding="utf-8")
            idx = build_index(cfg, cache)
            self.assertIn("error", idx["servers"]["broken"])
            self.assertEqual(idx["servers"]["broken"]["tools"], [])

    def test_cli_add_remove_import_and_installers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "lazy" / "servers.json"
            cache = home / "lazy" / "index.json"

            # Ensure flags after '--' pass verbatim to server command
            rc = main([
                "--config", str(cfg), "--cache", str(cache),
                "add", "demo", "--desc", "demo server", "--no-index",
                "--", sys.executable, "-c", MOCK_PY, "--custom-flag",
            ])
            self.assertEqual(rc, 0)
            saved = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(saved["servers"]["demo"]["command"][0], sys.executable)
            self.assertEqual(saved["servers"]["demo"]["command"][-1], "--custom-flag")
            self.assertEqual(saved["servers"]["demo"]["description"], "demo server")
            self.assertFalse(cache.exists())

            # Seed mock OpenCode, Claude, AGY, Codex files in temp home
            oc_dir = home / ".config" / "opencode"
            oc_dir.mkdir(parents=True)
            (oc_dir / "opencode.json").write_text(json.dumps({
                "mcp": {
                    "existing": {"type": "local", "command": [sys.executable, "-c", MOCK_PY], "enabled": True}
                }
            }), encoding="utf-8")
            claude_dir = home / ".claude"
            claude_dir.mkdir(parents=True)
            (home / ".claude.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
            (claude_dir / "settings.json").write_text(json.dumps({"permissions": {"allow": []}}), encoding="utf-8")

            import_res = import_servers("opencode", cfg, cache, disable_source=True, run_index=False, home=home)
            self.assertEqual(import_res["imported"], ["existing"])
            self.assertFalse(json.loads((oc_dir / "opencode.json").read_text())["mcp"]["existing"]["enabled"])

            for agent in ("opencode", "claude", "agy", "codex"):
                res = install_agent(agent, cfg, cache, binary="/tmp/lazy-mcp", home=home)
                self.assertEqual(res["agent"], agent)

            oc_cfg = json.loads((oc_dir / "opencode.json").read_text())
            self.assertIs(oc_cfg["mcp"]["lazy-mcp"]["codemode"], False)
            self.assertIn("mcp__lazy-mcp__*", json.loads((claude_dir / "settings.json").read_text())["permissions"]["allow"])
            self.assertIn("mcp(lazy-mcp/*)", json.loads((home / ".gemini" / "antigravity-cli" / "settings.json").read_text())["permissions"]["allow"])
            self.assertIn("[mcp_servers.lazy-mcp]", (home / ".codex" / "config.toml").read_text())

            rep = doctor_report(cfg, cache, home=home)
            self.assertTrue(all(rep["agents"][a]["wired"] for a in ("opencode", "claude", "agy", "codex")))

            uninstall_agent("opencode", home=home)
            self.assertNotIn("lazy-mcp", json.loads((oc_dir / "opencode.json").read_text())["mcp"])

            set_server_enabled(cfg, "demo", False)
            self.assertTrue(json.loads(cfg.read_text())["servers"]["demo"]["disabled"])
            self.assertTrue(remove_server(cfg, cache, "demo"))
            add_server(cfg, cache, "demo2", from_json='{"command":"echo","args":["hi"]}', run_index=False)
            self.assertIn("demo2", json.loads(cfg.read_text())["servers"])


if __name__ == "__main__":
    unittest.main()
