"""
End-to-end test of in-app updates, on throwaway copies.

A real server (Orange Pi variant, bytecode only like a customer's SD card) finds a signed
update on a local web server, installs it and restarts. Only what needs a real board is
replaced: systemctl becomes a small start/stop script. Three installs run side by side:

  good    the new version is installed; data, settings and pictures survive
  broken  the new version crashes at start; the old one and its database come back
  power   the power is cut half-way through; the next boot repairs it

It also checks that unsigned lists and changed files are refused, and the order in which
café PCs are updated. pisonex.com is never contacted.

Usage:  python tools/update_test.py
"""

from __future__ import annotations

import compileall
import functools
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release
import smoke_test as smoke

ROOT = release.ROOT
VARIANT = "server-orangepi"
OLD, NEW = release.read_version(), "99.0.0"

# Starts/stops one install, and runs the server with the systemd parts replaced.
HARNESS = r'''
import os, signal, subprocess, sys, time
from pathlib import Path
action, home = sys.argv[1], Path(sys.argv[2])
variant_dir, pid_file = home / "server-orangepi", home.parent / "server.pid"
if action == "start":
    log = open(home.parent / "server.log", "a")
    flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0
    p = subprocess.Popen([sys.executable, __file__, "serve", str(home)], cwd=variant_dir, stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, creationflags=flags, start_new_session=os.name != "nt")
    pid_file.write_text(str(p.pid))
elif action == "stop":
    try:
        os.kill(int(pid_file.read_text()), signal.SIGTERM)
        time.sleep(1.5)
    except (OSError, ValueError):
        pass
else:
    sys.path[:0] = [str(variant_dir), str(home / "server-core")]
    from services import update_service as u
    me = [sys.executable, __file__]
    real_job = u._board_job
    def board_job(package):
        job = real_job(package)
        job.update(stop=[me + ["stop", str(home)]], start=[me + ["start", str(home)]], cleanup=[])
        return job
    def launch():
        u.updater.write_json(u.WORK / "job.json", {**u.updater.read_json(u.WORK / "job.json"), "health_timeout": 15 if home.parent.name == "broken" else 60})
        flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0
        subprocess.Popen([sys.executable, str(u.WORK / "old/server-core/updater.pyc"), str(u.WORK)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, start_new_session=os.name != "nt")
    u.blocked_reason, u._board_job, u._launch_updater = lambda: None, board_job, launch
    import app
    app.run()
'''


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def make_package(tmp: Path, keys: Path, broken: bool) -> Path:
    """What `release.py build` makes, for version NEW."""
    src = tmp / ("src-broken" if broken else "src-good")
    for folder in ("server-core", "server", VARIANT):
        shutil.copytree(ROOT / folder, src / folder, ignore=smoke._IGNORE)
    shutil.copy(keys, src / "server-core" / "release_keys.py")
    (src / "VERSION").write_text(NEW)
    (src / "server-core" / "version.py").write_text(f'__version__ = "{NEW}"\n')
    if broken:
        with open(src / "server-core" / "app.py", "a") as fh:
            fh.write("\nraise RuntimeError('broken release')\n")
    dest = tmp / "www" / f"{src.name}.zip"
    release.ROOT, release.VERSION_FILE, release.KEYS_PY = src, src / "VERSION", keys
    release.build_board_package(NEW, dest)
    return dest


def make_install(tmp: Path, name: str, keys: Path, manifest_url: str) -> tuple[Path, str]:
    """A customer's board: bytecode only, no git."""
    home, port = tmp / name / "pisonex", smoke._free_port()
    smoke._prepare(ROOT / VARIANT, home / VARIANT, port)
    shutil.copy(keys, home / "server-core" / "release_keys.py")
    shutil.copy(ROOT / "VERSION", home / "VERSION")
    with open(home / VARIANT / ".env", "a") as fh:
        fh.write(f"UPDATE_MANIFEST_URL={manifest_url}\n")
    for folder in (home / "server-core", home / VARIANT):
        compileall.compile_dir(folder, quiet=1, legacy=True)
        for source in folder.rglob("*.py"):
            source.unlink()
    return home, f"http://127.0.0.1:{port}"


def harness(tmp: Path, action: str, home: Path):
    env = dict(os.environ, HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9",
               NO_PROXY="127.0.0.1,localhost", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    subprocess.run([sys.executable, str(tmp / "harness.py"), action, str(home)], env=env, check=True)


def wait_for(what, timeout: float = 90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            value = what()
            if value:
                return value
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    return None


def version_of(base: str) -> str | None:
    try:
        return httpx.get(f"{base}/health", timeout=3).json()["version"]
    except httpx.HTTPError:
        return None


def boot(tmp: Path, home: Path, base: str) -> httpx.Client:
    harness(tmp, "start", home)
    assert wait_for(lambda: version_of(base) == OLD), (home.parent / "server.log").read_text()[-3000:]
    dash = httpx.Client(base_url=base, timeout=20)
    dash.post("/dashboard/login", data={"username": "admin", "password": smoke.ADMIN_PASSWORD})
    for pc in (1, 2, 3):
        httpx.post(f"{base}/api/pc/register", params={"pc_number": pc, "mac_address": f"AA:BB:CC:00:00:0{pc}"})
    dash.post("/dashboard/api/pc/add-time", json={"pc_number": 1, "minutes": 30})
    (home / VARIANT / "dashboard/static/wallpapers/shop.jpg").write_bytes(b"picture")
    return dash


def ended(home: Path):
    state = home / "updates" / "state.json"
    data = json.loads(state.read_text()) if state.exists() else {}
    return data if data.get("phase") in ("done", "rolled_back", "failed") else None


def check_data(r, home: Path, base: str, label: str):
    hb = httpx.post(f"{base}/api/pc/heartbeat/1").json()
    r.check(not hb["is_locked"] and hb["remaining_seconds"] > 1500, f"{label}: PC 1 keeps its time", str(hb)[:200])
    r.check((home / VARIANT / "dashboard/static/wallpapers/shop.jpg").exists(), f"{label}: pictures are kept")
    r.check(any((home / VARIANT / "backups").glob("*before-update.zip")), f"{label}: a backup was made first")


def run_good(tmp, home, base, r):
    dash = boot(tmp, home, base)
    r.check(dash.get("/dashboard/api/update/status").json()["available"] is None, "nothing offered before a check")
    r.check(dash.post("/dashboard/api/update/server").status_code == 409, "cannot update when nothing is newer")
    answer = dash.post("/dashboard/api/update/check")
    r.check(answer.json().get("available") == NEW, "the signed update is found", answer.text[:200])
    page = dash.get("/dashboard/update").text
    r.check(f"Update to {NEW}" in page and "Faster" in page, "Update page offers it with its notes")
    r.check("See the update" in dash.get("/dashboard/pcs").text, "other pages show the notice")
    r.check(dash.post("/dashboard/api/update/server").status_code == 200, "update starts")
    r.check(dash.post("/dashboard/api/update/server").status_code == 409, "a second click is refused")
    state = wait_for(lambda: ended(home), 150) or {}
    log = home / "updates" / "update.log"
    r.check(state.get("phase") == "done" and version_of(base) == NEW, "good: the new version runs",
            f"{state} {log.read_text()[-800:] if log.exists() else ''}")
    r.check((home / "VERSION").read_text() == NEW, "good: VERSION file is updated")
    r.check(not list((home / "server-core").rglob("*.py")), "good: no source code left on the board")
    check_data(r, home, base, "good")


def run_broken(tmp, home, base, r):
    dash = boot(tmp, home, base)
    dash.post("/dashboard/api/update/check")
    r.check(dash.post("/dashboard/api/update/server").status_code == 200, "broken: update starts")
    state = wait_for(lambda: ended(home), 150) or {}
    r.check(state.get("phase") == "rolled_back" and version_of(base) == OLD, "broken: the old version is back", str(state))
    r.check((home / "VERSION").read_text().strip() == OLD, "broken: VERSION file is back")
    r.check(dash.get("/dashboard/api/update/status").json()["server"]["phase"] == "rolled_back",
            "broken: the dashboard says so")
    check_data(r, home, base, "broken")


def run_power_cut(tmp, home, base, r):
    """Stop the updater's work half-way, then do what the board does at the next boot."""
    dash = boot(tmp, home, base)
    dash.post("/dashboard/api/update/check")
    dash.post("/dashboard/api/update/server")
    work = home / "updates"
    wait_for(lambda: (work / "job.json").exists() or None)
    state = wait_for(lambda: ended(home), 150) or {}          # finish once to get a real job + saved files
    assert state.get("phase") == "done", state
    harness(tmp, "stop", home)
    (home / "server-core" / "app.pyc").unlink()               # half-copied program
    state["phase"] = "installing"
    (work / "state.json").write_text(json.dumps(state))
    subprocess.run([sys.executable, str(work / "old/server-core/updater.pyc"), str(work)], timeout=90)
    state = json.loads((work / "state.json").read_text())
    r.check(state["phase"] == "rolled_back" and version_of(base) == OLD, "power cut: repaired at the next boot", str(state))
    check_data(r, home, base, "power cut")


def run_refusals(tmp, home, base, r, www: Path, sign, entries):
    dash = boot(tmp, home, base)
    manifest = www / "refuse.json"
    good = json.loads(sign(NEW, entries))
    manifest.write_text(json.dumps({**good, "payload": good["payload"].replace(NEW, "98.0.0")}))
    resp = dash.post("/dashboard/api/update/check")
    r.check(resp.status_code == 502 and "not signed" in resp.text, "a changed list is refused", resp.text[:200])
    changed = {**entries, "server-board": {**entries["server-board"], "sha256": "0" * 64}}
    manifest.write_text(sign(NEW, changed))
    dash.post("/dashboard/api/update/check")
    dash.post("/dashboard/api/update/server")
    state = wait_for(lambda: (s := dash.get("/dashboard/api/update/status").json()["server"])["phase"] == "failed" and s)
    r.check(bool(state) and "not genuine" in state["message"] and version_of(base) == OLD,
            "a changed file is refused and nothing is installed", str(state))

    # Café PCs: the list must have the version this server runs.
    hb = lambda pc, version="1.0.9": httpx.post(f"{base}/api/pc/heartbeat/{pc}",
                                                params={"version": version}).json()["client_update_version"]
    resp = dash.post("/dashboard/api/update/clients")
    r.check(resp.status_code == 409, "PCs wait for the client of this version", resp.text[:200])
    harness(tmp, "stop", home)
    manifest.write_text(sign(OLD, entries))
    harness(tmp, "start", home)
    wait_for(lambda: version_of(base) == OLD)
    dash.post("/dashboard/api/update/check")
    r.check(hb(2) is None, "no PC updates before the admin says so")
    r.check(httpx.get(f"{base}/api/pc/update/setup").status_code == 404, "no installer is served either")
    dash.post("/dashboard/api/update/clients")
    wait_for(lambda: dash.get("/dashboard/api/update/status").json()["clients"]["phase"] == "running")
    r.check(hb(1) is None, "a PC in use is left alone")
    r.check(hb(2) == OLD, "an idle PC goes first")
    r.check(hb(3) is None, "the next PC waits for the first")
    setup = httpx.get(f"{base}/api/pc/update/setup").content
    r.check(hashlib.sha256(setup).hexdigest() == entries["client"]["sha256"], "the PC gets the right installer")
    r.check(httpx.get(f"{base}/api/pc/update/manifest").content == manifest.read_bytes(), "and the signed list")
    r.check(hb(2, OLD) is None and hb(3) == OLD, "when the first is back, the next one follows")
    r.check(hb(3, "") is None, "a client too old to update itself is not told to")
    rows = {p["number"]: p for p in dash.get("/dashboard/api/update/status").json()["pcs"]}
    r.check(rows[2]["state"] == "Up to date", "the Update page shows it", str(rows))
    dash.post("/dashboard/api/update/clients/stop")
    r.check(hb(3) is None, "Stop works")
    cashier = httpx.Client(base_url=base)
    r.check(cashier.post("/dashboard/api/update/server").status_code == 401, "not without logging in")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec

    tmp = Path(tempfile.mkdtemp(prefix="pisonex-update-"))
    r = smoke.Results("updates")
    installs: list[Path] = []
    www = tmp / "www"
    www.mkdir()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(www)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        (tmp / "harness.py").write_text(HARNESS)
        key = ec.generate_private_key(ec.SECP256R1())
        public = key.public_key().public_bytes(ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo).decode()
        keys = tmp / "release_keys.py"
        keys.write_text(f'PUBLIC_KEY = """{public}"""\nPACKAGE_KEY = "{Fernet.generate_key().decode()}"\n')
        (www / "client.exe").write_bytes(os.urandom(200_000))

        def entry(path: Path) -> dict:
            return {"url": f"{url}/{path.name}", "size": path.stat().st_size, "sha256": release._sha256(path)}

        def sign(version: str, files: dict) -> str:
            return release.sign_manifest({"format": 1, "version": version, "notes": "Faster", "files": files}, key)

        entries = {}
        for name in ("good", "broken"):
            entries[name] = {"server-board": entry(make_package(tmp, keys, name == "broken")),
                             "client": entry(www / "client.exe")}
            (www / f"{name}.json").write_text(sign(NEW, entries[name]))

        cases = {"good": (run_good, "good"), "broken": (run_broken, "broken"),
                 "power": (run_power_cut, "good"),
                 "refuse": (functools.partial(run_refusals, www=www, sign=sign, entries=entries["good"]), "refuse")}
        with ThreadPoolExecutor() as pool:
            jobs = {}
            for name, (func, manifest) in cases.items():
                home, base = make_install(tmp, name, keys, f"{url}/{manifest}.json")
                installs.append(home)
                jobs[name] = pool.submit(func, tmp, home, base, r)
            for name, job in jobs.items():
                try:
                    job.result()
                except Exception as e:
                    r.check(False, f"{name}: ran to completion", repr(e)[:3000])
    finally:
        for home in installs:
            try:
                harness(tmp, "stop", home)
            except Exception as e:
                print(f"could not stop {home}: {e}")
        server.shutdown()
        if r.failed:
            print(f"(kept {tmp})")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{'FAIL' if r.failed else 'PASS'}  updates: {r.passed} ok, {len(r.failed)} failed")
    return 1 if r.failed else 0


if __name__ == "__main__":
    sys.exit(main())
