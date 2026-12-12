# lazy-mcp

Zero-dependency stdio MCP gateway that collapses N backend MCP servers into 2 tools (`mcp_find` + `mcp_call`) so coding agents save context tokens while keeping on-demand access to browser automation, code graphs, project memory, reverse engineering, or custom tools.

## Features

- **2-tool proxy (`mcp_find` + `mcp_call`)**: eliminates multi-thousand-token MCP schema bloat at session startup.
- **System-prompt friendly discovery**: `initialize.instructions` carries a compact catalog of enabled servers (even inside OpenCode Code Mode).
- **Anti-flooding ranked search**: IDF scoring with intent synonyms and per-server round-robin diversity so a 200-tool server cannot hide 1-tool servers.
- **Ergonomic execution**: supports `server:tool` shorthand, JSON-string or object arguments, dynamic workspace `roots/list`, and schema-hint error recovery.
- **Self-installers**: one command configures `opencode` (with `"codemode": false`), `claude`, `agy` (Antigravity), and `codex`, including permissions and idempotent `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` instruction blocks.
- **Easy server onboarding**: `lazy-mcp add`, `remove`, `enable`, `disable`, `list`, `import`, and `doctor`.

## Install

```bash
git clone <your-repo-url> lazy-mcp
cd lazy-mcp
./install.sh
```

Or install into a Python environment via PEP 621:

```bash
pip install -e .
```

Wire an agent automatically:

```bash
# OpenCode (sets codemode: false + updates ~/.config/opencode/AGENTS.md)
lazy-mcp install opencode

# Wrap existing direct MCPs from an agent automatically:
lazy-mcp install opencode --wrap-existing --keep context-mode

# Other agents:
lazy-mcp install claude
lazy-mcp install agy
lazy-mcp install codex
lazy-mcp install all
```

Always preview first with `--dry-run`. Backup files (`*.bak`) are created before any edit.

## Managing MCP Servers

Add a new MCP server and probe/index it immediately:

```bash
lazy-mcp add playwright \
  --desc "browser automation, page navigation, clicks, screenshots, DOM" \
  -- npx -y @playwright/mcp@latest --browser chrome

lazy-mcp add github \
  --desc "GitHub issues, PRs, repo search" \
  -e GITHUB_TOKEN='$GITHUB_TOKEN' \
  -- npx -y @modelcontextprotocol/server-github
```

Import from JSON or existing agent configs:

```bash
lazy-mcp import claude --keep context-mode
lazy-mcp add mytool --from-json '{"command":"uvx","args":["my-mcp"]}'
```

Inspect, toggle, or troubleshoot:

```bash
lazy-mcp list
lazy-mcp find "screenshot dom"
lazy-mcp disable playwright
lazy-mcp enable playwright
lazy-mcp doctor
```

## Verification

```bash
lazy-mcp test
python3 -m unittest discover -s tests
```
