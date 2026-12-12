#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${LAZY_MCP_BIN_DIR:-$HOME/.local/bin}"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/lazy-mcp"
CONFIG_FILE="${LAZY_MCP_CONFIG:-$CONFIG_DIR/servers.json}"
AGENT=""
WRAP=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --bin-dir DIR      Install symlink into DIR (default: ~/.local/bin)
  --agent TARGET     Run `lazy-mcp install TARGET` (opencode|claude|agy|codex|all|auto)
  --wrap-existing    Import and disable direct local MCPs in the target agent
  -h, --help         Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bin-dir)
      BIN_DIR="$2"
      shift 2
      ;;
    --agent)
      AGENT="$2"
      shift 2
      ;;
    --wrap-existing)
      WRAP=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

chmod +x "$REPO_DIR/bin/lazy-mcp"
mkdir -p "$BIN_DIR" "$CONFIG_DIR"

TARGET_BIN="$BIN_DIR/lazy-mcp"
if [[ -e "$TARGET_BIN" && ! -L "$TARGET_BIN" ]]; then
  cp "$TARGET_BIN" "$TARGET_BIN.bak"
fi
ln -sf "$REPO_DIR/bin/lazy-mcp" "$TARGET_BIN"

if [[ ! -f "$CONFIG_FILE" ]]; then
  printf '{\n  "servers": {}\n}\n' > "$CONFIG_FILE"
  echo "Initialized config: $CONFIG_FILE"
fi

echo "Installed: $TARGET_BIN -> $REPO_DIR/bin/lazy-mcp"

if [[ -n "$AGENT" ]]; then
  ARGS=("install" "$AGENT" "--binary" "$TARGET_BIN")
  if [[ "$WRAP" -eq 1 ]]; then
    ARGS+=("--wrap-existing")
  fi
  "$TARGET_BIN" "${ARGS[@]}"
fi
