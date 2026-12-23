from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from database import get_db
from api.auth import get_current_admin
from schemas import AddTimeRequest, AddTimeResponse, SessionStatusResponse
from services.session_service import SessionService
import command_store

router = APIRouter(
    prefix="/api/session",
    tags=["session"],
    # Admin JWT required: without it anyone on the cafe LAN could grant
    # themselves free time. The dashboard uses its own /dashboard/api/*
    # routes; this REST API is for scripts/integrations only.
    dependencies=[Depends(get_current_admin)],
)


@router.post("/add-time", response_model=AddTimeResponse)
def add_time(body: AddTimeRequest, db: Session = Depends(get_db),
             admin=Depends(get_current_admin)):
    """
    Called by the hardware controller (coin slot) after coin insertion.
    Converts pesos to seconds and creates or extends a PC session.
    Also called by admin to manually top-up via the dashboard.
    Member-aware: if a member is logged in, the transaction is associated with them.
    """
    svc = SessionService(db)
    pc = svc.get_pc(body.pc_number)

    if not pc:
        raise HTTPException(404, f"PC {body.pc_number} not registered")
    if not pc.is_online:
        raise HTTPException(400, f"PC {body.pc_number} is offline")
    if body.pesos <= 0:
        raise HTTPException(422, "Pesos must be greater than 0")

    # Check if a member is logged in — associate transaction with them
    user_id = command_store.get_member_for_pc(body.pc_number)

    # If member is in zero-time state, coin insertion cancels the auto-logout timer
    if user_id is not None:
        command_store.clear_zero_time_since(body.pc_number)
        command_store.clear_idle_since(body.pc_number)

    try:
        seconds, session = svc.add_time_by_pesos(
            body.pc_number, body.pesos, user_id=user_id, staff=admin.username)
    except ValueError as e:
        raise HTTPException(422, str(e))

    return AddTimeResponse(
        pc_number=body.pc_number,
        pesos_added=body.pesos,
        seconds_added=seconds,
        total_seconds=session.granted_seconds,
        session_token=session.session_token,
    )


@router.get("/{pc_number}", response_model=SessionStatusResponse)
def get_session(pc_number: int, db: Session = Depends(get_db)):
    """Returns the current session status for a given PC."""
    svc = SessionService(db)
    session = svc.get_active_session(pc_number)

    if not session:
        return SessionStatusResponse(
            has_session=False,
            remaining_seconds=0,
        )

    remaining_sec = svc.remaining_seconds(session)
    return SessionStatusResponse(
        has_session=True,
        remaining_seconds=remaining_sec,
        granted_seconds=session.granted_seconds,
        started_at=session.started_at,
        session_token=session.session_token,
    )


@router.post("/{pc_number}/end")
def end_session(pc_number: int, db: Session = Depends(get_db)):
    """Admin or client: end the current session and lock the PC."""
    svc = SessionService(db)
    ok = svc.end_session(pc_number)
    if not ok:
        raise HTTPException(404, f"PC {pc_number} not found")
    return {"status": "session ended", "pc_number": pc_number}
