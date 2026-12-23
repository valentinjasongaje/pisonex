# Raspberry Pi server — setup

The Raspberry Pi server (`server/`) has the same features and version as the Orange Pi
one. Only the GPIO library, the pin numbers and the installer differ.

## What you need

- Raspberry Pi 3B, 3B+, 4 or 5, MicroSD card (8 GB or larger), Ethernet to the router
- **Raspberry Pi OS Lite, 64-bit** — Trixie (current) or Bookworm. 32-bit also installs.
- Coin acceptor and relay wired as below (details: [wiring.md](wiring.md))

| Signal | GPIO (BCM) | Physical pin |
|---|---|---|
| Coin signal (through a 1 kΩ + 2 kΩ divider: 5 V → 3.3 V, or an optocoupler board) | 4 | 7 |
| Relay IN (HIGH = acceptor powered) | 6 | 31 |
| Ground, shared with the 12 V adapter's minus | GND | 9 |

Pins can be changed live in **Settings → Coin Slot Hardware** (GPIO 0–27). If you change
the relay pin, re-run the installer once so the boot setting below follows it.

## Install

```bash
sudo apt-get update && sudo apt-get install -y git
sudo git clone https://github.com/valentinjasongaje/pisonex.git /opt/pisonex
sudo bash /opt/pisonex/server/deploy/install.sh
```

The installer sets up `/opt/pisonex/venv`, `.env`, the `pisonex` service and the network
name `pisonex.local`, then checks that the server answers. Dashboard:
`http://pisonex.local/dashboard` (`admin` / `admin123` — change it under Account).

It also adds `gpio=6=op,dl` to `/boot/firmware/config.txt`. The Pi pulls GPIO 0–8 HIGH
while it boots, which would power the acceptor before the server can count coins.

**Update:** `cd /opt/pisonex && sudo git pull && sudo bash server/deploy/install.sh`

**Coming from the old installer** (`pisonet` service, any folder): run the same three
commands. The database, `.env`, license and backups are copied over, the old service and
its cron job are removed, and the old folder is left untouched.

## GPIO library

`requirements.txt` installs **`rpi-lgpio`**, which provides the same `RPi.GPIO` module
but also works on the Pi 5. Never install the original `RPi.GPIO` next to it — they use
the same folder. Do not set `LG_WD` for the service: it changes the process's working
directory and the server would no longer find `.env` and `pisonet.db`.

## Check on the real board

These need the hardware, so the automated tests cannot cover them:

1. `journalctl -u pisonex | grep CoinSlot` → "relay pin BCM 6 ready", "coin pin BCM 4 ready"
2. Relay stays **off** during boot and until a PC presses Insert Coin
3. ₱1, ₱5 and ₱10 are counted correctly. If not: stop the service and run
   `sudo /opt/pisonex/venv/bin/python /opt/pisonex/server/test_coin_signal.py`, then try
   the other Signal Edge in Settings
4. Done / 30 s without a coin turns the relay off
5. Overview → Server Health shows CPU, RAM and temperature
6. Settings → Network shows the right IP; Restart Service and Reboot work

## Customer SD image

Same steps as the Orange Pi ([../deploy/RELEASE.md](../deploy/RELEASE.md)):
`make-release.sh` recognises the board by itself, and the image is shrunk with

```bash
python tools/release.py image card.img --board rpi   # -> pisonex-rpi-v<version>.img.gz
```

Prepare it on 64-bit Raspberry Pi OS Lite; one image then boots on a Pi 3, 4 and 5.
