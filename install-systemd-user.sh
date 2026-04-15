#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${HOME}/.config/systemd/user"
TARGET_FILE="${TARGET_DIR}/telegram-codex-bridge.service"

mkdir -p "$TARGET_DIR"
install -m 0644 "$SCRIPT_DIR/telegram-codex-bridge.service" "$TARGET_FILE"
systemctl --user daemon-reload
systemctl --user enable --now telegram-codex-bridge.service
systemctl --user status --no-pager telegram-codex-bridge.service || true
