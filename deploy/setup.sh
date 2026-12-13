#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

chmod 600 "${APP_DIR}/.env"
mkdir -p "${APP_DIR}/data/logs"
chmod 700 "${APP_DIR}/data"

# Disable legacy timer if previously installed
if systemctl is-enabled --quiet sns-bot.timer 2>/dev/null; then
  sudo systemctl disable --now sns-bot.timer
fi

sed "s|/opt/sns-discord-bot|${APP_DIR}|g" "${APP_DIR}/deploy/sns-bot.service" \
  | sudo tee /etc/systemd/system/sns-bot.service >/dev/null

sudo systemctl daemon-reload
sudo systemctl enable --now sns-bot.service

echo "Installed and started sns-bot.service for ${APP_DIR}."
