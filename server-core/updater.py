"""Installs a prepared update while the server is stopped, and puts the old version
back when the new one doesn't start.

Runs as its own process (systemd unit / scheduled task), from the saved copy of the
OLD version, so replacing the server's files can't pull the rug from under it. It is
started again at boot until it has finished, so a power cut in the middle is repaired.
Standard library only.

<work>/job.json     what to do (written by services/update_service.py)
<work>/state.json   how far it got; the dashboard shows it
<work>/old, new     the saved old files, and (boards) the new ones
"""

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

DB_SUFFIXES = ("", "-wal", "-shm")


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def set_state(work: Path, phase: str, message: str = "") -> None:
    state = read_json(work / "state.json")
    state.update(phase=phase, message=message, at=time.time())
    write_json(work / "state.json", state)
    log(work, f"{phase} {message}".strip())


def log(work: Path, text: str) -> None:
    with open(work / "update.log", "a", encoding="utf-8") as fh:
        fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def mirror(src: Path, dst: Path, keep: tuple = ()) -> None:
    """Make dst the same as src. Paths in `keep` (shop data inside a program folder)
    are left alone. A missing src removes dst."""
    if dst in keep:
        return
    if src.is_dir() and not src.is_symlink():
        if not dst.is_dir() or dst.is_symlink():
            _remove(dst)
            dst.mkdir(parents=True)
        names = {p.name for p in src.iterdir()}
        for extra in list(dst.iterdir()):
            if extra.name not in names and not any(k == extra or extra in k.parents for k in keep):
                _remove(extra)
        for child in src.iterdir():
            mirror(child, dst / child.name, keep)
    elif src.is_symlink():
        _remove(dst)
        dst.symlink_to(os.readlink(src))
    elif src.exists():
        if dst.is_dir() and not dst.is_symlink():
            _remove(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".upd")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    elif not any(dst in k.parents for k in keep):
        _remove(dst)


def _run(work: Path, commands: list) -> bool:
    ok = True
    for cmd in commands:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=900,
                               stdin=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            log(work, f"{Path(cmd[0]).name} -> {r.returncode} {(r.stdout + r.stderr).strip()[-300:]}")
            ok = ok and r.returncode == 0
        except (OSError, subprocess.SubprocessError) as e:
            log(work, f"{Path(cmd[0]).name} failed: {e}")
            ok = False
    return ok


def _healthy(job: dict, version: str) -> bool:
    """True once the server answers with `version`."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.time() + job["health_timeout"]
    while time.time() < deadline:
        try:
            with opener.open(job["health_url"], timeout=5) as resp:
                if json.load(resp).get("version") == version:
                    return True
        except (OSError, ValueError):
            pass
        time.sleep(1)
    return False


def _copy_db(job: dict, src: Path, dst: Path) -> None:
    for suffix in DB_SUFFIXES:
        a, b = src.with_name(src.name + suffix), dst.with_name(dst.name + suffix)
        if a.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(a, b)
        elif b.exists():
            b.unlink()


def _install(work: Path, job: dict) -> bool:
    _run(work, job["stop"])
    saved_db = work / "old-db" / "pisonet.db"
    _copy_db(job, Path(job["db"]), saved_db)
    set_state(work, "installing")
    root = Path(job["root"])
    keep = tuple(root / k for k in job["keep"])
    if job.get("install"):
        if not _run(work, [job["install"]]):
            return False
    else:
        for item in job["items"]:
            mirror(work / "new" / item, root / item, keep)
    return True


def _roll_back(work: Path, job: dict, why: str) -> None:
    set_state(work, "rolling_back", why)
    _run(work, job["stop"])
    root = Path(job["root"])
    keep = tuple(root / k for k in job["keep"])
    for item in job["items"] + job["shared_items"]:
        mirror(work / "old" / item, root / item, keep)
    _copy_db(job, work / "old-db" / "pisonet.db", Path(job["db"]))
    _run(work, job["start"])
    if _healthy(job, job["from_version"]):
        set_state(work, "rolled_back", why)
    else:
        set_state(work, "failed", why + " The old version was put back but did not start either.")


def run(work: Path) -> None:
    job, phase = read_json(work / "job.json"), read_json(work / "state.json").get("phase")
    if not job:
        return
    if phase not in ("ready", "installing", "checking", "rolling_back"):
        _run(work, job["cleanup"])
        return
    try:
        if phase in ("installing", "rolling_back"):      # the power went out half-way
            _roll_back(work, job, "The update was interrupted.")
            return
        if phase == "ready":
            if not _install(work, job):
                _roll_back(work, job, "The new version could not be installed.")
                return
            set_state(work, "checking")
        _run(work, job["start"])
        if _healthy(job, job["version"]):
            set_state(work, "done")
        else:
            _roll_back(work, job, "The new version did not start.")
    except Exception as e:                               # e.g. disk full
        log(work, f"error: {e!r}")
        try:
            _roll_back(work, job, f"The update failed ({e}).")
        except Exception as e2:
            set_state(work, "failed", f"The update failed ({e}), and so did putting the old version back ({e2}).")
            _run(work, job["start"])
    finally:
        _run(work, job["cleanup"])


if __name__ == "__main__":
    run(Path(sys.argv[1]))
