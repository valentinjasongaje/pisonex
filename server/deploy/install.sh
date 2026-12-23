#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
#  Pisonex Raspberry Pi installer (Pi 3, 4, 5 — Raspberry Pi OS Lite, Bookworm
#  or Trixie, 64-bit recommended). Same layout as the Orange Pi:
#
#    /opt/pisonex/          git clone of the pisonex repo
#    /opt/pisonex/venv/     Python virtualenv
#    /opt/pisonex/server/   server code, .env, pisonet.db, backups/
#    pisonex.service        systemd unit (runs main.py as root)
#
#  Usage (on the Pi, with sudo):
#    sudo git clone <repo-url> /opt/pisonex
#    sudo bash /opt/pisonex/server/deploy/install.sh
#
#  Safe to re-run: it updates packages, the venv and the service, and never
#  touches an existing .env or pisonet.db. A board set up with the old installer
#  ('pisonet' service, any folder) has its data copied over; the old folder is kept.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

INSTALL_ROOT="/opt/pisonex"
SERVER_DIR="$INSTALL_ROOT/server"
VENV="$INSTALL_ROOT/venv"
SERVICE="pisonex"
UNIT_DST="/etc/systemd/system/$SERVICE.service"
OLD_UNIT="/etc/systemd/system/pisonet.service"

say() { printf '\n\033[1m[%s] %s\033[0m\n' "$1" "$2"; }
die() { printf '\n\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Run as root:  sudo bash $0"

MODEL="$(tr -d '\0' 2>/dev/null </proc/device-tree/model || true)"
case "$MODEL" in
    *"Raspberry Pi"*) echo "Board: $MODEL" ;;
    *) [ "${PISONEX_ANY_BOARD:-0}" = "1" ] || die "This is not a Raspberry Pi (found: ${MODEL:-unknown}).
       Orange Pi:  sudo bash $INSTALL_ROOT/server-orangepi/deploy/install.sh" ;;
esac

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ "$HERE" = "$SERVER_DIR" ] || die "The repo must be cloned to $INSTALL_ROOT (this script is in $HERE).
       sudo git clone <repo-url> $INSTALL_ROOT"
[ -f "$SERVER_DIR/main.py" ] || die "$SERVER_DIR/main.py not found."
[ -f "$INSTALL_ROOT/server-core/app.py" ] || die "$INSTALL_ROOT/server-core not found — the clone is incomplete (git pull)."

say 1/6 "System packages"
apt-get update -qq
# swig + build-essential + python3-dev: the GPIO library (lgpio) has no ready-made
# 64-bit package for Python 3.13 (Raspberry Pi OS Trixie), so pip compiles it
# (under a minute). cloud-guest-utils: growpart, for SD images.
apt-get install -y -qq python3 python3-venv python3-pip python3-dev build-essential \
                        swig cloud-guest-utils \
                        git sqlite3 curl avahi-daemon >/dev/null
python3 -c 'import sys; assert sys.version_info >= (3, 11), sys.version' \
    || die "Raspberry Pi OS Bookworm or newer is required (Python 3.11+, found $(python3 --version))."

say 2/6 "Python environment ($VENV)"
[ -d "$VENV" ] || python3 -m venv "$VENV"
# 32-bit Raspberry Pi OS: PyPI lacks some ready-made packages; piwheels.org (the
# Raspberry Pi project's mirror) has them. Ask dpkg, not uname: a 32-bit system
# on a Pi 4/5 runs a 64-bit kernel and uname reports aarch64.
PIP_EXTRA=()
if [ "$(dpkg --print-architecture)" = "armhf" ]; then
    PIP_EXTRA=(--extra-index-url https://www.piwheels.org/simple)
    echo "    32-bit ARM: also using prebuilt packages from piwheels.org"
fi
echo "    Installing Python packages — takes a few minutes..."
"$VENV/bin/pip" install --upgrade pip --quiet ${PIP_EXTRA[@]+"${PIP_EXTRA[@]}"}
# RPi.GPIO and rpi-lgpio install into the same folder; the old one must go first.
"$VENV/bin/pip" uninstall -y -q RPi.GPIO >/dev/null 2>&1 || true
# PYPI=1: if lgpio is compiled, use the C code bundled with it (else it needs a
# system library that only Raspberry Pi OS's own repository has).
PYPI=1 "$VENV/bin/pip" install -r "$SERVER_DIR/requirements.txt" --quiet ${PIP_EXTRA[@]+"${PIP_EXTRA[@]}"}

say 3/6 "Configuration and data"
# Board set up with the old installer: stop it and bring its data along.
if [ -f "$OLD_UNIT" ]; then
    OLD_DIR="$(sed -n 's/^WorkingDirectory=//p' "$OLD_UNIT" | head -1)"
    systemctl disable --now pisonet 2>/dev/null || true
    if [ -n "$OLD_DIR" ] && [ -d "$OLD_DIR" ] && [ "$(readlink -f "$OLD_DIR")" != "$SERVER_DIR" ]; then
        echo "Found an older installation in $OLD_DIR"
        if [ -f "$OLD_DIR/pisonet.db" ] && [ ! -f "$SERVER_DIR/pisonet.db" ]; then
            # .backup also picks up changes still in the -wal file
            sqlite3 "$OLD_DIR/pisonet.db" ".backup '$SERVER_DIR/pisonet.db.new'"
            mv "$SERVER_DIR/pisonet.db.new" "$SERVER_DIR/pisonet.db"
            echo "    copied pisonet.db"
        fi
        for item in .env data backups dashboard/static/wallpapers; do
            if [ -e "$OLD_DIR/$item" ] && [ ! -e "$SERVER_DIR/$item" ]; then
                cp -a "$OLD_DIR/$item" "$SERVER_DIR/$item"
                echo "    copied $item"
            fi
        done
        chown -R root:root "$SERVER_DIR"
        echo "    The old folder was left as it is."
    fi
    # Its 3 AM cron job backed up the old folder; the server now makes its own backups.
    OLD_USER="$(sed -n 's/^User=//p' "$OLD_UNIT" | head -1)"
    if [ -n "$OLD_USER" ] && crontab -u "$OLD_USER" -l 2>/dev/null | grep -q '/deploy/backup\.sh'; then
        { crontab -u "$OLD_USER" -l | grep -v '/deploy/backup\.sh' || true; } | crontab -u "$OLD_USER" -
        echo "    removed the old backup cron job"
    fi
    rm -f "$OLD_UNIT"
    echo "Removed the old 'pisonet' service."
fi
if [ -f "$SERVER_DIR/.env" ]; then
    echo "Existing .env kept."
else
    cp "$SERVER_DIR/.env.example" "$SERVER_DIR/.env"
    echo "Created .env from .env.example — SECRET_KEY and LICENSE_HMAC_SECRET are"
    echo "generated automatically on first start."
fi
chmod 600 "$SERVER_DIR/.env"

# GPIO 0-8 are pulled HIGH while the Pi boots, which would power the coin acceptor
# before the server can count coins. Have the firmware hold the relay pin LOW.
RELAY_PIN="$(sed -n 's/^RELAY_PIN=\([0-9]*\).*/\1/p' "$SERVER_DIR/.env" | tail -1)"
for cfg in /boot/firmware/config.txt /boot/config.txt; do
    [ -f "$cfg" ] || continue
    sed -i '/^# Pisonex: coin relay off/,+2d' "$cfg"      # re-run: replace our own lines
    [ -z "$(tail -c1 "$cfg")" ] || echo >> "$cfg"          # file without a final newline
    printf '# Pisonex: coin relay off until the server starts\n[all]\ngpio=%s=op,dl\n' "${RELAY_PIN:-6}" >> "$cfg"
    break
done

say 4/6 "Service ($UNIT_DST)"
cp "$SERVER_DIR/deploy/pisonex.service" "$UNIT_DST"
# Only used by customer SD images (deploy/make-release.sh switches it on).
install -m 755 "$SERVER_DIR/deploy/grow-rootfs.sh" /usr/local/sbin/pisonex-grow-rootfs
cp "$SERVER_DIR/deploy/pisonex-grow-rootfs.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null
systemctl restart "$SERVICE"

say 5/6 "Network name (pisonex.local)"
# PC clients default to http://pisonex.local — make this board answer to it.
# Raspberry Pi Imager's cloud-init setup would otherwise put its own name back.
if [ -d /etc/cloud/cloud.cfg.d ]; then
    printf 'preserve_hostname: true\nmanage_etc_hosts: false\n' > /etc/cloud/cloud.cfg.d/99-pisonex.cfg
fi
hostnamectl set-hostname pisonex
if grep -q '^127\.0\.1\.1' /etc/hosts; then
    sed -i 's/^127\.0\.1\.1.*/127.0.1.1\tpisonex/' /etc/hosts
else
    printf '127.0.1.1\tpisonex\n' >> /etc/hosts
fi
# Restart (not just enable): avahi reads the host name only at start-up, so an
# already-running daemon would keep announcing the old name (raspberrypi.local).
systemctl enable avahi-daemon >/dev/null 2>&1
systemctl restart avahi-daemon

say 6/6 "Checking the server"
for _ in $(seq 1 30); do
    if curl -fsS -m 2 http://127.0.0.1/health >/dev/null 2>&1; then break; fi
    sleep 2
done
if curl -fsS -m 2 http://127.0.0.1/health; then
    echo
else
    journalctl -u "$SERVICE" -n 40 --no-pager
    die "The server did not answer on port 80 — see the log above."
fi

IP="$(hostname -I | awk '{print $1}')"
cat <<EOF

============================================================
  Pisonex is running  (version $(cat "$INSTALL_ROOT/VERSION" 2>/dev/null || echo "?"))

  Dashboard:  http://$IP/dashboard
              http://pisonex.local/dashboard
  Login:      admin / admin123   -> change it under Account

  Logs:       journalctl -u $SERVICE -f
  Restart:    sudo systemctl restart $SERVICE
  Update:     cd $INSTALL_ROOT && sudo git pull && sudo bash $SERVER_DIR/deploy/install.sh
============================================================
EOF
