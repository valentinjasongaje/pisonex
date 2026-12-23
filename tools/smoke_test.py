"""
End-to-end smoke test for the Pisonex server variants.

Copies each server variant into a throwaway temp folder (fresh .env, fresh
SQLite DB, random free port), boots it with uvicorn, and drives the same HTTP
calls the VB.NET client and the dashboard make. Nothing in the source tree is
written to, and outbound traffic to pisonex.com is blocked via a dead proxy so
a test run never sends telemetry or license calls.

Checks:
  * /health responds and reports the version in pisonex/VERSION
  * every heartbeat field the client deserialises (parsed straight out of
    client/PisoNetClient/Services/ApiService.vb) is present in the response
  * PC register -> heartbeat -> dashboard add-time -> unlock -> lock
  * every dashboard page renders (no 5xx, no traceback)
  * Pi variants: rate profiles, coin-block schedules, live-stream toggle, and a
    simulated coin acceptor (fake GPIO): relay on -> pulses -> time credited
  * metrics / screenshot upload, request-coins returns a clean 4xx/503
  * membership: admin creates member -> client login -> forced
    change-password -> heartbeat shows member -> logout

Usage:
    python tools/smoke_test.py                    # all variants
    python tools/smoke_test.py server-windows     # just one
    python tools/smoke_test.py --keep             # keep temp dirs for debugging
    python tools/smoke_test.py --upgrade-from HEAD   # migrate a DB made by the last commit

Exit code is non-zero if any check fails.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent          # pisonex/
VARIANTS = ["server", "server-orangepi", "server-windows"]
CLIENT_DTO = ROOT / "client" / "PisoNetClient" / "Services" / "ApiService.vb"

ADMIN_PASSWORD = "smoke-test-admin-pw"
DEFAULT_PASSWORD = "admin123"          # what a fresh install starts with

# Dashboard pages that should render for a logged-in admin. A 404 means the
# variant doesn't have that page (e.g. /schedule is Orange Pi only) and is
# reported as "skipped", anything 5xx is a failure.
DASHBOARD_PAGES = [
    "", "/pcs", "/monitor", "/rates", "/reports", "/transactions", "/logs",
    "/settings", "/staff", "/membership", "/license", "/account", "/wallpaper",
    "/schedule", "/docs/api", "/docs/wiring", "/partials/pc-grid",
    "/partials/rates-table", "/monitor/status", "/monitor/metrics/1",
    "/api/hardware/coin-slot", "/api/wallpaper/list", "/api/schedule/status",
    "/reports/export.csv", "/shifts", "/expenses", "/expenses/export.csv",
    "/update", "/api/update/status",
]

_IGNORE = shutil.ignore_patterns(
    "venv", ".venv", "build", "dist", "__pycache__", "*.db", "*.db-shm",
    "*.db-wal", "*.db-journal", ".env", "*.log", "data", "wallpapers",
)


# ── helpers ───────────────────────────────────────────────────────────────────

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _expected_version() -> str | None:
    vf = ROOT / "VERSION"
    return vf.read_text(encoding="utf-8").strip() if vf.exists() else None


def _client_heartbeat_fields() -> list[str]:
    """Property names of the client's HeartbeatResponse DTO."""
    text = CLIENT_DTO.read_text(encoding="utf-8")
    m = re.search(r"Public Class HeartbeatResponse(.*?)End Class", text, re.S)
    if not m:
        return []
    return re.findall(r"Public Property (\w+)", m.group(1))


class Results:
    def __init__(self, variant: str):
        self.variant = variant
        self.passed = 0
        self.failed: list[str] = []
        self.skipped: list[str] = []

    def check(self, ok: bool, label: str, detail: str = ""):
        if ok:
            self.passed += 1
            print(f"    ok    {label}")
        else:
            self.failed.append(f"{label}: {detail}" if detail else label)
            print(f"    FAIL  {label}  {detail}")

    def skip(self, label: str):
        self.skipped.append(label)
        print(f"    skip  {label}")


# ── server lifecycle ──────────────────────────────────────────────────────────

def _prepare(source: Path, workdir: Path, port: int, absolute_db: bool = False):
    """Copy a variant (and the shared server-core it runs on) with a fresh test .env."""
    shutil.copytree(source, workdir, ignore=_IGNORE)
    core = source.parent / "server-core"          # absent in versions before 1.1.0
    if core.is_dir() and not (workdir.parent / "server-core").exists():
        shutil.copytree(core, workdir.parent / "server-core", ignore=_IGNORE)
    (workdir / "dashboard" / "static" / "wallpapers").mkdir(parents=True, exist_ok=True)
    # The Windows installer writes an absolute path, the boards use a relative one.
    db_file = (workdir / "pisonet.db").as_posix() if absolute_db else "./pisonet.db"
    (workdir / ".env").write_text(
        f"DATABASE_URL=sqlite:///{db_file}\n"
        f"SERVER_PORT={port}\n"
        "SERVER_HOST=127.0.0.1\n"
        f"ADMIN_PASSWORD={ADMIN_PASSWORD}\n"
        "BRANCH_NAME=Smoke Test\n"
        "BACKUP_DIR=./backups\n",      # never touch the real %ProgramData% backups
        encoding="utf-8",
    )


def _launch(workdir: Path, port: int, extra_env: dict | None = None) -> subprocess.Popen:
    env = dict(os.environ)
    env.update(extra_env or {})
    # Black-hole every outbound HTTP(S) call (pisonex.com license/telemetry).
    env.update({
        "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost", "PYTHONIOENCODING": "utf-8",
    })
    log = open(workdir / "smoke-server.log", "a", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=workdir, env=env, stdout=log, stderr=subprocess.STDOUT,
    )


def _stop(proc: subprocess.Popen):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _export_ref(ref: str, variant: str, dest: Path) -> Path:
    """Extract `variant` as it was at git `ref` into dest; returns its folder."""
    dest.mkdir(parents=True, exist_ok=True)
    has_core = subprocess.run(["git", "cat-file", "-e", f"{ref}:server-core"], cwd=ROOT,
                              capture_output=True).returncode == 0
    folders = [variant, "server-core"] if has_core else [variant]
    archive = subprocess.run(["git", "archive", ref, *folders], cwd=ROOT,
                             capture_output=True, check=True).stdout
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
        tf.extractall(dest, filter="data")
    return dest / variant


def _seed_old_database(ref: str, variant: str, scratch: Path, r: Results) -> Path | None:
    """Boot the code from `ref`, put some real data in its DB, return the DB path."""
    old_src = _export_ref(ref, variant, scratch / "old-src")
    old_dir = scratch / "old" / "run"      # own parent: it brings its own server-core
    port = _free_port()
    _prepare(old_src, old_dir, port)
    proc = _launch(old_dir, port)
    base = f"http://127.0.0.1:{port}"
    try:
        if not _wait_healthy(base, proc):
            r.check(False, f"old version ({ref}) starts", (old_dir / "smoke-server.log").read_text()[-2000:])
            return None
        api = httpx.Client(base_url=base, timeout=15)
        dash = httpx.Client(base_url=base, timeout=15)
        api.post("/api/pc/register", params={"pc_number": 1, "mac_address": "AA:BB:CC:DD:EE:01"})
        api.post("/api/pc/register", params={"pc_number": 2, "mac_address": "AA:BB:CC:DD:EE:02"})
        dash.post("/dashboard/login", data={"username": "admin", "password": ADMIN_PASSWORD})
        dash.post("/dashboard/api/pc/add-time", json={"pc_number": 2, "minutes": 30})
        dash.post("/dashboard/api/pc/add-time-pesos", json={"pc_number": 2, "pesos": 5})
        dash.post("/dashboard/api/staff/create",
                  json={"username": "olddefault", "password": DEFAULT_PASSWORD, "role": "cashier"})
        r.check(True, f"old version ({ref}) created a database with data")
    finally:
        _stop(proc)
    return old_dir / "pisonet.db"


def _wait_healthy(base: str, proc: subprocess.Popen, timeout: float = 45) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            if httpx.get(f"{base}/health", timeout=2).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    return False


# ── the checks ────────────────────────────────────────────────────────────────

def _run_checks(base: str, r: Results):
    pc = 1
    api = httpx.Client(base_url=base, timeout=15)
    dash = httpx.Client(base_url=base, timeout=15)

    # Health + version
    health = api.get("/health").json()
    want = _expected_version()
    r.check(health.get("status") == "ok", "GET /health")
    if want:
        r.check(health.get("version") == want, "health version matches VERSION",
                f"server={health.get('version')} VERSION={want}")

    # Register + heartbeat contract
    resp = api.post("/api/pc/register", params={"pc_number": pc, "mac_address": "AA:BB:CC:DD:EE:01"})
    r.check(resp.status_code == 200, "POST /api/pc/register", resp.text[:200])

    hb = api.post(f"/api/pc/heartbeat/{pc}")
    r.check(hb.status_code == 200, "POST /api/pc/heartbeat", hb.text[:200])

    # Same machine renumbered in the client setup (PC 5 -> PC 6, same MAC):
    # used to crash registration with a UNIQUE(mac_address) error (500), so the
    # client showed "can't connect" forever.
    mac = {"mac_address": "3C:9C:0F:1E:AC:4E"}
    first = api.post("/api/pc/register", params={"pc_number": 5, **mac})
    again = api.post("/api/pc/register", params={"pc_number": 6, **mac})
    hb6 = api.post("/api/pc/heartbeat/6")
    r.check(first.status_code == 200 and again.status_code == 200 and hb6.status_code == 200,
            "machine renumbered (same MAC, new PC number) registers and heartbeats",
            f"register5={first.status_code} register6={again.status_code} heartbeat6={hb6.status_code}")

    hbj = hb.json() if hb.status_code == 200 else {}
    missing = [f for f in _client_heartbeat_fields() if f not in hbj]
    r.check(not missing, "heartbeat has every field the client reads",
            f"missing: {', '.join(missing)}")
    r.check(hbj.get("is_locked") is True, "fresh PC is locked")

    # Dashboard login
    login = dash.post("/dashboard/login", data={"username": "admin", "password": ADMIN_PASSWORD},
                      follow_redirects=False)
    r.check(login.status_code == 302 and "pisonet_session" in dash.cookies,
            "dashboard login", f"HTTP {login.status_code}")

    # Every dashboard page
    for page in DASHBOARD_PAGES:
        resp = dash.get(f"/dashboard{page}", follow_redirects=False)
        label = f"GET /dashboard{page or '/'}"
        if resp.status_code == 404:
            r.skip(f"{label} (not in this variant)")
            continue
        bad = resp.status_code >= 500 or "Traceback" in resp.text
        r.check(not bad and resp.status_code < 400, label, f"HTTP {resp.status_code}")

    # Add time from the dashboard -> client unlocks
    resp = dash.post("/dashboard/api/pc/add-time", json={"pc_number": pc, "minutes": 5})
    r.check(resp.status_code == 200, "dashboard add-time", resp.text[:200])
    hbj = api.post(f"/api/pc/heartbeat/{pc}").json()
    r.check(hbj.get("is_locked") is False and hbj.get("remaining_seconds", 0) > 250,
            "heartbeat unlocks after add-time", str({k: hbj.get(k) for k in ("is_locked", "remaining_seconds")}))

    # Remote command round-trip
    resp = dash.post(f"/dashboard/api/pc/{pc}/message", json={"text": "hello"})
    r.check(resp.status_code == 200, "dashboard send message", resp.text[:200])
    if resp.status_code == 200:
        hbj = api.post(f"/api/pc/heartbeat/{pc}").json()
        r.check(hbj.get("admin_message") == "hello", "admin message delivered once via heartbeat")

    # Metrics / screenshot upload
    resp = api.post(f"/api/pc/{pc}/metrics", json={"cpu_percent": 12.5})
    r.check(resp.status_code == 200, "POST metrics", resp.text[:200])
    resp = api.post(f"/api/pc/{pc}/screenshot", content=b"\xff\xd8\xff\xe0fakejpeg")
    r.check(resp.status_code == 200, "POST screenshot", resp.text[:200])

    # Admin-only REST endpoints must reject anonymous LAN callers (free-time exploit)
    for method, path, body in (("post", "/api/session/add-time", {"pc_number": pc, "minutes": 60}),
                               ("post", f"/api/session/{pc}/end", None),
                               ("post", f"/api/pc/{pc}/lock", None),
                               ("get", "/api/pc/status", None)):
        resp = getattr(api, method)(path, **({"json": body} if body else {}))
        r.check(resp.status_code == 401, f"{method.upper()} {path} requires admin auth",
                f"HTTP {resp.status_code}")
    tok = api.post("/api/auth/token", data={"username": "admin", "password": ADMIN_PASSWORD})
    r.check(tok.status_code == 200, "POST /api/auth/token", tok.text[:200])
    if tok.status_code == 200:
        hdr = {"Authorization": f"Bearer {tok.json()['access_token']}"}
        resp = api.get("/api/pc/status", headers=hdr)
        r.check(resp.status_code == 200, "GET /api/pc/status with admin token", resp.text[:200])

    # Coins without hardware must fail cleanly, never 500
    resp = api.post(f"/api/pc/{pc}/request-coins")
    r.check(resp.status_code < 500 or resp.status_code == 503,
            "request-coins fails cleanly without hardware", f"HTTP {resp.status_code}")

    # Lock
    resp = dash.post(f"/dashboard/api/pc/{pc}/lock")
    r.check(resp.status_code == 200, "dashboard lock", resp.text[:200])
    hbj = api.post(f"/api/pc/heartbeat/{pc}").json()
    r.check(hbj.get("is_locked") is True, "heartbeat locked after lock")

    # (PC is locked → Idle tile.) Overview tiles are admin-facing: no customer wording like "Ask cashier for time"
    resp = dash.post("/dashboard/api/settings/traditional-mode", json={"enabled": True})
    if resp.status_code != 404:
        grid = dash.get("/dashboard/partials/pc-grid").text
        r.check("Idle" in grid and "Ask cashier" not in grid,
                "overview tile (traditional mode) shows Idle without customer wording")
        dash.post("/dashboard/api/settings/traditional-mode", json={"enabled": False})

    _wake_checks(dash, pc, r)
    _membership_checks(api, dash, pc, r)
    _backup_checks(api, dash, r)


# Variants that run on a board with a coin slot. They must have the same features.
PI_VARIANTS = ("server", "server-orangepi")


def _pi_feature_checks(dash: httpx.Client, r: Results):
    """Features the board servers share (and the Raspberry Pi one used to lack)."""
    # Rate profiles: a PC on its own profile gets that profile's rate.
    resp = dash.post("/dashboard/rates/profiles", data={"name": "Smoke VIP", "color": "#ff0000"})
    r.check(resp.status_code == 200, "create rate profile", resp.text[:200])
    r.check("Smoke VIP" in dash.get("/dashboard/rates").text, "rates page lists the profile")

    # Coin-block schedule: create, listed, delete.
    resp = dash.post("/dashboard/api/schedule/coin-blocks",
                     json={"label": "Smoke night", "start_time": "22:00", "end_time": "06:00"})
    r.check(resp.status_code == 200, "create coin-block schedule", resp.text[:200])
    r.check("Smoke night" in dash.get("/dashboard/schedule").text, "schedule page lists it")
    resp = dash.post("/dashboard/api/schedule/announcements",
                     json={"label": "Smoke closing", "fire_time": "21:45", "message": "Closing soon"})
    r.check(resp.status_code == 200, "create scheduled announcement", resp.text[:200])

    for on in (False, True):
        resp = dash.post("/dashboard/api/settings/ffmpeg-streaming", json={"enabled": on})
        r.check(resp.status_code == 200, f"live-stream setting -> {on}", resp.text[:200])
    for path in ("/api/system/health", "/api/network/config"):
        resp = dash.get(f"/dashboard{path}")
        if resp.status_code == 503 and "psutil not installed" in resp.text:
            r.skip(f"GET /dashboard{path} (psutil is not installed on this PC)")
            continue
        r.check(resp.status_code == 200, f"GET /dashboard{path}", f"HTTP {resp.status_code} {resp.text[:120]}")


def _windows_feature_checks(dash: httpx.Client, r: Results):
    """What the Windows server lacked before 1.1.0."""
    resp = dash.post("/dashboard/api/schedule/announcements",
                     json={"label": "Smoke closing", "fire_time": "21:45", "message": "Closing soon"})
    r.check(resp.status_code == 200, "create scheduled announcement", resp.text[:200])
    page = dash.get("/dashboard/schedule").text
    r.check("Smoke closing" in page and "Coin Block Schedules</h2>" not in page,
            "schedule page: announcements, no coin slot section")
    resp = dash.get("/dashboard/api/system/health")
    if resp.status_code == 503 and "psutil not installed" in resp.text:
        r.skip("server health (psutil is not installed on this PC)")
    else:
        r.check(resp.status_code == 200 and "disk_percent" in resp.json(), "server health", resp.text[:200])
    page = dash.get("/dashboard/settings").text
    r.check("Traditional Café Mode" in page and "Restart Service" in page and "GPIO" not in page,
            "settings show what applies to a Windows server")

    # Traditional mode: minutes sold by the cashier are a sale at the PC's rate
    dash.post("/dashboard/api/settings/traditional-mode", json={"enabled": True})
    sold = dash.post("/dashboard/api/pc/add-time", json={"pc_number": 13, "minutes": 60}).json()["transaction_id"]
    r.check("₱10.00" in dash.get(f"/dashboard/receipt/{sold}").text, "traditional mode: 60 minutes = a 10 peso sale")
    dash.post("/dashboard/api/settings/traditional-mode", json={"enabled": False})


# Stands in for RPi.GPIO / OPi.GPIO: when the relay switches the acceptor on, a
# customer "inserts" a coin (FAKE_PULSES falling edges) on the coin pin. Strict
# about pins like the real libraries, and logs every relay change to a file.
_FAKE_GPIO = """
import os, threading, time
BCM, BOARD, SUNXI = "BCM", "BOARD", "SUNXI"
IN, OUT, LOW, HIGH, PUD_UP, PUD_DOWN = 1, 0, 0, 1, 22, 21
_mode, _pins, _level = None, {}, {}
def _log(text):
    with open(os.environ["FAKE_GPIO_LOG"], "a") as f: f.write(text + "\\n")
def setmode(m):
    global _mode
    _mode = m
def setwarnings(_): pass
def _check(ch):
    assert _mode, "setmode first"
    if _mode == BCM and not (isinstance(ch, int) and 0 <= ch <= 27): raise ValueError(f"bad BCM pin {ch}")
    if _mode == SUNXI and not (isinstance(ch, str) and ch.startswith("P")): raise ValueError(f"bad SUNXI pin {ch}")
def setup(ch, direction, pull_up_down=None, initial=None):
    _check(ch); _pins[ch] = direction
    _level[ch] = initial if direction == OUT else (HIGH if pull_up_down == PUD_UP else LOW)
    _log(f"setup {ch} {'OUT' if direction == OUT else 'IN'} {_level[ch]}")
def input(ch):
    if ch not in _pins: raise RuntimeError(f"pin {ch} not set up")
    return _level[ch]
def output(ch, value):
    if _pins.get(ch) != OUT: raise RuntimeError(f"pin {ch} is not an output")
    if value != _level[ch]:
        _log(f"relay {ch} {value}")
        if value == HIGH: threading.Thread(target=_coin, daemon=True).start()
    _level[ch] = value
def _coin():
    time.sleep(0.4)
    for _ in range(int(os.environ.get("FAKE_PULSES", "5"))):
        for coin in [c for c, d in _pins.items() if d == IN]:
            _level[coin] = LOW
        time.sleep(0.05)
        for coin in [c for c, d in _pins.items() if d == IN]:
            _level[coin] = HIGH
        time.sleep(0.06)
def cleanup(*_):
    _pins.clear(); _level.clear(); _log("cleanup")
"""


def _coin_hardware_checks(variant: str, scratch: Path, r: Results):
    """Boot the variant with the fake GPIO library and pay for time with a coin."""
    workdir, port = scratch / "coin-run", _free_port()
    _prepare(ROOT / variant, workdir, port)
    with open(workdir / ".env", "a", encoding="utf-8") as f:
        f.write("COIN_PULSE_TIMEOUT=0.6\nPC_IDLE_TIMEOUT=4\n")
    package = "RPi" if variant == "server" else "OPi"
    coin, relay = (4, 6) if variant == "server" else ("PA12", "PA11")
    fake = scratch / "fake-gpio" / package / "GPIO"
    fake.mkdir(parents=True)
    (fake.parent / "__init__.py").write_text("")
    (fake / "__init__.py").write_text(_FAKE_GPIO, encoding="utf-8")
    log = scratch / "gpio.log"
    proc = _launch(workdir, port, {"PYTHONPATH": str(scratch / "fake-gpio"), "FAKE_GPIO_LOG": str(log)})
    base = f"http://127.0.0.1:{port}"

    def events() -> list[str]:
        return log.read_text().splitlines() if log.exists() else []

    def wait_for(cond, seconds: float = 8):
        end = time.time() + seconds
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.2)
        return False

    try:
        if not _wait_healthy(base, proc):
            r.check(False, "coin: server starts with GPIO", (workdir / "smoke-server.log").read_text(errors="replace")[-2000:])
            return
        api = httpx.Client(base_url=base, timeout=15)
        dash = httpx.Client(base_url=base, timeout=15)
        dash.post("/dashboard/login", data={"username": "admin", "password": ADMIN_PASSWORD})
        for n in (1, 2):
            api.post("/api/pc/register", params={"pc_number": n, "mac_address": f"AA:BB:CC:DD:EE:0{n}"})
        r.check(f"setup {relay} OUT 0" in events() and f"setup {coin} IN 1" in events(),
                "coin: relay starts off, coin pin ready", str(events()))

        def heartbeat(n):
            return api.post(f"/api/pc/heartbeat/{n}").json()

        resp = api.post("/api/pc/1/request-coins")
        r.check(resp.status_code == 200 and f"relay {relay} 1" in events(),
                "coin: Insert Coin powers the acceptor", f"HTTP {resp.status_code} {resp.text[:120]} {events()}")
        busy = api.post("/api/pc/2/request-coins")
        r.check(busy.status_code in (409, 423, 503) or busy.json().get("status") not in ("ok", "accepting"),
                "coin: a second PC cannot grab the slot", f"HTTP {busy.status_code} {busy.text[:120]}")
        r.check(heartbeat(1).get("receiving_coins") is True, "coin: heartbeat shows receiving coins")

        # 5 pulses = PHP 5 = 30 minutes at the default rate
        got = wait_for(lambda: heartbeat(1).get("remaining_seconds", 0) > 0)
        hb = heartbeat(1)
        r.check(got and hb["is_locked"] is False and 1780 <= hb["remaining_seconds"] <= 1800,
                "coin: 5 pulses credit PHP 5 = 30 min and unlock", str({k: hb.get(k) for k in ("is_locked", "remaining_seconds")}))
        r.check(heartbeat(2).get("is_locked") is True, "coin: the other PC got nothing")
        r.check(wait_for(lambda: events()[-1] == f"relay {relay} 0"),
                "coin: slot closes by itself when idle", str(events()[-3:]))

        # PC 2 gets its own rate profile: PHP 5 = 60 minutes instead of 30.
        dash.post("/dashboard/rates/profiles", data={"name": "VIP", "color": "#ff0000"})
        dash.post("/dashboard/rates", data={"pesos": 5, "minutes": 60, "profile_id": 2})
        resp = dash.post("/dashboard/pcs/2/profile", data={"profile_id": 2})
        r.check(resp.status_code == 200, "coin: PC 2 put on its own rate profile", f"HTTP {resp.status_code} {resp.text[:120]}")

        # New pins from the dashboard apply live, and the slot still works after it.
        new = {"coin_pin": 17, "relay_pin": 27, "coin_edge": "FALLING", "coin_debounce_ms": 30, "coin_pulse_timeout": 0.6}
        resp = dash.post("/dashboard/api/settings/coin-config", json=new)
        r.check(resp.status_code == 200 and resp.json().get("hardware_active") is True,
                "coin: changing pins reloads the hardware", resp.text[:200])
        api.post("/api/pc/2/request-coins")
        got = wait_for(lambda: heartbeat(2).get("remaining_seconds", 0) > 0)
        left = heartbeat(2).get("remaining_seconds", 0)
        r.check(got and 3580 <= left <= 3600, "coin: new pins credit coins, at the PC's own profile rate", f"{left}s")
        api.post("/api/pc/2/done-coins")
        r.check(wait_for(lambda: events()[-1].endswith(" 0"), 3), "coin: Done closes the slot", str(events()[-2:]))
        if variant == "server":
            resp = dash.post("/dashboard/api/settings/coin-config", json={**new, "coin_pin": 28})
            r.check(resp.status_code == 400, "coin: pin 28 rejected (Raspberry Pi has GPIO 0-27)", f"HTTP {resp.status_code}")
        text = (workdir / "smoke-server.log").read_text(encoding="utf-8", errors="replace")
        r.check("Traceback" not in text, "coin: no tracebacks", text[text.find("Traceback"):][:1500] if "Traceback" in text else "")
    except Exception as e:
        r.check(False, "coin: checks ran to completion", repr(e))
    finally:
        _stop(proc)


def _wake_checks(dash: httpx.Client, pc: int, r: Results):
    # Wake-on-LAN. PC 1's MAC (AA:BB:CC:DD:EE:01) is made up, so the broadcast
    # this sends can't switch on a real machine. PC 5 lost its MAC to PC 6 in
    # the renumber check above, so it has nothing to wake.
    resp = dash.post(f"/dashboard/api/pc/{pc}/wake")
    if resp.status_code == 404 and "not found" not in resp.text:
        r.skip("Wake-on-LAN (not in this variant)")
        return
    r.check(resp.status_code == 200 and resp.json().get("status") == "sent",
            "wake sends the magic packet", resp.text[:200])
    resp = dash.post("/dashboard/api/pc/99/wake")
    r.check(resp.status_code == 404, "wake unknown PC -> 404", f"HTTP {resp.status_code}")
    resp = dash.post("/dashboard/api/pc/5/wake")
    r.check(resp.status_code == 422, "wake PC without a MAC -> clear 422", f"HTTP {resp.status_code} {resp.text[:120]}")
    resp = dash.post("/dashboard/api/pcs/wake-all")
    data = resp.json() if resp.status_code == 200 else {}
    r.check(isinstance(data.get("sent_count"), int) and isinstance(data.get("no_mac_count"), int),
            "wake-all reports counts", resp.text[:200])
    r.check("wakeAllPcs(" in dash.get("/dashboard/pcs").text, "PC Management has Wake All")


def _backup_checks(api: httpx.Client, dash: httpx.Client, r: Results):
    import io
    import zipfile

    page = dash.get("/dashboard/backup")
    if page.status_code == 404:
        r.skip("backup page (not in this variant)")
        return
    r.check(page.status_code == 200, "GET /dashboard/backup", f"HTTP {page.status_code}")

    # Snapshot: the member created by the membership checks exists, then back up.
    resp = dash.post("/dashboard/api/backup/create")
    r.check(resp.status_code == 200, "create backup", resp.text[:200])
    name = resp.json().get("name", "") if resp.status_code == 200 else ""

    dl = dash.get(f"/dashboard/api/backup/download/{name}")
    files = []
    if dl.status_code == 200:
        with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
            files = zf.namelist()
            members_csv = zf.read("members.csv").decode("utf-8") if "members.csv" in files else ""
    r.check({"pisonet.db", "members.csv", "active_sessions.csv", "backup.json"} <= set(files),
            "backup zip has the database + readable CSVs", str(files))
    r.check(".env" not in files, "backup zip excludes .env secrets")
    r.check("smokeuser" in (members_csv if files else ""), "members.csv lists the member")

    # Change data after the backup, then restore — the change must disappear.
    dash.post("/dashboard/api/membership/create-member", json={"username": "afterbackup"})
    resp = dash.post(f"/dashboard/api/backup/{name}/restore")
    r.check(resp.status_code == 200 and bool(resp.json().get("safety_backup")),
            "restore a saved backup (safety copy taken first)", resp.text[:200])
    mpage = dash.get("/dashboard/membership").text
    r.check("smokeuser" in mpage and "afterbackup" not in mpage,
            "restore brought back the backed-up data exactly")
    hb = api.post("/api/pc/heartbeat/1")
    r.check(hb.status_code == 200, "clients keep working right after a restore", f"HTTP {hb.status_code}")

    resp = dash.post("/dashboard/api/backup/upload-restore",
                     files={"file": ("backup.zip", dl.content, "application/zip")})
    r.check(resp.status_code == 200, "restore from an uploaded file", resp.text[:200])
    resp = dash.post("/dashboard/api/backup/upload-restore",
                     files={"file": ("junk.zip", b"not a backup", "application/zip")})
    r.check(resp.status_code == 422, "junk upload rejected, data untouched", f"HTTP {resp.status_code}")

    # Security: traversal names and non-admins.
    resp = dash.get("/dashboard/api/backup/download/..%2F..%2F.env")
    r.check(resp.status_code in (404, 422), "download can't escape the backup folder", f"HTTP {resp.status_code}")
    dash.post("/dashboard/api/staff/create",
              json={"username": "smokecashier", "password": "cashierpw1", "role": "cashier"})
    cashier = httpx.Client(base_url=str(dash.base_url), timeout=15)
    cashier.post("/dashboard/login", data={"username": "smokecashier", "password": "cashierpw1"})
    resp = cashier.post("/dashboard/api/backup/create")
    r.check(resp.status_code == 403, "cashier cannot create/restore backups", f"HTTP {resp.status_code}")
    resp = cashier.get(f"/dashboard/api/backup/download/{name}")
    r.check(resp.status_code == 403, "cashier cannot download backups", f"HTTP {resp.status_code}")


def _membership_checks(api: httpx.Client, dash: httpx.Client, pc: int, r: Results):
    resp = dash.post("/dashboard/api/membership/config", json={"membership_enabled": True})
    r.check(resp.status_code == 200, "enable membership", resp.text[:200])

    resp = dash.post("/dashboard/api/membership/create-member",
                     json={"username": "smokeuser", "initial_minutes": 15})
    if resp.status_code == 404:
        r.check(False, "dashboard create-member exists",
                "no way to create members — client has no self-registration")
        return
    r.check(resp.status_code == 200, "dashboard create-member", resp.text[:200])
    temp_pw = resp.json().get("temp_password", "")
    r.check(bool(temp_pw), "temp password returned once")

    resp = api.post("/api/member/register",
                    json={"username": "selfreg", "password": "abc12345", "pc_number": pc})
    r.check(resp.status_code in (404, 405), "self-registration endpoint is gone",
            f"HTTP {resp.status_code}")

    login = api.post("/api/member/login",
                     json={"pc_number": pc, "username": "smokeuser", "password": temp_pw}).json()
    r.check(login.get("success") is True, "member login with temp password", str(login))
    r.check(login.get("must_change_password") is True, "login forces password change")

    resp = api.post("/api/member/change-password",
                    json={"pc_number": pc, "new_password": "newpass123"})
    r.check(resp.status_code == 200 and resp.json().get("success") is True,
            "member change-password", resp.text[:200])

    hbj = api.post(f"/api/pc/heartbeat/{pc}").json()
    r.check(hbj.get("member_username") == "smokeuser", "heartbeat shows logged-in member")

    page = dash.get("/dashboard/membership")
    r.check(page.status_code == 200 and "smokeuser" in page.text,
            "membership page lists the logged-in member", f"HTTP {page.status_code}")
    r.check(hbj.get("membership_enabled") is True, "heartbeat membership_enabled")

    out = api.post("/api/member/logout", json={"pc_number": pc}).json()
    r.check(out.get("success") is True, "member logout", str(out))

    relog = api.post("/api/member/login",
                     json={"pc_number": pc, "username": "smokeuser", "password": "newpass123"}).json()
    r.check(relog.get("success") is True and not relog.get("must_change_password"),
            "re-login with new password", str(relog))
    api.post("/api/member/logout", json={"pc_number": pc})


def _login(base: str, username: str, password: str) -> httpx.Client:
    dash = httpx.Client(base_url=base, timeout=15)
    dash.post("/dashboard/login", data={"username": username, "password": password})
    return dash


def _dashboard(base: str) -> httpx.Client:
    return _login(base, "admin", ADMIN_PASSWORD)


def _shop_checks(base: str, variant: str, r: Results):
    """1.1.0 shop control: remove/edit PC, pause, move time, void, cashier rights,
    shifts, expenses, receipts, default passwords. Uses PCs 11-13."""
    api = httpx.Client(base_url=base, timeout=15)
    dash = _dashboard(base)

    def pc_url(n, action=""):
        return f"/dashboard/api/pc/{n}" + (f"/{action}" if action else "")

    def beat(n):
        return api.post(f"/api/pc/heartbeat/{n}").json()

    def left(n):
        return beat(n).get("remaining_seconds", 0)

    def says(resp, code, label):
        r.check(resp.status_code == code, label, f"HTTP {resp.status_code} {resp.text[:160]}")

    for n in (11, 12, 13):
        api.post("/api/pc/register", params={"pc_number": n, "mac_address": f"02:00:00:00:00:{n}"})

    # Edit a PC
    resp = dash.post(pc_url(11, "edit"), json={"name": "VIP 'A' <1>", "mac_address": "02-00-00-00-00-99"})
    says(resp, 200, "edit PC name and MAC")
    r.check("VIP &#39;A&#39; &lt;1&gt;" in dash.get("/dashboard/pcs").text, "PC page shows the new name, escaped")
    says(dash.post(pc_url(11, "edit"), json={"name": "x", "mac_address": "02:00:00:00:00:12"}), 409,
         "edit PC rejects a MAC another PC has")
    says(dash.post(pc_url(11, "edit"), json={"name": "x", "mac_address": "nonsense"}), 422, "edit PC rejects a bad MAC")

    # A cashier account: sells time, but only does what the admin allows
    dash.post("/dashboard/api/staff/create", json={"username": "shopcashier", "password": "cashierpw1", "role": "cashier"})
    cash = _login(base, "shopcashier", "cashierpw1")
    for path in ("/api/membership/config", "/api/settings/ffmpeg-streaming", "/api/settings/receipt",
                 "/api/settings/cashier-permissions"):
        body = {"enabled": True, "allowed": []}
        says(cash.post(f"/dashboard{path}", json=body), 403, f"cashier cannot POST {path}")
    says(cash.delete("/dashboard/api/wallpaper"), 403, "cashier cannot change the wallpaper")
    says(cash.delete(pc_url(12)), 403, "cashier cannot remove a PC")
    tok = api.post("/api/auth/token", data={"username": "shopcashier", "password": "cashierpw1"}).json().get("access_token")
    says(api.get("/api/admin/earnings", headers={"Authorization": f"Bearer {tok}"}), 403,
         "cashier token cannot use the admin API")

    # Shift: 500 in the drawer, sells 20 + 10, voids are blocked until allowed
    says(cash.post("/dashboard/api/shift/open", json={"opening_cash": 500}), 200, "cashier starts a shift")
    says(cash.post("/dashboard/api/shift/open", json={"opening_cash": 1}), 409, "only one open shift per cashier")
    sale = cash.post("/dashboard/api/pc/add-time-pesos", json={"pc_number": 11, "pesos": 20})
    says(sale, 200, "cashier sells 20 pesos")
    wrong = cash.post("/dashboard/api/pc/add-time-pesos", json={"pc_number": 11, "pesos": 10}).json()
    tx = wrong.get("transaction_id")
    before = left(11)
    r.check(before > 0 and beat(11)["is_locked"] is False, "PC runs after the sale")

    # Pause: locked, the clock stands still, nobody can spend or take the time
    says(cash.post(pc_url(11, "pause")), 200, "pause a PC")
    hb = beat(11)
    r.check(hb["is_locked"] is True and hb["session_paused"] is True and hb["remaining_seconds"] > 0,
            "paused PC is locked and keeps its time", str(hb))
    time.sleep(2.2)
    r.check(beat(11)["remaining_seconds"] == hb["remaining_seconds"], "paused clock stands still")
    says(cash.post(pc_url(11, "pause")), 409, "pause twice -> clear 409")
    r.check(api.post("/api/pc/11/request-coins").status_code in (403, 409), "a paused PC takes no coins")
    says(cash.post(pc_url(11, "resume")), 200, "continue the PC")
    hb2 = beat(11)
    r.check(hb2["is_locked"] is False and hb["remaining_seconds"] - 1 <= hb2["remaining_seconds"] <= hb["remaining_seconds"],
            "time continues where it stopped", f"{hb['remaining_seconds']} -> {hb2['remaining_seconds']}")

    # Move the time to another PC
    says(cash.post(pc_url(11, "transfer"), json={"to_pc": 11}), 409, "cannot move time to the same PC")
    dash.post(pc_url(13, "message"), json={"text": "x"})
    dash.post("/dashboard/api/pc/add-time-pesos", json={"pc_number": 13, "pesos": 5})
    says(cash.post(pc_url(11, "transfer"), json={"to_pc": 13}), 409, "cannot move time to a PC in use")
    had = left(11)
    says(cash.post(pc_url(11, "transfer"), json={"to_pc": 12}), 200, "move time to a free PC")
    old, new = beat(11), beat(12)
    r.check(old["is_locked"] and old["remaining_seconds"] == 0 and not new["is_locked"]
            and had - 3 <= new["remaining_seconds"] <= had, "the old PC locks and the new one continues",
            f"had {had}, old {old['remaining_seconds']}, new {new['remaining_seconds']}")

    # Void: needs permission and a reason; takes the time back from where it is now
    says(cash.post(f"/dashboard/api/transactions/{tx}/void", json={"reason": "typo"}), 403, "cashier cannot void by default")
    keys = ["add_time", "lock", "pause_transfer", "expenses", "announce", "coin_slot"]
    dash.post("/dashboard/api/settings/cashier-permissions", json={"allowed": keys + ["void"]})
    says(cash.post(f"/dashboard/api/transactions/{tx}/void", json={"reason": " "}), 422, "void needs a reason")
    had = left(12)
    resp = cash.post(f"/dashboard/api/transactions/{tx}/void", json={"reason": "typed 10 by mistake"})
    says(resp, 200, "cashier voids an own entry once allowed")
    r.check(abs(had - wrong["seconds_added"] - left(12)) <= 2, "void takes the time back from the PC it moved to",
            f"had {had}, voided {wrong['seconds_added']}, left {left(12)}")
    says(cash.post(f"/dashboard/api/transactions/{tx}/void", json={"reason": "again"}), 409, "void twice -> 409")
    other = dash.post("/dashboard/api/pc/add-time-pesos", json={"pc_number": 13, "pesos": 1}).json()["transaction_id"]
    says(cash.post(f"/dashboard/api/transactions/{other}/void", json={"reason": "x"}), 403,
         "cashier cannot void someone else's entry")
    page = dash.get("/dashboard/transactions?staff=shopcashier").text
    r.check("typed 10 by mistake" in page and "₱ 20 total" in page, "transactions show the void and leave it out of the total")
    r.check("typed 10 by mistake" in dash.get("/dashboard/reports/export.csv").text, "CSV export shows the void reason")
    r.check("shopcashier" in dash.get("/dashboard/reports").text, "reports list sales per cashier")

    # Free minutes: not income on a coin-slot board, a sale in Traditional Café Mode
    free = cash.post("/dashboard/api/pc/add-time", json={"pc_number": 12, "minutes": 5}).json()
    r.check("transaction_id" in free, "minutes are recorded too")

    # Expense from the drawer, receipt, closing the shift
    says(cash.post("/dashboard/api/expenses", json={"amount": 49.5, "category": "Supplies", "note": "=1+1",
                                                    "from_drawer": True}), 200, "cashier records an expense")
    says(cash.post("/dashboard/api/expenses", json={"amount": -5, "category": "Supplies"}), 422, "negative expense rejected")
    dash.post("/dashboard/api/expenses", json={"amount": 9000, "category": "Rent"})
    r.check("9,000" not in cash.get("/dashboard/expenses").text and "9,000" in dash.get("/dashboard/expenses").text,
            "a cashier sees only own expenses, the admin all")
    says(cash.get("/dashboard/expenses/export.csv"), 403, "cashier cannot export expenses")
    r.check("'=1+1" in dash.get("/dashboard/expenses/export.csv").text, "expense CSV cannot run formulas")
    dash.post("/dashboard/api/settings/receipt", json={"name": "Smoke Café", "width_mm": 80})
    receipt = cash.get(f"/dashboard/receipt/{sale.json()['transaction_id']}")
    r.check(receipt.status_code == 200 and "Smoke Café" in receipt.text and "₱20.00" in receipt.text
            and "size: 80mm" in receipt.text, "receipt prints the sale", receipt.text[:200])
    says(cash.get(f"/dashboard/receipt/{other}"), 403, "cashier cannot open someone else's receipt")
    shift = re.search(r"closeShift\(event, (\d+)\)", cash.get("/dashboard/shifts").text)
    r.check(bool(shift), "shift page offers to close the shift")
    if shift:
        resp = cash.post(f"/dashboard/api/shift/{shift[1]}/close", json={"counted_cash": 470, "note": "ok"})
        r.check(resp.status_code == 200 and resp.json()["expected"] == 470.5 and resp.json()["difference"] == -0.5,
                "shift: 500 + 20 sold - 49.50 spent = 470.50 expected", resp.text[:200])
        r.check("short" in dash.get(f"/dashboard/shifts/{shift[1]}").text, "admin sees the shift report")
        says(cash.post(f"/dashboard/api/shift/{shift[1]}/close", json={"counted_cash": 1}), 409, "a closed shift stays closed")
        dash.post(f"/dashboard/api/transactions/{sale.json()['transaction_id']}/void", json={"reason": "later"})
        page = dash.get(f"/dashboard/shifts/{shift[1]}").text
        r.check("₱470.50" in page and "<td>₱20</td>" in page, "a later void does not rewrite a closed shift")

    # Permissions apply at once to a logged-in cashier
    dash.post("/dashboard/api/settings/cashier-permissions", json={"allowed": []})
    says(cash.post("/dashboard/api/pc/add-time", json={"pc_number": 12, "minutes": 5}), 403, "permission removed -> add time refused")
    says(cash.post(pc_url(12, "lock")), 403, "permission removed -> lock refused")
    says(cash.post("/dashboard/api/announcement", json={"text": "x"}), 403, "permission removed -> announce refused")
    r.check("openAddTime(" not in cash.get("/dashboard/pcs").text, "and the buttons are gone")
    dash.post("/dashboard/api/settings/cashier-permissions", json={"allowed": keys})

    # Remove a PC: only when it is off; its sales stay; it returns when it connects
    says(dash.delete(pc_url(12)), 409, "cannot remove a PC that is on")

    # Default password: nothing works until it is changed
    dash.post("/dashboard/api/staff/create", json={"username": "newbie", "password": DEFAULT_PASSWORD, "role": "admin"})
    fresh = _login(base, "newbie", DEFAULT_PASSWORD)
    resp = fresh.get("/dashboard/settings", follow_redirects=False)
    r.check(resp.headers.get("location") == "/dashboard/account", "default password opens only the Account page", f"HTTP {resp.status_code}")
    says(fresh.post(pc_url(12, "lock")), 403, "default password cannot control PCs")
    tok = api.post("/api/auth/token", data={"username": "newbie", "password": DEFAULT_PASSWORD}).json().get("access_token")
    says(api.get("/api/admin/logs", headers={"Authorization": f"Bearer {tok}"}), 403, "default password cannot use the admin API")
    form = {"current_password": DEFAULT_PASSWORD, "new_username": "newbie"}
    fresh.post("/dashboard/account", data={**form, "new_password": DEFAULT_PASSWORD, "confirm_password": DEFAULT_PASSWORD})
    r.check(fresh.get("/dashboard/pcs", follow_redirects=False).status_code == 303, "the default password is not accepted as the new one")
    fresh.post("/dashboard/account", data={**form, "new_password": "better-pw-1", "confirm_password": "better-pw-1"})
    says(fresh.get("/dashboard/settings", follow_redirects=False), 200, "after changing it everything opens")

    # A deleted account is out at once
    ids = re.findall(r"deleteStaff\((\d+), 'newbie'\)", dash.get("/dashboard/staff").text)
    dash.post(f"/dashboard/api/staff/{ids[0]}/delete")
    r.check(fresh.get("/dashboard/pcs", follow_redirects=False).status_code == 302, "a deleted account is logged out at once")


def _remove_pc_checks(base: str, workdir: Path, r: Results):
    """Needs a PC that is off, so it makes PC 13 look unseen for an hour in the database."""
    import sqlite3
    api, dash = httpx.Client(base_url=base, timeout=15), _dashboard(base)

    def make_old(n):
        with sqlite3.connect(workdir / "pisonet.db", timeout=10) as con:
            con.execute("UPDATE pcs SET last_seen = datetime('now', '-1 hour') WHERE pc_number = ?", (n,))
        con.close()

    make_old(13)
    resp = dash.delete("/dashboard/api/pc/13")
    r.check(resp.status_code == 409 and "time left" in resp.text, "cannot remove a PC with time left", resp.text[:160])
    resp = dash.post("/dashboard/api/pc/12/transfer", json={"to_pc": 13})
    r.check(resp.status_code == 409 and "offline" in resp.text, "cannot move time to a PC that is off", resp.text[:160])
    dash.post("/dashboard/api/pc/13/lock")
    resp = dash.delete("/dashboard/api/pc/13")
    r.check(resp.status_code == 200, "remove a PC that is off", resp.text[:160])
    r.check('id="pc-row-13"' not in dash.get("/dashboard/pcs").text, "it is gone from PC Management")
    page = dash.get("/dashboard/reports").text
    r.check("PC 13 (removed)" in page, "its sales stay in the reports")
    resp = dash.post("/dashboard/api/pc/add-time", json={"pc_number": 13, "minutes": 5})
    r.check(resp.status_code == 404, "no time can be added to it", f"HTTP {resp.status_code}")
    hb = api.post("/api/pc/heartbeat/13")
    r.check(hb.status_code == 200 and hb.json()["is_locked"] and 'id="pc-row-13"' in dash.get("/dashboard/pcs").text,
            "it comes back locked when it connects again", f"HTTP {hb.status_code}")


# ── driver ────────────────────────────────────────────────────────────────────

def run_variant(variant: str, keep: bool, upgrade_from: str | None = None) -> Results:
    print(f"\n== {variant}" + (f"  (upgrade from {upgrade_from})" if upgrade_from else "") + " ==")
    r = Results(variant)
    scratch = Path(tempfile.mkdtemp(prefix=f"pisonex-smoke-{variant}-"))
    workdir = scratch / variant
    port = _free_port()
    proc = None
    try:
        _prepare(ROOT / variant, workdir, port, absolute_db=variant == "server-windows")
        if upgrade_from:
            old_db = _seed_old_database(upgrade_from, variant, scratch, r)
            if old_db is None:
                return r
            for suffix in ("", "-wal", "-shm"):   # WAL mode: data may still be in -wal
                src = old_db.with_name(old_db.name + suffix)
                if src.exists():
                    shutil.copyfile(src, workdir / src.name)
        proc = _launch(workdir, port)
        base = f"http://127.0.0.1:{port}"
        if not _wait_healthy(base, proc):
            log = (workdir / "smoke-server.log").read_text(encoding="utf-8", errors="replace")
            r.check(False, "server starts", "\n" + log[-3000:])
            return r
        r.check(True, "server starts")
        try:
            _run_checks(base, r)
            _shop_checks(base, variant, r)
            _remove_pc_checks(base, workdir, r)
            if variant == "server-windows":
                _windows_feature_checks(_dashboard(base), r)
            if variant in PI_VARIANTS:
                _pi_feature_checks(_dashboard(base), r)
            if upgrade_from:
                hb = httpx.post(f"{base}/api/pc/heartbeat/2", timeout=15).json()
                r.check(hb.get("is_locked") is False and hb.get("remaining_seconds", 0) > 0,
                        "session created by the old version survived the upgrade", str(hb.get("remaining_seconds")))
                old = _login(base, "olddefault", DEFAULT_PASSWORD).get("/dashboard/pcs", follow_redirects=False)
                r.check(old.headers.get("location") == "/dashboard/account",
                        "old account with the default password must change it", f"HTTP {old.status_code}")
        except Exception as e:  # a crash in the harness is still a failure
            r.check(False, "checks ran to completion", repr(e))
        log = (workdir / "smoke-server.log").read_text(encoding="utf-8", errors="replace")
        r.check("Traceback" not in log, "no tracebacks in server log",
                log[log.find("Traceback"):][:1500] if "Traceback" in log else "")
        if variant in PI_VARIANTS and not upgrade_from:
            _coin_hardware_checks(variant, scratch, r)
    finally:
        if proc:
            _stop(proc)
        if keep:
            print(f"    (kept {scratch})")
        else:
            shutil.rmtree(scratch, ignore_errors=True)
    return r


def main() -> int:
    # Windows consoles default to cp1252, which can't print the dashes/peso signs used here.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("variants", nargs="*", metavar="VARIANT", help=f"one or more of: {', '.join(VARIANTS)}")
    ap.add_argument("--keep", action="store_true", help="keep temp dirs + server logs")
    ap.add_argument("--upgrade-from", metavar="GIT_REF",
                    help="first boot the variant as it was at GIT_REF (e.g. v1.0.4 or HEAD), "
                         "then run the current code on that database — proves migrations work")
    args = ap.parse_args()

    unknown = [v for v in args.variants if v not in VARIANTS]
    if unknown:
        ap.error(f"unknown variant(s): {', '.join(unknown)}")
    results = [run_variant(v, args.keep, args.upgrade_from) for v in (args.variants or VARIANTS)]

    print("\n== summary ==")
    for r in results:
        status = "PASS" if not r.failed else "FAIL"
        print(f"  {status}  {r.variant}: {r.passed} ok, {len(r.failed)} failed, {len(r.skipped)} skipped")
        for f in r.failed:
            print(f"          - {f.splitlines()[0][:160]}")
    return 1 if any(r.failed for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
