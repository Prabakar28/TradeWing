#!/usr/bin/env bash
# One-time setup of TradeWing on a fresh Ubuntu 24.04 VPS. Run as root:
#
#   curl -fsSL https://raw.githubusercontent.com/Prabakar28/TradeWing/main/deploy/setup_server.sh -o setup_server.sh
#   sudo bash setup_server.sh [branch]
#
# It creates a "tradewing" system user, installs Python, checks out the repository
# into /opt/tradewing/app, installs dependencies into /opt/tradewing/venv, installs
# the systemd service and turns on the firewall (SSH only). Safe to run again: it
# updates the checkout and dependencies, and never touches tradewing.local.json or
# the database.
set -euo pipefail

BRANCH="${1:-main}"
REPO="https://github.com/Prabakar28/TradeWing.git"
BASE=/opt/tradewing
APP="$BASE/app"

if [[ $EUID -ne 0 ]]; then
  echo "Run as root: sudo bash $0 [branch]" >&2
  exit 1
fi

echo "==> Packages"
apt-get update -y
apt-get install -y python3 python3-venv python3-pip git ufw

echo "==> Time zone (logs in IST; the app itself always uses IST for market hours)"
timedatectl set-timezone Asia/Kolkata || true

echo "==> Service user"
id tradewing >/dev/null 2>&1 || useradd --system --create-home --home-dir "$BASE" --shell /usr/sbin/nologin tradewing
mkdir -p "$BASE"
chown tradewing:tradewing "$BASE"

echo "==> Code (branch $BRANCH)"
if [[ -d "$APP/.git" ]]; then
  sudo -u tradewing git -C "$APP" fetch origin
  sudo -u tradewing git -C "$APP" checkout "$BRANCH"
  sudo -u tradewing git -C "$APP" pull --ff-only origin "$BRANCH"
else
  sudo -u tradewing git clone --branch "$BRANCH" "$REPO" "$APP"
fi

echo "==> Python environment"
[[ -d "$BASE/venv" ]] || sudo -u tradewing python3 -m venv "$BASE/venv"
sudo -u tradewing "$BASE/venv/bin/pip" install --upgrade pip
sudo -u tradewing "$BASE/venv/bin/pip" install -r "$APP/requirements.txt"

echo "==> Config file"
if [[ ! -f "$APP/tradewing.local.json" ]]; then
  sudo -u tradewing cp "$APP/tradewing.local.example.json" "$APP/tradewing.local.json"
  echo "    Created $APP/tradewing.local.json from the example. Fill in your Angel One details before starting."
fi
chmod 600 "$APP/tradewing.local.json"
chown tradewing:tradewing "$APP/tradewing.local.json"

echo "==> systemd service"
install -m 644 "$APP/deploy/tradewing.service" /etc/systemd/system/tradewing.service
systemctl daemon-reload
systemctl enable tradewing

echo "==> Firewall: allow SSH only (the dashboard is reached through an SSH tunnel)"
ufw allow OpenSSH
ufw --force enable

cat <<EOF

Done. Next:
  1. Edit the config:   sudo -u tradewing nano $APP/tradewing.local.json
  2. Start the app:     sudo systemctl restart tradewing
  3. Check it:          sudo systemctl status tradewing   and   sudo journalctl -u tradewing -f
  4. On your laptop:    ssh -N -L 8000:127.0.0.1:8000 root@<server-ip>   then open http://127.0.0.1:8000
EOF
