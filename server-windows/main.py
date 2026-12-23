"""Pisonex server entry point. All code lives in ../server-core; this folder only
holds what is specific to this board (variant.py, requirements, deploy/) and the
install's own data (.env, pisonet.db, data/, backups/, uploaded pictures)."""
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parent / "server-core"
for _p in (str(_CORE), str(_HERE)):          # variant folder first, then the core
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)

from app import app  # noqa: E402,F401  (uvicorn main:app)

if __name__ == "__main__":
    from app import run
    run()
