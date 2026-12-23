"""Updates the client on the café PCs through this server.

The server downloads the client installer once (checked against the signed list) and
offers it over the LAN. A PC is only told to update while nobody uses it. One PC goes
first; the others follow once it is back with the new version, so a bad build can't take
down the whole shop. On the PC the watchdog service checks the signature again before it
installs anything.

State is in memory: after a server restart the admin presses the button again.
"""

import logging
import threading
import time

from services import update_service
from version import __version__

logger = logging.getLogger(__name__)

DIR = update_service.WORK / "client"
SETUP, MANIFEST = DIR / "setup.exe", DIR / "manifest.json"
_TIMEOUT = 15 * 60          # download + install + back online
_AT_ONCE = 3                # an Orange Pi's network and SD card are slow

_lock = threading.RLock()
_versions: dict[int, str] = {}      # pc_number -> version it reported ("" = older than 1.1.0)
_run: dict = {"phase": "", "message": "", "percent": 0}
_offered: dict[int, float] = {}     # pc_number -> when it was told to update
_failed: set[int] = set()
_first_ok = False                   # the first PC came back with the new version


def _entry() -> dict | None:
    m = update_service._manifest
    if m and m["version"] == __version__:
        return m["files"].get("client")
    return None


def status() -> dict:
    with _lock:
        _check_timeouts()
        return {**_run, "target": __version__, "ready": _entry() is not None,
                "versions": dict(_versions), "updating": sorted(_offered), "failed": sorted(_failed)}


def start() -> None:
    global _first_ok
    entry = _entry()
    if not entry:
        raise ValueError(f"The client for version {__version__} is not available yet. Check for updates first.")
    with _lock:
        if _run["phase"] in ("downloading", "running"):
            raise ValueError("The café PCs are already being updated.")
        _offered.clear()
        _failed.clear()
        _first_ok = False
        _run.update(phase="downloading", message="", percent=0)
    threading.Thread(target=_download, args=(entry, update_service._manifest_raw), daemon=True).start()


def stop(message: str = "") -> None:
    with _lock:
        _run.update(phase="stopped" if message else "", message=message)
        _offered.clear()


def _download(entry: dict, raw: bytes) -> None:
    try:
        if not (SETUP.exists() and update_service.file_matches(SETUP, entry)):
            update_service.download(entry, SETUP, lambda p: _run.update(percent=p))
        MANIFEST.write_bytes(raw)
        with _lock:
            if _run["phase"] == "downloading":
                _run.update(phase="running")
        logger.info("Client %s is ready for the café PCs", __version__)
    except Exception as e:
        logger.warning("Client update download failed: %s", e)
        stop(str(e) or type(e).__name__)


def _check_timeouts() -> None:
    late = [n for n, since in _offered.items() if time.time() - since > _TIMEOUT]
    for number in late:
        del _offered[number]
        _failed.add(number)
        logger.warning("PC %d did not come back with client %s", number, __version__)
    if late and not _first_ok and _run["phase"] == "running":
        stop(f"PC {late[0]:02d} did not come back with the new version, so the other PCs were left alone. "
             "Check that PC, then start again.")


def heartbeat(pc_number: int, version: str, idle: bool) -> str | None:
    """Called for every client heartbeat. Returns the version to install now, or None."""
    global _first_ok
    with _lock:
        _versions[pc_number] = version
        if _run["phase"] != "running":
            return None
        if version == __version__:
            if _offered.pop(pc_number, None) is not None:
                _first_ok = True
                logger.info("PC %d now runs client %s", pc_number, version)
            _failed.discard(pc_number)
            return None
        _check_timeouts()
        newer = update_service.parse_version(version) > update_service.parse_version(__version__)
        if _run["phase"] != "running" or not version or newer or pc_number in _failed:
            return None
        if not idle:
            _offered.pop(pc_number, None)       # someone sat down first; try again later
            return None
        if pc_number not in _offered:
            if len(_offered) >= (_AT_ONCE if _first_ok else 1):
                return None
            _offered[pc_number] = time.time()
        return __version__
