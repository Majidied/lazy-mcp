"""Core stdio MCP gateway: indexing, ranked multi-server discovery, and lazy execution."""

from __future__ import annotations

import atexit
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from . import __version__

DEFAULT_CONFIG = Path(os.environ.get("LAZY_MCP_CONFIG", "~/.config/lazy-mcp/servers.json")).expanduser()
DEFAULT_CACHE = Path(os.environ.get("LAZY_MCP_CACHE", "~/.cache/lazy-mcp/index.json")).expanduser()
DEFAULT_IDLE_TTL = int(os.environ.get("LAZY_MCP_IDLE_TTL", "300"))
FAILED_RETRY_BACKOFF = 60
PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "lazy-mcp", "version": __version__}
TOKEN_RE = re.compile(r"[a-z0-9]+")

STOPWORDS = frozenset({
    "a", "an", "and", "call", "do", "find", "for", "get", "help", "in",
    "list", "mcp", "need", "of", "on", "or", "please", "run", "the", "to",
    "tool", "tools", "use", "using", "want", "with",
})

SYNONYMS: dict[str, tuple[str, ...]] = {
    "fetch": ("read", "get", "url", "page", "http", "webpage"),
    "open": ("navigate", "url", "page", "visit"),
    "visit": ("navigate", "url", "page", "open"),
    "browse": ("browser", "navigate", "page", "snapshot"),
    "webpage": ("browser", "navigate", "page", "snapshot", "dom"),
    "website": ("browser", "navigate", "page", "snapshot", "url"),
    "web": ("search", "browser", "navigate", "fetch", "url"),
    "url": ("navigate", "fetch", "page", "read", "http"),
    "dom": ("snapshot", "browser", "evaluate", "html"),
    "html": ("snapshot", "evaluate", "dom", "page"),
    "scrape": ("fetch", "navigate", "snapshot", "evaluate", "page"),
    "screenshot": ("screenshot", "capture", "image", "browser"),
    "render": ("render", "preview", "output", "build"),
    "click": ("click", "select", "press", "interact"),
    "google": ("search", "web", "query", "find"),
    "search": ("find", "query", "lookup", "explore"),
    "news": ("search", "web", "articles", "latest"),
    "online": ("search", "web", "fetch", "url"),
    "internet": ("search", "web", "fetch", "url"),
    "callers": ("explore", "xref", "procedure", "call", "graph"),
    "dependency": ("explore", "dependencies", "blast", "radius", "graph"),
    "dependencies": ("explore", "dependency", "blast", "radius", "graph"),
    "architecture": ("explore", "graph", "structure", "overview"),
    "blast": ("radius", "impact", "dependency", "graph"),
    "symbol": ("explore", "definition", "reference", "search"),
    "codebase": ("explore", "repository", "graph", "structure"),
    "memory": ("note", "decision", "issue", "remember"),
    "remember": ("memory", "note", "decision", "issue"),
    "bug": ("issue", "error", "attempt", "fix"),
    "gotcha": ("note", "warning", "pitfall", "memory"),
    "binary": ("native", "instruction", "function", "decompile"),
    "elf": ("native", "binary", "disassemble"),
    "apk": ("android", "dex", "decompile"),
    "decompile": ("native", "function", "source", "disassemble"),
    "disassemble": ("native", "instruction", "assembly"),
    "github": ("repo", "repository", "readme", "url", "fetch"),
    "repo": ("repository", "readme", "source", "url", "fetch"),
    "repository": ("repo", "readme", "source", "url", "fetch"),
    "readme": ("docs", "documentation", "repo", "fetch", "url"),
    "docs": ("documentation", "guide", "reference", "search", "fetch"),
    "documentation": ("docs", "guide", "reference", "search", "fetch"),
    "video": ("render", "animation", "media", "preview"),
    "animation": ("video", "render", "motion", "scene"),
}


def tokenize(text: str) -> list[str]:
    """Split camelCase, snake_case, and prose into lowercase alphanumeric tokens."""
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    return TOKEN_RE.findall(expanded.lower())


def trim_text(text: str, max_len: int) -> str:
    """Collapse whitespace and trim long text while keeping key prefix context."""
    s = " ".join((text or "").split())
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def compact_schema(schema: Any) -> dict[str, Any]:
    """Strip verbose JSON Schema boilerplate and trim property descriptions."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    cleaned = {k: v for k, v in schema.items() if k != "$schema"}
    if cleaned.get("additionalProperties") is False:
        cleaned.pop("additionalProperties", None)
    props = cleaned.get("properties")
    if isinstance(props, dict):
        new_props = {}
        for k, v in props.items():
            if isinstance(v, dict):
                nv = {pk: pv for pk, pv in v.items() if pk != "$schema"}
                if isinstance(nv.get("description"), str):
                    nv["description"] = trim_text(nv["description"], 320)
                new_props[k] = nv
            else:
                new_props[k] = v
        cleaned["properties"] = new_props
    return cleaned or {"type": "object", "properties": {}}


def _schema_type_str(node: Any) -> str:
    """Format a JSON Schema property node as a compact TypeScript type."""
    if not isinstance(node, dict):
        return "any"
    if isinstance(node.get("enum"), list) and node["enum"]:
        vals = [json.dumps(v, ensure_ascii=False) for v in node["enum"][:5]]
        if len(node["enum"]) > 5:
            vals.append("...")
        return " | ".join(vals)
    for comb in ("anyOf", "oneOf"):
        variants = node.get(comb)
        if isinstance(variants, list) and variants:
            parts: list[str] = []
            for sub in variants:
                t = _schema_type_str(sub)
                if t not in parts:
                    parts.append(t)
            return " | ".join(parts) if parts else "any"
    t = node.get("type")
    if isinstance(t, list) and t:
        return " | ".join(str(x) for x in t)
    if t == "array":
        items = node.get("items")
        elem = _schema_type_str(items) if isinstance(items, dict) else "any"
        if " | " in elem:
            return f"Array<{elem}>"
        return f"{elem}[]"
    if isinstance(t, str) and t:
        return t
    if isinstance(node.get("properties"), dict):
        return "object"
    return "any"


def format_ts_signature(tool_name: str, schema: Any) -> str:
    """Render compact TypeScript-style signature: tool(req: type, opt?: type)."""
    if not isinstance(schema, dict):
        return f"{tool_name}()"
    props = schema.get("properties")
    if not isinstance(props, dict) or not props:
        return f"{tool_name}()"
    req_list = schema.get("required") if isinstance(schema.get("required"), list) else []
    req_set = {str(r) for r in req_list}
    ordered_keys = [k for k in req_list if k in props] + [k for k in props if k not in req_set]
    params: list[str] = []
    for key in ordered_keys:
        mark = "" if key in req_set else "?"
        params.append(f"{key}{mark}: {_schema_type_str(props.get(key))}")
    return f"{tool_name}({', '.join(params)})"


def _matches_schema_node(val: Any, node: Any) -> bool:
    """Lightweight type/enum check for pre-flight MCP argument validation."""
    if not isinstance(node, dict):
        return True
    if "enum" in node and isinstance(node["enum"], list):
        return val in node["enum"]
    for comb in ("anyOf", "oneOf"):
        variants = node.get(comb)
        if isinstance(variants, list) and variants:
            return any(_matches_schema_node(val, sub) for sub in variants)
    expected = node.get("type")
    if expected is None:
        return True
    types = expected if isinstance(expected, list) else [expected]
    for typ in types:
        if typ == "null" and val is None:
            return True
        if typ == "string" and isinstance(val, str):
            return True
        if typ == "boolean" and isinstance(val, bool):
            return True
        if typ == "integer" and isinstance(val, int) and not isinstance(val, bool):
            return True
        if typ == "number" and isinstance(val, (int, float)) and not isinstance(val, bool):
            return True
        if typ == "object" and isinstance(val, dict):
            return True
        if typ == "array" and isinstance(val, list):
            items = node.get("items")
            if isinstance(items, dict):
                return all(_matches_schema_node(elem, items) for elem in val)
            return True
    return False


def validate_tool_arguments(schema: Any, args: dict[str, Any]) -> list[str]:
    """Return human-readable validation errors for args against inputSchema."""
    if not isinstance(schema, dict):
        return []
    errors: list[str] = []
    props = schema.get("properties")
    req_raw = schema.get("required")
    req_list = [str(r) for r in req_raw] if isinstance(req_raw, list) else []

    missing = [r for r in req_list if r not in args]
    if missing:
        errors.append(f"missing required parameter(s): {missing}")

    if isinstance(props, dict) and props:
        allow_extra = schema.get("additionalProperties") is True or isinstance(schema.get("additionalProperties"), dict)
        if not allow_extra:
            unknown = [k for k in args if k not in props]
            if unknown:
                errors.append(f"unknown parameter(s): {unknown}; valid keys: {list(props.keys())}")
        for k, v in args.items():
            if k in props and not _matches_schema_node(v, props[k]):
                errors.append(f"invalid type for '{k}': expected {_schema_type_str(props[k])}, got {type(v).__name__}")
    return errors


def is_server_disabled(cfg: dict[str, Any]) -> bool:
    """Support both OpenCode (`enabled: false`) and standard (`disabled: true`) flags."""
    return cfg.get("disabled") is True or cfg.get("enabled") is False


def normalize_server_entry(cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize stdio MCP server entry into lazy-mcp runtime config dict."""
    if not isinstance(cfg, dict) or is_server_disabled(cfg):
        return None
    cmd = cfg.get("command")
    if isinstance(cmd, str):
        cmd = [cmd] + list(cfg.get("args") or [])
    if not isinstance(cmd, list) or not cmd:
        return None
    env = dict(cfg.get("env") or cfg.get("environment") or {})
    return {
        "command": [str(x) for x in cmd],
        "env": {str(k): str(v) for k, v in env.items()},
        "cwd": cfg.get("cwd"),
        "description": str(cfg.get("description") or "").strip(),
        "timeout": float(cfg.get("timeout") or 60),
    }


def load_servers(config_path: Path) -> dict[str, dict[str, Any]]:
    """Read enabled backend MCP server definitions from servers.json."""
    if not config_path.exists():
        return {}
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    raw_servers = raw.get("servers", raw.get("mcpServers", {}))
    out: dict[str, dict[str, Any]] = {}
    for name, cfg in raw_servers.items():
        norm = normalize_server_entry(cfg)
        if norm is not None:
            out[name] = norm
    return out


class BackendClient:
    """Thread-safe lazy stdio JSON-RPC client for one backend MCP server."""

    def __init__(self, name: str, cfg: dict[str, Any], roots: list[dict[str, str]] | None = None):
        self.name = name
        self.cfg = cfg
        self.roots = list(roots or [])
        self.lock = threading.Lock()
        self.proc: subprocess.Popen[bytes] | None = None
        self.responses: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.stderr_tail: deque[str] = deque(maxlen=25)
        self._threads: list[threading.Thread] = []
        self.next_id = 1
        self.last_used = 0.0
        self.instructions = ""

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def set_roots(self, roots: list[dict[str, str]]) -> None:
        self.roots = list(roots)

    def _effective_roots(self) -> list[dict[str, str]]:
        if self.cfg.get("cwd"):
            cwd = Path(str(self.cfg["cwd"])).expanduser().resolve()
            return [{"uri": cwd.as_uri(), "name": cwd.name}]
        if self.roots:
            return self.roots
        cwd = Path(os.getcwd()).resolve()
        return [{"uri": cwd.as_uri(), "name": cwd.name}]

    def _stdout_reader(self, proc: subprocess.Popen[bytes], q: queue.Queue[dict[str, Any] | None]) -> None:
        assert proc.stdout is not None
        try:
            for raw_line in iter(proc.stdout.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if not line.startswith("{"):
                    self.stderr_tail.append(f"stdout: {line[:120]}")
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    self.stderr_tail.append(f"stdout: {line[:120]}")
                    continue
                if isinstance(msg, dict) and "id" in msg and "method" in msg and "result" not in msg and "error" not in msg:
                    self._reply_server_request(proc, msg)
                    continue
                if isinstance(msg, dict):
                    q.put(msg)
        finally:
            q.put(None)

    def _stderr_reader(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stderr is not None
        for raw_line in iter(proc.stderr.readline, b""):
            text = raw_line.decode("utf-8", errors="replace").rstrip()
            if text:
                self.stderr_tail.append(text)

    def _reply_server_request(self, proc: subprocess.Popen[bytes], msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method == "roots/list":
            result: Any = {"roots": self._effective_roots()}
        elif method == "ping":
            result = {}
        else:
            self._send_raw(proc, {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": f"Unsupported: {method}"}})
            return
        self._send_raw(proc, {"jsonrpc": "2.0", "id": msg["id"], "result": result})

    @staticmethod
    def _send_raw(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
        assert proc.stdin is not None
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        proc.stdin.write(data)
        proc.stdin.flush()

    def _ensure_started(self) -> None:
        if self.is_alive():
            return
        self.close_unlocked()
        env = os.environ.copy()
        env.update(self.cfg["env"])
        cwd = str(Path(str(self.cfg["cwd"])).expanduser()) if self.cfg.get("cwd") else os.getcwd()
        self.responses = queue.Queue()
        self.stderr_tail.clear()
        self.proc = subprocess.Popen(
            self.cfg["command"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
        t_out = threading.Thread(target=self._stdout_reader, args=(self.proc, self.responses), daemon=True)
        t_err = threading.Thread(target=self._stderr_reader, args=(self.proc,), daemon=True)
        t_out.start()
        t_err.start()
        self._threads = [t_out, t_err]
        init = self._rpc_unlocked(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"roots": {"listChanged": False}},
                "clientInfo": SERVER_INFO,
            },
            timeout=self.cfg["timeout"],
        )
        self.instructions = str(init.get("instructions") or "").strip()
        assert self.proc is not None
        self._send_raw(self.proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.last_used = time.monotonic()

    def _rpc_unlocked(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        assert self.proc is not None
        req_id = self.next_id
        self.next_id += 1
        self._send_raw(self.proc, {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"MCP server '{self.name}' timed out on {method} ({timeout}s)")
            try:
                msg = self.responses.get(timeout=rem)
            except queue.Empty as exc:
                raise TimeoutError(f"MCP server '{self.name}' timed out on {method} ({timeout}s)") from exc
            if msg is None:
                err_tail = " | ".join(list(self.stderr_tail)[-5:])
                raise RuntimeError(f"MCP server '{self.name}' exited unexpectedly. {err_tail}".strip())
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                raise RuntimeError(json.dumps(msg["error"]))
            return msg.get("result") or {}

    def list_tools(self) -> tuple[str, list[dict[str, Any]]]:
        with self.lock:
            self._ensure_started()
            tools: list[dict[str, Any]] = []
            cursor: str | None = None
            while True:
                params = {"cursor": cursor} if cursor else {}
                res = self._rpc_unlocked("tools/list", params, timeout=self.cfg["timeout"])
                tools.extend(res.get("tools") or [])
                cursor = res.get("nextCursor")
                if not cursor:
                    break
            self.last_used = time.monotonic()
            return self.instructions, tools

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            last_err: Exception | None = None
            for attempt in range(2):
                started_now = not self.is_alive()
                try:
                    self._ensure_started()
                except (RuntimeError, TimeoutError) as exc:
                    last_err = exc
                    self.close_unlocked()
                    if attempt == 0:
                        continue
                    raise
                try:
                    res = self._rpc_unlocked(
                        "tools/call",
                        {"name": tool_name, "arguments": arguments},
                        timeout=self.cfg["timeout"],
                    )
                    self.last_used = time.monotonic()
                    return res
                except RuntimeError as exc:
                    last_err = exc
                    if attempt == 0 and (not self.is_alive() or started_now):
                        self.close_unlocked()
                        continue
                    raise
            raise last_err or RuntimeError(f"Failed calling {self.name}:{tool_name}")

    def close_unlocked(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=2)
        for t in self._threads:
            t.join(timeout=0.5)
        self._threads = []
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass

    def close(self) -> None:
        with self.lock:
            self.close_unlocked()


def probe_server(name: str, cfg: dict[str, Any], roots: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Start one server transiently to extract compact tool metadata, then close it."""
    client = BackendClient(name, cfg, roots=roots)
    try:
        instructions, tools = client.list_tools()
        compact_tools = [
            {
                "name": t["name"],
                "description": trim_text(str(t.get("description") or ""), 500),
                "inputSchema": compact_schema(t.get("inputSchema")),
            }
            for t in tools
        ]
        return {
            "description": cfg["description"],
            "instructions": trim_text(instructions, 600),
            "tools": compact_tools,
        }
    finally:
        client.close()


def _write_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    tmp.replace(cache_path)


def build_index(
    config_path: Path,
    cache_path: Path,
    only_servers: set[str] | None = None,
    existing: dict[str, Any] | None = None,
    roots: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Index configured MCP servers concurrently and persist compact cache."""
    servers = load_servers(config_path)
    prev_servers = (existing or {}).get("servers", {})
    targets = {name: cfg for name, cfg in servers.items() if only_servers is None or name in only_servers}

    indexed: dict[str, Any] = {}
    if only_servers is not None:
        for name in servers:
            if name not in targets and name in prev_servers:
                indexed[name] = prev_servers[name]

    if targets:
        with ThreadPoolExecutor(max_workers=max(1, min(4, len(targets)))) as pool:
            futures = {pool.submit(probe_server, name, cfg, roots): name for name, cfg in targets.items()}
            for fut in as_completed(futures):
                name = futures[fut]
                try:
                    indexed[name] = fut.result()
                except Exception as exc:
                    indexed[name] = {
                        "description": servers[name]["description"],
                        "instructions": "",
                        "tools": [],
                        "error": str(exc),
                        "failed_at": int(time.time()),
                    }

    ordered = {name: indexed[name] for name in servers if name in indexed}
    payload = {
        "version": 2,
        "config_mtime": config_path.stat().st_mtime if config_path.exists() else 0.0,
        "generated_at": int(time.time()),
        "servers": ordered,
    }
    _write_cache(cache_path, payload)
    return payload


def extract_param_tokens(schema: dict[str, Any]) -> list[str]:
    """Extract parameter keys and descriptions for search scoring."""
    props = schema.get("properties")
    if not isinstance(props, dict):
        return []
    tokens: list[str] = []
    for k, v in props.items():
        tokens.extend(tokenize(str(k)))
        if isinstance(v, dict) and v.get("description"):
            tokens.extend(tokenize(str(v["description"])))
    return tokens


def _catalog_summary(servers: dict[str, Any], server_filter: str | None) -> dict[str, Any]:
    """Return compact per-server capability catalog without dumping 200+ raw names."""
    if server_filter:
        srv = servers.get(server_filter)
        if not srv:
            return {"mode": "catalog", "servers": {}, "available_servers": list(servers)}
        entry: dict[str, Any] = {
            "description": srv.get("description", ""),
            "tool_count": len(srv.get("tools", [])),
            "tools": [
                {
                    "name": t["name"],
                    "signature": format_ts_signature(t["name"], t.get("inputSchema")),
                    "description": trim_text(t.get("description", ""), 180),
                }
                for t in srv.get("tools", [])
            ],
        }
        if srv.get("error"):
            entry["error"] = srv["error"]
        return {"mode": "catalog", "servers": {server_filter: entry}}

    by_srv: dict[str, Any] = {}
    for srv_name, srv in servers.items():
        tools = srv.get("tools", [])
        item: dict[str, Any] = {
            "description": srv.get("description", ""),
            "tool_count": len(tools),
            "sample_tools": [t["name"] for t in tools[:8]],
        }
        if srv.get("error"):
            item["error"] = srv["error"]
        by_srv[srv_name] = item
    return {
        "mode": "catalog",
        "hint": "Call mcp_find(query='<keywords>') or mcp_find(query='*', server='<name>') to inspect inputSchemas.",
        "servers": by_srv,
    }


def _select_diverse(scored: list[tuple[float, dict[str, Any]]], limit: int) -> list[tuple[float, dict[str, Any]]]:
    """Pick top matches with score-guarded diversity so weak servers cannot bury strong matches."""
    if not scored:
        return []
    top_score = scored[0][0]
    by_server: dict[str, list[tuple[float, dict[str, Any]]]] = {}
    for item in scored:
        by_server.setdefault(item[1]["server"], []).append(item)
    server_order = sorted(by_server.keys(), key=lambda s: -by_server[s][0][0])

    # First keep servers whose best match is competitive (>= 50% of top score) in round-robin.
    picked: list[tuple[float, dict[str, Any]]] = []
    picked_ids: set[str] = set()
    idx = 0
    while len(picked) < limit:
        progressed = False
        for srv in server_order:
            bucket = by_server[srv]
            if idx < len(bucket) and bucket[idx][0] >= top_score * 0.5:
                item = bucket[idx]
                picked.append(item)
                picked_ids.add(item[1]["full_id"])
                progressed = True
                if len(picked) >= limit:
                    break
        if not progressed:
            break
        idx += 1
    if len(picked) < limit:
        for item in scored:
            if item[1]["full_id"] not in picked_ids:
                picked.append(item)
                if len(picked) >= limit:
                    break
    return picked


def search_index(
    index_data: dict[str, Any],
    query: str,
    server_filter: str | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Search indexed MCP tools with IDF weighting, synonyms, and per-server diversity."""
    servers = index_data.get("servers", {})
    limit = max(1, min(15, int(limit)))
    q = (query or "").strip()

    if not q or q.lower() in ("*", "list", "all"):
        return _catalog_summary(servers, server_filter)

    raw_tokens = tokenize(q)
    meaningful_tokens = [tok for tok in raw_tokens if tok not in STOPWORDS]
    if not meaningful_tokens and not server_filter:
        # Generic query like "tool" or "use mcp": return compact catalog + 1 representative tool per server.
        docs_by_srv = [
            {
                "server": srv_name,
                "tool": srv["tools"][0]["name"],
                "signature": format_ts_signature(srv["tools"][0]["name"], srv["tools"][0].get("inputSchema")),
                "description": srv["tools"][0].get("description", ""),
                "inputSchema": srv["tools"][0].get("inputSchema") or {},
            }
            for srv_name, srv in servers.items()
            if srv.get("tools")
        ]
        res = _catalog_summary(servers, None)
        res["sample_matches"] = docs_by_srv[:limit]
        return res

    docs: list[dict[str, Any]] = []
    df: Counter[str] = Counter()
    for srv_name, srv in servers.items():
        if server_filter and srv_name != server_filter:
            continue
        srv_toks = set(tokenize(srv_name + " " + srv.get("description", "")))
        for tool in srv.get("tools", []):
            t_toks = set(tokenize(tool["name"]))
            d_toks = set(tokenize(tool.get("description", "")))
            p_toks = set(extract_param_tokens(tool.get("inputSchema") or {}))
            for tok in (srv_toks | t_toks | d_toks | p_toks):
                df[tok] += 1
            docs.append({
                "server": srv_name,
                "tool": tool["name"],
                "description": tool.get("description", ""),
                "inputSchema": tool.get("inputSchema") or {},
                "instructions": srv.get("instructions", ""),
                "srv_toks": srv_toks,
                "t_toks": t_toks,
                "d_toks": d_toks,
                "p_toks": p_toks,
                "full_id": f"{srv_name}:{tool['name']}".lower(),
            })

    if server_filter and server_filter not in servers:
        return {"matches": [], "total_matches": 0, "available_servers": list(servers)}

    n_docs = max(1, len(docs))
    q_lower = q.lower()
    active_tokens = meaningful_tokens or raw_tokens
    expanded_tokens: list[tuple[str, float]] = []
    seen_exp: set[str] = set()
    for tok in active_tokens:
        if tok not in seen_exp:
            expanded_tokens.append((tok, 1.0))
            seen_exp.add(tok)
        for syn in SYNONYMS.get(tok, ()):
            if syn not in seen_exp:
                expanded_tokens.append((syn, 0.45))
                seen_exp.add(syn)

    scored: list[tuple[float, dict[str, Any]]] = []
    for doc in docs:
        score = 0.0
        tool_lower = doc["tool"].lower()
        if q_lower == tool_lower or q_lower == doc["full_id"]:
            score += 60.0
        elif q_lower in tool_lower or q_lower in doc["full_id"]:
            score += 18.0
        for tok, weight in expanded_tokens:
            idf = math.log((n_docs + 1.0) / (df[tok] + 0.5)) + 0.5
            if tok in doc["t_toks"]:
                score += 10.0 * idf * weight
            if tok in doc["srv_toks"]:
                score += 8.0 * idf * weight
            if tok in doc["d_toks"]:
                score += 3.0 * idf * weight
            if tok in doc["p_toks"]:
                score += 2.0 * idf * weight
        if score > 0:
            scored.append((score, doc))

    scored.sort(key=lambda item: (-item[0], item[1]["server"], item[1]["tool"]))
    if not server_filter and len(scored) > 1:
        top_candidates = _select_diverse(scored, limit=limit)
    else:
        top_candidates = scored[:limit]

    picked_ids = {d["full_id"] for _, d in top_candidates}
    remaining_scored = [item for item in scored if item[1]["full_id"] not in picked_ids]

    matches: list[dict[str, Any]] = []
    server_notes: dict[str, str] = {}
    used_bytes = 256
    for idx, (_score, d) in enumerate(top_candidates):
        entry = {
            "server": d["server"],
            "tool": d["tool"],
            "signature": format_ts_signature(d["tool"], d["inputSchema"]),
            "description": d["description"],
            "inputSchema": d["inputSchema"],
        }
        entry_len = len(json.dumps(entry, separators=(",", ":"), ensure_ascii=False))
        note = trim_text(d["instructions"], 180) if d["instructions"] else ""
        extra_note = len(note) + 16 if (note and d["server"] not in server_notes) else 0
        if idx > 0 and used_bytes + entry_len + extra_note > 8000:
            remaining_scored.insert(0, (_score, d))
            continue
        matches.append(entry)
        used_bytes += entry_len
        if note and d["server"] not in server_notes:
            server_notes[d["server"]] = note
            used_bytes += extra_note

    more = [
        f"{item[1]['server']}:{format_ts_signature(item[1]['tool'], item[1]['inputSchema'])}"
        for item in remaining_scored[:15]
    ]
    out: dict[str, Any] = {"matches": matches, "total_matches": len(scored)}
    if server_notes:
        out["server_instructions"] = server_notes
    if more:
        out["other_matches"] = more
    return out


class LazyGateway:
    """MCP gateway server exposing only mcp_find and mcp_call."""

    def __init__(self, config_path: Path, cache_path: Path, idle_ttl: int = DEFAULT_IDLE_TTL):
        self.config_path = config_path
        self.cache_path = cache_path
        self.idle_ttl = idle_ttl
        self.servers = load_servers(config_path)
        self.clients: dict[str, BackendClient] = {}
        self.workspace_roots: list[dict[str, str]] = []
        self.index_lock = threading.Lock()
        self.cache_mtime = 0.0
        self.index_data = self._load_cached_index()
        self.stop_event = threading.Event()
        if idle_ttl > 0:
            threading.Thread(target=self._reaper_loop, daemon=True).start()

    def _load_cached_index(self) -> dict[str, Any]:
        if self.cache_path.exists():
            try:
                self.cache_mtime = self.cache_path.stat().st_mtime
                return json.loads(self.cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        return {"version": 2, "config_mtime": 0.0, "servers": {}}

    def _ensure_index(self) -> dict[str, Any]:
        with self.index_lock:
            self.servers = load_servers(self.config_path)
            if self.cache_path.exists():
                disk_mtime = self.cache_path.stat().st_mtime
                if disk_mtime > self.cache_mtime:
                    self.index_data = self._load_cached_index()
            cfg_mtime = self.config_path.stat().st_mtime if self.config_path.exists() else 0.0
            cached_srvs = self.index_data.get("servers", {})
            now = int(time.time())

            if not cached_srvs or self.index_data.get("config_mtime", 0.0) < cfg_mtime:
                self.index_data = build_index(self.config_path, self.cache_path, existing=self.index_data, roots=self.workspace_roots)
            else:
                stale_or_missing = {
                    name
                    for name in self.servers
                    if name not in cached_srvs
                    or (
                        cached_srvs[name].get("error")
                        and not cached_srvs[name].get("tools")
                        and (now - int(cached_srvs[name].get("failed_at", 0))) >= FAILED_RETRY_BACKOFF
                    )
                }
                if stale_or_missing:
                    self.index_data = build_index(
                        self.config_path,
                        self.cache_path,
                        only_servers=stale_or_missing,
                        existing=self.index_data,
                        roots=self.workspace_roots,
                    )

            if self.cache_path.exists():
                self.cache_mtime = self.cache_path.stat().st_mtime
            return self.index_data

    def _get_client(self, server: str) -> BackendClient:
        if server not in self.clients:
            self.clients[server] = BackendClient(server, self.servers[server], roots=self.workspace_roots)
        else:
            self.clients[server].set_roots(self.workspace_roots)
        return self.clients[server]

    def _reaper_loop(self) -> None:
        while not self.stop_event.wait(30):
            now = time.monotonic()
            for client in list(self.clients.values()):
                if client.lock.acquire(blocking=False):
                    try:
                        if client.is_alive() and (now - client.last_used) >= self.idle_ttl:
                            client.close_unlocked()
                    finally:
                        client.lock.release()

    def shutdown(self) -> None:
        self.stop_event.set()
        for client in list(self.clients.values()):
            client.close()

    def _server_summary_hint(self) -> str:
        parts = []
        for name, cfg in self.servers.items():
            parts.append(f"{name} ({cfg['description']})" if cfg["description"] else name)
        return "; ".join(parts)

    def _sample_server_tool(self) -> tuple[str, str]:
        cached_srvs = self.index_data.get("servers", {})
        for name in self.servers:
            tools = cached_srvs.get(name, {}).get("tools") or []
            if tools and tools[0].get("name"):
                return name, str(tools[0]["name"])
        return "<serverName>", "<toolName>"

    def _build_initialize_instructions(self) -> str:
        cached_srvs = self.index_data.get("servers", {})
        sample_srv, sample_tool = self._sample_server_tool()
        lines = [
            "On-demand MCP gateway (lazy-mcp).",
            "Before falling back to shell workarounds or claiming a capability is missing, check whether one of these wired MCP servers fits the task:",
        ]
        for name, cfg in self.servers.items():
            srv_cache = cached_srvs.get(name, {})
            tools = srv_cache.get("tools", [])
            desc = cfg["description"] or srv_cache.get("description") or trim_text(srv_cache.get("instructions") or "", 100) or "MCP server"
            if tools:
                samples = ", ".join(t["name"] for t in tools[:6])
                lines.append(f"- {name} ({len(tools)} tools): {desc} [e.g. {samples}]")
            else:
                lines.append(f"- {name}: {desc}")
        lines.extend([
            "Workflow:",
            "1. Call mcp_find(query='<keywords>') to discover matching tools, typed signatures, and inputSchemas (use query='*' for the full catalog).",
            f"2. Call mcp_call(tool='{sample_srv}:{sample_tool}', arguments={{...}}) or mcp_call(server='{sample_srv}', tool='{sample_tool}', arguments={{...}}) with arguments matching the schema.",
            "3. Never use the literal word 'server' as the server name.",
        ])
        text = "\n".join(lines)
        return text if len(text) <= 3600 else trim_text(text, 3600)

    def _update_workspace_roots(self, init_params: dict[str, Any]) -> None:
        roots: list[dict[str, str]] = []
        folders = init_params.get("workspaceFolders")
        if isinstance(folders, list):
            for f in folders:
                if isinstance(f, dict) and f.get("uri"):
                    roots.append({"uri": str(f["uri"]), "name": str(f.get("name") or Path(str(f["uri"])).name)})
        if not roots and init_params.get("rootUri"):
            uri = str(init_params["rootUri"])
            roots.append({"uri": uri, "name": Path(uri).name})
        elif not roots and init_params.get("rootPath"):
            p = Path(str(init_params["rootPath"])).expanduser().resolve()
            roots.append({"uri": p.as_uri(), "name": p.name})
        if roots:
            self.workspace_roots = roots
            for client in self.clients.values():
                client.set_roots(roots)

    def tool_definitions(self) -> list[dict[str, Any]]:
        hint = self._server_summary_hint() or "none configured"
        server_names = ", ".join(self.servers.keys()) or "none"
        sample_srv, sample_tool = self._sample_server_tool()
        return [
            {
                "name": "mcp_find",
                "description": (
                    f"Search deferred MCP tools and get typed TypeScript signatures + inputSchema before calling mcp_call. "
                    f"Use query='*' for a compact catalog. Available servers: {hint}."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Keywords, tool name, or '*' to view server catalog",
                        },
                        "server": {
                            "type": "string",
                            "description": f"Optional server filter ({server_names})",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Max schemas to return (default 5, max 15)",
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "mcp_call",
                "description": "Execute a deferred MCP tool discovered via mcp_find (starts backend server lazily on first call).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "server": {
                            "type": "string",
                            "description": f"Real server name ({server_names}); do not use literal 'server'. Optional if tool uses '<serverName>:<toolName>'",
                        },
                        "tool": {
                            "type": "string",
                            "description": f"Exact tool name from mcp_find (e.g. '{sample_tool}') or '<serverName>:<toolName>' (e.g. '{sample_srv}:{sample_tool}')",
                        },
                        "arguments": {
                            "type": "object",
                            "description": "Arguments matching the tool's inputSchema (omit or {} when none required)",
                        },
                    },
                    "required": ["tool"],
                },
            },
        ]

    def handle_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")
        if req_id is None:
            return None  # Notifications require no JSON-RPC response

        if method == "initialize":
            self.servers = load_servers(self.config_path)
            params = msg.get("params") or {}
            self._update_workspace_roots(params)
            client_ver = str(params.get("protocolVersion") or PROTOCOL_VERSION)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_ver,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                    "instructions": self._build_initialize_instructions(),
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            self.servers = load_servers(self.config_path)
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.tool_definitions()}}
        if method == "tools/call":
            params = msg.get("params") or {}
            return {"jsonrpc": "2.0", "id": req_id, "result": self._call_local_tool(params.get("name"), params.get("arguments"))}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def _resolve_server_and_tool(self, server: str, tool: str) -> tuple[str, str, str | None]:
        """Resolve 'server:tool' syntax or unambiguous cached tool names."""
        if ":" in tool:
            prefix, bare = tool.split(":", 1)
            if not server or server == prefix:
                return prefix.strip(), bare.strip(), None
        if server:
            return server, tool, None

        cached = self.index_data.get("servers", {})
        hits = [
            srv_name
            for srv_name in self.servers
            for t in cached.get(srv_name, {}).get("tools", [])
            if t["name"] == tool
        ]
        if len(hits) == 1:
            return hits[0], tool, None
        if len(hits) > 1:
            return "", tool, f"Tool '{tool}' exists on multiple servers {hits}; pass server='<name>'."
        return "", tool, None

    def _lookup_tool_schema(self, server: str, tool: str) -> dict[str, Any] | None:
        cached = self.index_data.get("servers", {}).get(server, {})
        for t in cached.get("tools", []):
            if t.get("name") == tool:
                return t.get("inputSchema")
        return None

    def _error_with_hint(self, server: str, tool: str, msg_text: str) -> dict[str, Any]:
        schema = self._lookup_tool_schema(server, tool)
        if schema is not None:
            sig = format_ts_signature(tool, schema)
            hint = json.dumps(schema, ensure_ascii=False)
            return {"content": [{"type": "text", "text": f"{msg_text}\nSignature: {sig}\nExpected inputSchema: {hint}"}], "isError": True}
        matches = search_index(self.index_data, tool, server_filter=server, limit=3).get("matches", [])
        if matches:
            names = ", ".join(m.get("signature") or m["tool"] for m in matches)
            return {"content": [{"type": "text", "text": f"{msg_text}\nClosest tools on '{server}': {names}"}], "isError": True}
        return {"content": [{"type": "text", "text": msg_text}], "isError": True}

    def _call_local_tool(self, name: str | None, args: Any) -> dict[str, Any]:
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                return {"content": [{"type": "text", "text": "Invalid JSON string in arguments"}], "isError": True}
        args = args if isinstance(args, dict) else {}

        if name == "mcp_find":
            idx = self._ensure_index()
            res = search_index(
                idx,
                query=str(args.get("query") or "*"),
                server_filter=args.get("server") or None,
                limit=int(args.get("limit") or 5),
            )
            return {"content": [{"type": "text", "text": json.dumps(res, separators=(",", ":"), ensure_ascii=False)}]}

        if name == "mcp_call":
            self.servers = load_servers(self.config_path)
            if not self.index_data.get("servers"):
                self._ensure_index()
            raw_server = str(args.get("server") or "").strip()
            raw_tool = str(args.get("tool") or "").strip()
            server, tool, resolve_err = self._resolve_server_and_tool(raw_server, raw_tool)
            if resolve_err:
                return {"content": [{"type": "text", "text": resolve_err}], "isError": True}

            if "arguments" in args:
                tool_args = args.get("arguments")
            else:
                # Fallback: coerce top-level extra keys only when caller omitted `arguments`.
                tool_args = {k: v for k, v in args.items() if k not in ("server", "tool")}

            if isinstance(tool_args, str):
                try:
                    tool_args = json.loads(tool_args)
                except json.JSONDecodeError:
                    return {"content": [{"type": "text", "text": "Invalid JSON string in arguments"}], "isError": True}
            if tool_args is None:
                tool_args = {}
            if not server or not tool or not isinstance(tool_args, dict):
                return {"content": [{"type": "text", "text": "Usage: mcp_call(server='<name>', tool='<toolName>', arguments={...}) or mcp_call(tool='<serverName>:<toolName>', arguments={...})"}], "isError": True}
            if server not in self.servers:
                hint = ""
                if server == "server" and tool in self.servers:
                    hint = f" Do not use literal 'server:' prefix. Call mcp_find(server='{tool}', query='*') first, then pass tool='{tool}:<toolName>'."
                elif server == "server":
                    hint = " Do not use literal 'server:' prefix. Pass a real server name from the Available list."
                return {"content": [{"type": "text", "text": f"Unknown or disabled server: {server}. Available: {list(self.servers)}.{hint}"}], "isError": True}

            cached_srv = self.index_data.get("servers", {}).get(server, {})
            cached_tools = cached_srv.get("tools") or []
            schema = self._lookup_tool_schema(server, tool)
            if cached_tools and schema is None:
                with self.index_lock:
                    self.index_data = build_index(
                        self.config_path,
                        self.cache_path,
                        only_servers={server},
                        existing=self.index_data,
                        roots=self.workspace_roots,
                    )
                    if self.cache_path.exists():
                        self.cache_mtime = self.cache_path.stat().st_mtime
                cached_srv = self.index_data.get("servers", {}).get(server, {})
                cached_tools = cached_srv.get("tools") or []
                schema = self._lookup_tool_schema(server, tool)
            if cached_tools and schema is None:
                return self._error_with_hint(server, tool, f"Unknown tool '{server}:{tool}'")
            if schema is not None:
                val_errors = validate_tool_arguments(schema, tool_args)
                if val_errors:
                    return self._error_with_hint(
                        server,
                        tool,
                        f"Invalid arguments for {server}:{tool}: {'; '.join(val_errors)}",
                    )

            try:
                res = self._get_client(server).call_tool(tool, tool_args)
            except Exception as exc:
                return self._error_with_hint(server, tool, f"mcp_call error ({server}:{tool}): {exc}")

            if isinstance(res, dict) and res.get("isError") is True:
                if schema and res.get("content"):
                    sig = format_ts_signature(tool, schema)
                    res = dict(res)
                    res["content"] = list(res["content"]) + [
                        {"type": "text", "text": f"Signature: {sig}\nExpected inputSchema for {server}:{tool}: {json.dumps(schema, ensure_ascii=False)}"}
                    ]
            return res

        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}


def serve(config_path: Path, cache_path: Path, idle_ttl: int) -> int:
    gw = LazyGateway(config_path, cache_path, idle_ttl=idle_ttl)
    atexit.register(gw.shutdown)

    def handle_sig(_signum: int, _frame: Any) -> None:
        gw.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    try:
        for raw_line in iter(sys.stdin.buffer.readline, b""):
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
                sys.stdout.write(json.dumps(err) + "\n")
                sys.stdout.flush()
                continue
            resp = gw.handle_request(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        gw.shutdown()
    return 0
