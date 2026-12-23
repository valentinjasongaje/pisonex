"""In-app updates: find a newer Pisonex version, prove it is genuine, install it.

pisonex.com publishes one small signed list (`release.py manifest`) with the newest
version and, per server, a download link, size and SHA-256. Nothing is installed unless
the signature matches release_keys.PUBLIC_KEY and the file matches the list, so neither
the website nor the download host can push other code. Only a plain GET is sent: nothing
about the shop.

start() backs up the data, saves the old program files, then hands over to updater.py,
which runs outside this process because the server has to stop.
"""

import asyncio
import base64
import compileall
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import httpx

import command_store
import paths
import release_keys
import updater
import variant
from config import settings
from version import __version__

logger = logging.getLogger(__name__)

_CHECK_EVERY = 12 * 3600
_FORMAT = 1
_MIN_FREE = 500 * 1024 * 1024
_STUCK_AFTER = 120                  # the updater should start within seconds
BUSY = ("downloading", "preparing", "ready", "installing", "checking", "rolling_back")

FROZEN = paths.FROZEN
ROOT = paths.APP_DIR if FROZEN else paths.APP_DIR.parent     # /opt/pisonex or the install folder
WORK = ROOT / "updates"
FILE_KEY = "server-windows" if variant.NAME == "server-windows" else "server-board"

_manifest: dict | None = None       # newest list whose signature is right
_manifest_raw: bytes = b""
_progress: dict = {}                # downloading / preparing, before updater.py takes over
_lock = threading.Lock()


# ── The signed list ───────────────────────────────────────────────────────────

def parse_version(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"\d+(\.\d+){1,3}", version or ""):
        return ()
    return tuple(int(n) for n in version.split("."))


def verify_manifest(raw: bytes) -> dict:
    """The list inside `raw`, or ValueError when it isn't signed by Pisonex."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    if not release_keys.PUBLIC_KEY.strip():
        raise ValueError("This build has no update key.")
    try:
        doc = json.loads(raw)
        payload = doc["payload"]
        key = serialization.load_pem_public_key(release_keys.PUBLIC_KEY.strip().encode())
        key.verify(base64.b64decode(doc["signature"]), payload.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
        data = json.loads(payload)
    except (InvalidSignature, KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("The update list is not signed by Pisonex.")
    if data.get("format") != _FORMAT or not parse_version(data.get("version", "")):
        raise ValueError("This update needs a newer installer. Download it from pisonex.com.")
    return data


def available() -> str | None:
    """The newer version for this server, or None when it is up to date (or unknown)."""
    if _manifest and FILE_KEY in _manifest["files"] \
            and parse_version(_manifest["version"]) > parse_version(__version__):
        return _manifest["version"]
    return None


def notes() -> str:
    return (_manifest or {}).get("notes", "")


def blocked_reason() -> str | None:
    """Why this install can't update itself, or None."""
    if not release_keys.PUBLIC_KEY.strip():
        return "This build was made without an update key."
    if FROZEN:
        return None
    if variant.NAME == "server-windows" or (ROOT / ".git").exists() or not sys.platform.startswith("linux"):
        return "This server runs from the source code. Update it with git pull."
    return None


async def check_now() -> None:
    global _manifest, _manifest_raw
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        resp = await client.get(settings.UPDATE_MANIFEST_URL)
    resp.raise_for_status()
    data = verify_manifest(resp.content)
    if not _manifest or parse_version(data["version"]) >= parse_version(_manifest["version"]):
        _manifest, _manifest_raw = data, resp.content


async def check_loop():
    next_check = time.time()
    while True:
        await asyncio.sleep(60)          # also lets the server start first
        try:
            finish_after_restart()
        except OSError as e:
            logger.warning("Could not tidy up after the update: %s", e)
        if time.time() < next_check or not release_keys.PUBLIC_KEY.strip():
            continue
        next_check = time.time() + _CHECK_EVERY
        try:
            await check_now()
            if available():
                logger.info("Pisonex %s is available (running %s)", available(), __version__)
        except Exception as e:
            logger.debug("Update check failed: %s", e)


# ── Progress ──────────────────────────────────────────────────────────────────

def status() -> dict:
    """{phase, message, percent, version}. phase is "" when nothing happened yet."""
    if _progress:
        return dict(_progress)
    state = updater.read_json(WORK / "state.json")
    if state.get("phase") == "ready" and time.time() - state.get("at", 0) > _STUCK_AFTER:
        return {**state, "phase": "failed", "message": "The updater did not start. Nothing was changed."}
    return state or {"phase": ""}


def is_busy() -> bool:
    return status().get("phase") in BUSY


def _set(phase: str, percent: int = 0, message: str = "", version: str = "") -> None:
    global _progress
    _progress = {"phase": phase, "percent": percent, "message": message,
                 "version": version or _progress.get("version", "")}


def finish_after_restart() -> None:
    """Record how the last update ended and delete its files, once updater.py is finished."""
    state = updater.read_json(WORK / "state.json")
    if state.get("phase") not in ("done", "rolled_back", "failed") or state.get("tidied"):
        return
    if time.time() - state.get("at", 0) < 30:    # updater.py may still be closing
        return
    for name in ("old", "new", "old-db", "package.zip", "setup.exe", "job.json"):
        if state["phase"] != "failed":           # keep the saved copies when a person must help
            updater._remove(WORK / name)
    updater.write_json(WORK / "state.json", {**state, "tidied": True})
    if state["phase"] == "done":
        _record("INFO", f"Updated from {state.get('from_version')} to {state.get('version')}")
    else:
        _record("ERROR", f"Update to {state.get('version')} failed: {state.get('message')}")


def _record(level: str, message: str) -> None:
    """A line in System Logs."""
    from database import SessionLocal
    from models import SystemLog
    with SessionLocal() as db:
        db.add(SystemLog(level=level, source="update", message=message))
        db.commit()
    logger.log(logging.getLevelName(level), message)


# ── Download ──────────────────────────────────────────────────────────────────

def download(entry: dict, dest: Path, progress=lambda percent: None) -> None:
    """Fetch one file from the signed list; ValueError unless size and SHA-256 match."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    digest, done, shown = hashlib.sha256(), 0, -1
    with httpx.Client(timeout=60, follow_redirects=True) as client, \
            client.stream("GET", entry["url"]) as resp:
        resp.raise_for_status()
        with open(part, "wb") as fh:
            for chunk in resp.iter_bytes(1 << 17):
                done += len(chunk)
                if done > entry["size"]:
                    break
                digest.update(chunk)
                fh.write(chunk)
                percent = done * 100 // entry["size"]
                if percent != shown:
                    shown = percent
                    progress(percent)
    if done != entry["size"] or digest.hexdigest() != entry["sha256"]:
        part.unlink(missing_ok=True)
        raise ValueError("The downloaded file is damaged or not genuine. Try again.")
    os.replace(part, dest)


def file_matches(path: Path, entry: dict) -> bool:
    if path.stat().st_size != entry["size"]:
        return False
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest() == entry["sha256"]


# ── Install ───────────────────────────────────────────────────────────────────

def start() -> str:
    """Begin updating in the background. Returns the version, or raises ValueError."""
    version = available()
    if blocked_reason():
        raise ValueError(blocked_reason())
    if not version:
        raise ValueError("This server already has the newest version.")
    with _lock:
        if is_busy():
            raise ValueError("An update is already running.")
        _set("downloading", version=version)
    threading.Thread(target=_prepare, args=(version, _manifest["files"][FILE_KEY]), daemon=True).start()
    return version


def _prepare(version: str, entry: dict) -> None:
    global _progress
    venv_changed = False
    try:
        WORK.mkdir(exist_ok=True)
        if os.name != "nt":
            os.chmod(WORK, 0o700)            # holds a copy of the database
        for name in ("old", "new", "old-db", "state.json", "job.json", "update.log"):
            updater._remove(WORK / name)
        if shutil.disk_usage(WORK).free < _MIN_FREE + entry["size"]:
            raise ValueError("Not enough free disk space. Free up about 1 GB and try again.")
        package = WORK / ("setup.exe" if FROZEN else "package.zip")
        download(entry, package, lambda p: _set("downloading", p))

        _set("preparing", message="Backing up your data")
        from services import backup_service
        backup_service.create_backup("before-update")

        _set("preparing", message="Saving the current version")
        job = _windows_job(package) if FROZEN else _board_job(package)
        for item in job["items"] + job["shared_items"]:
            updater.mirror(ROOT / item, WORK / "old" / item, tuple(WORK / "old" / k for k in job["keep"]))
        if "venv" in job["shared_items"]:
            _set("preparing", message="Installing Python packages. This can take 20 minutes")
            venv_changed = True
            _pip_install(WORK / "new" / variant.NAME / "requirements.txt")

        job.update(version=version, from_version=__version__, root=str(ROOT), db=str(_db_path()),
                   health_url=f"http://127.0.0.1:{settings.SERVER_PORT}/health", health_timeout=300)
        updater.write_json(WORK / "job.json", job)
        updater.write_json(WORK / "state.json", {"phase": "ready", "version": version,
                                                 "from_version": __version__, "at": time.time()})
        _set("preparing", message="Waiting for the coin slot to be free")
        for _ in range(120):
            if not command_store.anyone_inserting_coins():
                break
            time.sleep(1)
        logger.warning("Installing Pisonex %s (was %s)", version, __version__)
        _launch_updater()
        _progress = {}
    except Exception as e:
        logger.exception("Update to %s failed", version)
        if venv_changed:
            updater.mirror(WORK / "old" / "venv", ROOT / "venv")
        updater._remove(WORK / "state.json")
        message = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
        _set("failed", message=f"{message} Nothing was changed.")


def _db_path() -> Path:
    from database import engine
    return Path(engine.url.database).resolve()


def _windows_job(setup: Path) -> dict:
    return {
        "items": ["PisonexServer.exe", "_internal"], "shared_items": [],
        "keep": ["_internal/dashboard/static/wallpapers"],
        "install": [str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/LOG={WORK / 'setup.log'}"],
        # the installer stops the service too; taskkill only matters when it hangs
        "stop": [["net", "stop", "PisonexServer"], ["taskkill", "/F", "/IM", "PisonexServer.exe"]],
        "start": [["net", "start", "PisonexServer"]],
        "cleanup": [["schtasks", "/Delete", "/F", "/TN", "PisonexUpdate"]],
    }


def _board_job(package: Path) -> dict:
    """Unpack the new code next to the old one and compile it for this board's Python."""
    from cryptography.fernet import Fernet, InvalidToken
    new = WORK / "new"
    plain = WORK / "package.plain"
    try:
        plain.write_bytes(Fernet(release_keys.PACKAGE_KEY.encode()).decrypt(package.read_bytes()))
        with zipfile.ZipFile(plain) as zf:
            zf.extractall(new)
    except InvalidToken:
        raise ValueError("The update package could not be opened.")
    finally:
        plain.unlink(missing_ok=True)

    if not (paths.APP_DIR / "main.py").exists():       # customer image: bytecode only
        for folder in (new / "server-core", new / variant.NAME):
            if not compileall.compile_dir(folder, quiet=1, legacy=True, force=True):
                raise ValueError("The new version doesn't work with this board's Python. "
                                 "Install the new SD card image instead.")
            for source in folder.rglob("*.py"):
                source.unlink()

    items = ["server-core", "VERSION"]
    items += sorted(f"{variant.NAME}/{p.name}" for p in (new / variant.NAME).iterdir())
    old_req = paths.APP_DIR / "requirements.txt"
    new_req = new / variant.NAME / "requirements.txt"
    same = old_req.exists() and old_req.read_text().split() == new_req.read_text().split()
    return {
        "items": items, "shared_items": [] if same else ["venv"], "keep": [],
        "stop": [["systemctl", "stop", "pisonex"]],
        "start": [["systemctl", "reset-failed", "pisonex"], ["systemctl", "start", "pisonex"]],
        "cleanup": [["systemctl", "disable", "pisonex-update"]],
    }


def _pip_install(requirements: Path) -> None:
    cmd = [str(ROOT / "venv" / "bin" / "python"), "-m", "pip", "install", "--quiet", "-r", str(requirements)]
    if os.uname().machine == "armv7l":                 # same as deploy/install.sh
        cmd += ["--extra-index-url", "https://www.piwheels.org/simple"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if r.returncode != 0:
        raise ValueError(f"Python packages could not be installed ({r.stderr.strip()[-200:]}).")


_UNIT = """[Unit]
Description=Pisonex: install an update (removes itself when done)
After=network.target

[Service]
Type=simple
ExecStart={python} {script} {work}

[Install]
WantedBy=multi-user.target
"""


def _launch_updater() -> None:
    """Start updater.py from the saved old files, and again at boot until it is done."""
    if FROZEN:
        exe = WORK / "old" / "PisonexUpdater.exe"      # own name: the installer kills PisonexServer.exe
        shutil.copy2(WORK / "old" / "PisonexServer.exe", exe)
        commands = [["schtasks", "/Create", "/F", "/TN", "PisonexUpdate", "/SC", "ONSTART", "/RU", "SYSTEM",
                     "/RL", "HIGHEST", "/TR", f'"{exe}" apply-update'],
                    ["schtasks", "/Run", "/TN", "PisonexUpdate"]]
    else:
        core = WORK / "old" / "server-core"
        script = core / ("updater.py" if (core / "updater.py").exists() else "updater.pyc")
        Path("/etc/systemd/system/pisonex-update.service").write_text(
            _UNIT.format(python=os.path.realpath(sys.executable), script=script, work=WORK))
        commands = [["systemctl", "daemon-reload"], ["systemctl", "enable", "pisonex-update"],
                    ["systemctl", "start", "pisonex-update"]]
    for cmd in commands:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            raise ValueError(f"The updater could not be started ({(r.stderr or r.stdout).strip()[-200:]}).")
