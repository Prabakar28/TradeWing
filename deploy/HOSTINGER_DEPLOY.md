# Running TradeWing on a Hostinger VPS

Angel One SmartAPI only accepts calls from the static IP registered on your API app. A Hostinger VPS comes with its own dedicated IP, so the VPS **is** the static IP: TradeWing runs there, Angel One sees that IP, and you open the dashboard from your laptop through a secure SSH tunnel.

```text
Your laptop ──SSH tunnel──► Hostinger VPS (static IP, Mumbai) ──► Angel One SmartAPI
  browser: 127.0.0.1:8000      TradeWing runs 24/7 as a service      sees the registered IP
```

You don't need a domain or web hosting. Buy **VPS** hosting only.

---

## 1. Buy the VPS

1. Go to hostinger.in → **VPS** (KVM VPS, not "Web hosting", "Cloud" or "WordPress").
2. Plan: **KVM 1** (1 vCPU, 4 GB RAM) is enough for TradeWing. Take **KVM 2** if you want headroom.
3. Billing term: longer terms are cheaper per month, but the 1-month price lets you try it first.
4. During setup (in hPanel after paying):
   - **Location: India (Mumbai).** Lowest latency to NSE/BSE and Angel One.
   - **Operating system: plain OS → Ubuntu 24.04 LTS.** Not a panel or app template.
   - **Root password:** a long random one, stored in your password manager.
   - **SSH key:** add your laptop's public key now (see 2a); it's easier than later.
   - Skip the paid extras (daily backups are optional, a dedicated IP is already included).
5. When it's ready, hPanel → **VPS → Overview** shows the **IPv4 address**, for example `203.0.113.25`. This is your static IP. Note it down.

## 2. Connect to the server

### 2a. Create an SSH key on your Mac (once)

```bash
ssh-keygen -t ed25519 -C "tradewing-vps"
```

Press Enter for the default path and set a passphrase. Then show the public key and paste it into hPanel → **VPS → Settings → SSH keys**:

```bash
cat ~/.ssh/id_ed25519.pub
```

### 2b. Log in

```bash
ssh root@203.0.113.25
```

(Use your IP.) The first time, answer `yes` to trust the server.

## 3. Register the static IP with Angel One

1. Log in at **smartapi.angelone.in** → **My Apps** (or **Create an App**).
2. Create an app of type **Trading APIs**, or edit your existing one. TradeWing logs in, reads prices and opens the live feed with this one key.
3. **Primary static IP:** enter the VPS IPv4 from step 1.5. Leave the secondary IP empty unless you have a backup server.
4. **Redirect URL / Postback URL:** `http://127.0.0.1` is fine; TradeWing doesn't use them.
5. Save, and copy the **API key** for the app. An IP can be the primary IP of only one app.

Angel One limits how often the registered IP can be changed, so keep this VPS rather than rebuilding it with a new IP.

## 4. Install TradeWing on the server

Still logged in as root on the VPS:

```bash
curl -fsSL https://raw.githubusercontent.com/Prabakar28/TradeWing/main/deploy/setup_server.sh -o setup_server.sh
sudo bash setup_server.sh main
```

If the deploy files are not on `main` yet, use the branch name in both places instead of `main`, e.g. `.../TradeWing/feature/event-flow-runs-random-days/deploy/setup_server.sh` and `sudo bash setup_server.sh feature/event-flow-runs-random-days`.

The script:

- installs Python 3, git and the firewall
- creates a locked-down `tradewing` user and puts the code in `/opt/tradewing/app`
- creates a virtual environment in `/opt/tradewing/venv` and installs the requirements
- copies `tradewing.local.example.json` to `tradewing.local.json` (permissions 600)
- installs the `tradewing` systemd service (starts on boot, restarts if it crashes)
- turns on the firewall with **only SSH open**

## 5. Fill in the config

```bash
sudo -u tradewing nano /opt/tradewing/app/tradewing.local.json
```

Set at least:

```json
"market_data_provider": "angel_one",
"trading_mode": "paper",
"schedule": { "auto_start": true, "connect_time": "09:00", "disconnect_time": "15:35", "market_holidays": [] },
"angel_one": {
  "api_key": "API key of the app from step 3",
  "client_code": "your Angel One client code",
  "pin": "your 4-digit MPIN",
  "totp_secret": "the TOTP secret (the text code shown when you enable TOTP, not a 6-digit code)"
}
```

Add the year's NSE trading holidays to `market_holidays` as `"YYYY-MM-DD"` dates. Save with Ctrl-O, Enter, Ctrl-X.

## 6. Start it and check it

```bash
sudo systemctl restart tradewing
sudo systemctl status tradewing
sudo journalctl -u tradewing -f
```

`status` should say **active (running)**. `journalctl -f` follows the log; press Ctrl-C to stop following. Check the Angel One connection during market hours, after 09:00 IST on a trading day: the log shows the login, and the dashboard shows prices arriving. To test the login outside market hours, press **Start** on the dashboard; the feed connects but there will be few or no price updates.

## 7. Open the dashboard from your laptop

The dashboard is not exposed to the internet. Open a tunnel from your Mac:

```bash
ssh -N -L 8000:127.0.0.1:8000 root@203.0.113.25
```

Leave that running and open **http://127.0.0.1:8000** in your browser. Stop the tunnel with Ctrl-C; TradeWing keeps running on the server. (If your local TradeWing is also running on port 8000, stop it or use `-L 8001:127.0.0.1:8000` and open port 8001.)

## 8. Updating to new code

After pushing changes to GitHub:

```bash
ssh root@203.0.113.25
sudo bash /opt/tradewing/app/deploy/update_server.sh main
```

It pulls the branch, installs any new requirements and restarts the service. Your config and database are not touched. Avoid restarting during market hours: a restart mid-day loses the opening range for that day.

## 9. Keep it safe

- **Root login by key only.** Once key login works, disable password login:
  `sudo sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config && sudo systemctl restart ssh`
  Keep one SSH session open while you test a second one, so you can't lock yourself out. hPanel's browser terminal also works as a fallback.
- **Security updates:** `sudo apt update && sudo apt upgrade -y` once a month, outside market hours.
- **Credentials** live only in `/opt/tradewing/app/tradewing.local.json` (readable by the `tradewing` user only). Never commit it.
- **Backups:** the trading record is `/opt/tradewing/app/tradewing.db`. Copy it to your Mac now and then:
  `scp root@203.0.113.25:/opt/tradewing/app/tradewing.db ~/tradewing-backup.db`
- Don't open port 8000 in the firewall. If you later want the dashboard on a web address, buy a domain and put it behind HTTPS plus a login (nginx with basic auth and a Let's Encrypt certificate); TradeWing itself has no login.

## Quick reference

| Task | Command (on the VPS) |
|---|---|
| Status | `sudo systemctl status tradewing` |
| Live log | `sudo journalctl -u tradewing -f` |
| Restart | `sudo systemctl restart tradewing` |
| Stop | `sudo systemctl stop tradewing` |
| Edit config | `sudo -u tradewing nano /opt/tradewing/app/tradewing.local.json` |
| Update code | `sudo bash /opt/tradewing/app/deploy/update_server.sh main` |
| Server's public IP | `curl -4 ifconfig.me` |
