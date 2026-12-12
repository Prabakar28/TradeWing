#!/usr/bin/env bash
# Pull the latest code onto the VPS and restart TradeWing. Run as root:
#   sudo bash /opt/tradewing/app/deploy/update_server.sh [branch]
set -euo pipefail

BRANCH="${1:-main}"
APP=/opt/tradewing/app

sudo -u tradewing git -C "$APP" fetch origin
sudo -u tradewing git -C "$APP" checkout "$BRANCH"
sudo -u tradewing git -C "$APP" pull --ff-only origin "$BRANCH"
sudo -u tradewing /opt/tradewing/venv/bin/pip install -r "$APP/requirements.txt"
install -m 644 "$APP/deploy/tradewing.service" /etc/systemd/system/tradewing.service
systemctl daemon-reload
systemctl restart tradewing
sleep 2
systemctl --no-pager --lines=15 status tradewing
