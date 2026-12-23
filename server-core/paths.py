"""Where things live. Code is shared, data belongs to the install.

APP_DIR        the variant folder (server/, server-orangepi/) or, for the Windows
               installer, the folder with PisonexServer.exe: .env, pisonet.db, data/...
CORE_DIR       this folder, or PyInstaller's _internal/: templates and static files.
WALLPAPER_DIR  pictures uploaded in the dashboard. Kept where 1.0.x stored them, so
               an update never loses a shop's wallpapers.
"""
import os
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))

if FROZEN:
    APP_DIR = Path(sys.executable).resolve().parent
    CORE_DIR = Path(os.environ.get("PISONEX_BUNDLE_DIR") or sys._MEIPASS)
    WALLPAPER_DIR = CORE_DIR / "dashboard" / "static" / "wallpapers"
else:
    import variant
    APP_DIR = Path(variant.__file__).resolve().parent
    CORE_DIR = Path(__file__).resolve().parent
    WALLPAPER_DIR = APP_DIR / "dashboard" / "static" / "wallpapers"

ENV_FILE = APP_DIR / ".env"
TEMPLATES_DIR = CORE_DIR / "dashboard" / "templates"
STATIC_DIR = CORE_DIR / "dashboard" / "static"
