"""Dashboard → Update: update this server, then the café PCs. Admin only.

Not gated by the license: an unlicensed server may still get fixes.
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from dashboard.routes import _pc_is_online, _require_admin_json, _validate_session, templates
from database import get_db
from services import client_update, update_service
from services.session_service import SessionService

router = APIRouter(prefix="/dashboard")
logger = logging.getLogger(__name__)


def _pc_rows(db: Session) -> list[dict]:
    info = client_update.status()
    rows = []
    for pc in SessionService(db).get_all_pcs():
        version = info["versions"].get(pc.pc_number)
        if pc.pc_number in info["updating"]:
            state = "Updating"
        elif version == info["target"]:
            state = "Up to date"
        elif pc.pc_number in info["failed"]:
            state = "Update failed. Check this PC"
        elif version is None:
            state = "Off"
        elif version == "":
            state = "Install 1.1.0 or newer by hand once"
        elif info["phase"] == "running":
            state = "Waiting until nobody uses it"
        else:
            state = "Older version"
        rows.append({"number": pc.pc_number, "online": _pc_is_online(pc),
                     "version": version or ("older than 1.1.0" if version == "" else "—"), "state": state})
    return rows


def _status(db: Session) -> dict:
    clients = client_update.status()
    return {"available": update_service.available(), "server": update_service.status(),
            "clients": {k: clients[k] for k in ("phase", "message", "percent", "ready")},
            "pcs": _pc_rows(db)}


@router.get("/update", response_class=HTMLResponse)
def update_page(request: Request, db: Session = Depends(get_db),
                current_user: Optional[dict] = Depends(_validate_session)):
    if not current_user:
        return RedirectResponse("/dashboard/login", status_code=302)
    if current_user["role"] != "admin":
        return RedirectResponse("/dashboard", status_code=302)
    return templates.TemplateResponse("update.html", {
        "request": request, "status": _status(db), "notes": update_service.notes(),
        "blocked": update_service.blocked_reason(),
    })


@router.get("/api/update/status")
def update_status(db: Session = Depends(get_db),
                  current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    return _status(db)


@router.post("/api/update/check")
async def update_check(current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    try:
        await update_service.check_now()
    except ValueError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.warning("Update check failed: %s", e)
        raise HTTPException(status_code=502, detail="Could not reach pisonex.com. Check the internet connection.")
    return {"available": update_service.available()}


@router.post("/api/update/server")
def update_server(current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    try:
        return {"version": update_service.start()}
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/api/update/clients")
def update_clients(current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    try:
        client_update.start()
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"status": "started"}


@router.post("/api/update/clients/stop")
def update_clients_stop(current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    client_update.stop()
    return {"status": "stopped"}
