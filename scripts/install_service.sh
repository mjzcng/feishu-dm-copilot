#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE="$PROJECT_DIR/systemd/feishu-dm-copilot.service.example"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_DST="$UNIT_DIR/feishu-dm-copilot.service"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3)}"

if [[ ! -f "$PROJECT_DIR/config.toml" ]]; then
  echo "Error: $PROJECT_DIR/config.toml not found."
  echo "Please copy config.example.toml -> config.toml and fill in your Feishu settings first."
  exit 1
fi

mkdir -p "$UNIT_DIR"

sed \
  -e "s|{{PROJECT_DIR}}|$PROJECT_DIR|g" \
  -e "s|{{PYTHON_BIN}}|$PYTHON_BIN|g" \
  -e "s|{{ENV_PATH}}|$PATH|g" \
  "$TEMPLATE" > "$UNIT_DST"

systemctl --user daemon-reload
systemctl --user enable feishu-dm-copilot.service

echo "Installed $UNIT_DST"
echo "Start now:   systemctl --user start feishu-dm-copilot"
echo "Restart:     systemctl --user restart feishu-dm-copilot"
echo "Check logs:  journalctl --user -u feishu-dm-copilot -f"
