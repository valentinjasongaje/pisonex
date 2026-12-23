"""Dashboard routes for running the shop: PC actions, voids, receipts, shifts, expenses."""

import csv
import io
import re
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from config import settings
from database import get_db
from dashboard.routes import (
    _csv_text, _localtime_filter, _pc_is_online, _require, _require_active_license,
    _require_admin_json, _validate_session, templates,
)
from models import CoinTransaction, Expense, ServerConfig, Shift, SystemLog
from services import localtime, shop_service, wol
from services.session_service import SessionService

router = APIRouter(prefix="/dashboard")
_License = Depends(_require_active_license)

_MAX_PESOS = 10_000_000


def _conflict(e: ValueError) -> HTTPException:
    return HTTPException(status_code=409, detail=str(e))


def _centavos(pesos: float) -> int:
    return round(pesos * 100)


# ── PC actions ────────────────────────────────────────────────────────────────

class EditPcBody(BaseModel):
    name: str = Field(max_length=40)
    mac_address: str = ""


class TransferBody(BaseModel):
    to_pc: int


@router.post("/api/pc/{pc_number}/edit", dependencies=[_License])
def edit_pc(pc_number: int, body: EditPcBody, db: Session = Depends(get_db),
            current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    name, mac = body.name.strip(), body.mac_address.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name cannot be empty")
    if mac and not re.fullmatch(r"([0-9A-Fa-f]{2}[:-]?){5}[0-9A-Fa-f]{2}", mac):
        raise HTTPException(status_code=422, detail="Write the MAC address like AA:BB:CC:DD:EE:FF")
    svc = SessionService(db)
    pc = svc.get_pc(pc_number)
    if pc and mac and wol.normalize_mac(mac) == wol.normalize_mac(pc.mac_address):
        mac = pc.mac_address        # unchanged: keep it exactly as the client reports it
    try:
        pc = svc.edit_pc(pc_number, name, mac)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise _conflict(e)
    return {"pc_number": pc_number, "name": pc.name, "mac_address": pc.mac_address}


@router.delete("/api/pc/{pc_number}", dependencies=[_License])
def delete_pc(pc_number: int, db: Session = Depends(get_db),
              current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    svc = SessionService(db)
    pc = svc.get_pc(pc_number)
    if not pc:
        raise HTTPException(status_code=404, detail=f"PC {pc_number} not found")
    if _pc_is_online(pc):
        raise HTTPException(status_code=409, detail=f"PC {pc_number:02d} is on. Shut it down first, "
                                                    "or it will come back by itself.")
    try:
        svc.delete_pc(pc_number, current_user["username"])
    except ValueError as e:
        raise _conflict(e)
    return {"status": "removed", "pc_number": pc_number}


@router.post("/api/pc/{pc_number}/pause", dependencies=[_License])
def pause_pc(pc_number: int, db: Session = Depends(get_db),
             current_user: Optional[dict] = Depends(_validate_session)):
    _require(current_user, "pause_transfer")
    svc = SessionService(db)
    try:
        session = svc.pause_session(pc_number, current_user["username"])
    except ValueError as e:
        raise _conflict(e)
    return {"status": "paused", "remaining_seconds": svc.remaining_seconds(session)}


@router.post("/api/pc/{pc_number}/resume", dependencies=[_License])
def resume_pc(pc_number: int, db: Session = Depends(get_db),
              current_user: Optional[dict] = Depends(_validate_session)):
    _require(current_user, "pause_transfer")
    svc = SessionService(db)
    try:
        session = svc.resume_session(pc_number, current_user["username"])
    except ValueError as e:
        raise _conflict(e)
    return {"status": "running", "remaining_seconds": svc.remaining_seconds(session)}


@router.post("/api/pc/{pc_number}/transfer", dependencies=[_License])
def transfer_pc(pc_number: int, body: TransferBody, db: Session = Depends(get_db),
                current_user: Optional[dict] = Depends(_validate_session)):
    """Move the time that is left (and the member, if any) to a free PC."""
    _require(current_user, "pause_transfer")
    svc = SessionService(db)
    target = svc.get_pc(body.to_pc)
    if target and not _pc_is_online(target):
        raise HTTPException(status_code=409, detail=f"PC {body.to_pc:02d} is offline. Turn it on first.")
    try:
        session = svc.transfer_session(pc_number, body.to_pc, current_user["username"])
    except ValueError as e:
        raise _conflict(e)
    return {"status": "moved", "to_pc": body.to_pc, "remaining_seconds": svc.remaining_seconds(session)}


# ── Void and receipt ──────────────────────────────────────────────────────────

class VoidBody(BaseModel):
    reason: str = Field(max_length=200)


@router.post("/api/transactions/{tx_id}/void", dependencies=[_License])
def void_transaction(tx_id: int, body: VoidBody, db: Session = Depends(get_db),
                     current_user: Optional[dict] = Depends(_validate_session)):
    _require(current_user, "void")
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="Write the reason, so the owner can follow it later")
    tx = db.query(CoinTransaction).filter(CoinTransaction.id == tx_id).first()
    if not tx:
        raise HTTPException(status_code=404, detail="Entry not found")
    if current_user["role"] != "admin" and (
            tx.staff_username != current_user["username"]
            or tx.created_at < datetime.utcnow() - timedelta(hours=24)):
        raise HTTPException(status_code=403, detail="You can only void your own entries from the last 24 hours")
    try:
        taken = SessionService(db).void_transaction(tx, current_user["username"], reason)
    except ValueError as e:
        raise _conflict(e)
    return {"status": "voided", "amount_php": tx.amount_php, "seconds_taken_back": taken}


@router.get("/receipt/{tx_id}", response_class=HTMLResponse)
def receipt_page(tx_id: int, request: Request, db: Session = Depends(get_db),
                 current_user: Optional[dict] = Depends(_validate_session)):
    if not current_user:
        return RedirectResponse("/dashboard/login", status_code=302)
    tx = db.query(CoinTransaction).filter(CoinTransaction.id == tx_id).first()
    if not tx:
        raise HTTPException(status_code=404, detail="Entry not found")
    if current_user["role"] != "admin" and tx.staff_username != current_user["username"]:
        raise HTTPException(status_code=403, detail="You can only print receipts for your own entries")
    cfg = db.query(ServerConfig).first()
    return templates.TemplateResponse("receipt.html", {
        "request": request, "tx": tx, "cfg": cfg,
        "shop_name": (cfg and cfg.receipt_name) or settings.BRANCH_NAME or "Internet Café",
    })


class ReceiptSettingsBody(BaseModel):
    name: str = Field("", max_length=60)
    address: str = Field("", max_length=120)
    footer: str = Field("", max_length=200)
    width_mm: int = 58
    auto_print: bool = False


@router.post("/api/settings/receipt")
def save_receipt_settings(body: ReceiptSettingsBody, db: Session = Depends(get_db),
                          current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    if body.width_mm not in (58, 80):
        raise HTTPException(status_code=422, detail="Paper width must be 58 or 80 mm")
    cfg = db.query(ServerConfig).first()
    cfg.receipt_name = body.name.strip() or None
    cfg.receipt_address = body.address.strip() or None
    cfg.receipt_footer = body.footer.strip() or None
    cfg.receipt_width_mm = body.width_mm
    cfg.receipt_auto_print = body.auto_print
    db.commit()
    return {"status": "ok"}


class CashierPermissionsBody(BaseModel):
    allowed: list[str]


@router.post("/api/settings/cashier-permissions")
def save_cashier_permissions(body: CashierPermissionsBody, db: Session = Depends(get_db),
                             current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    unknown = set(body.allowed) - set(shop_service.CASHIER_PERMISSIONS)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown permission: {', '.join(sorted(unknown))}")
    db.query(ServerConfig).first().cashier_permissions = ",".join(sorted(set(body.allowed)))
    db.commit()
    return {"status": "ok", "allowed": sorted(set(body.allowed))}


# ── Shifts ────────────────────────────────────────────────────────────────────

class OpenShiftBody(BaseModel):
    opening_cash: float = Field(ge=0, le=_MAX_PESOS)


class CloseShiftBody(BaseModel):
    counted_cash: float = Field(ge=0, le=_MAX_PESOS)
    note: str = Field("", max_length=300)


def _visible_shift(db: Session, shift_id: int, current_user: dict) -> Shift:
    shift = db.query(Shift).filter(Shift.id == shift_id).first()
    if not shift or (current_user["role"] != "admin" and shift.username != current_user["username"]):
        raise HTTPException(status_code=404, detail="Shift not found")
    return shift


@router.get("/shifts", response_class=HTMLResponse)
def shifts_page(request: Request, db: Session = Depends(get_db),
                current_user: Optional[dict] = Depends(_validate_session)):
    if not current_user:
        return RedirectResponse("/dashboard/login", status_code=302)
    mine = shop_service.open_shift(db, current_user["username"])
    shifts = db.query(Shift)
    if current_user["role"] != "admin":
        shifts = shifts.filter(Shift.username == current_user["username"])
    shifts = shifts.order_by(desc(Shift.opened_at)).limit(100).all()

    # A cashier's recent entries, so they can print or void them
    recent = (
        db.query(CoinTransaction)
        .filter(CoinTransaction.staff_username == current_user["username"],
                CoinTransaction.created_at >= datetime.utcnow() - timedelta(hours=24))
        .order_by(desc(CoinTransaction.created_at)).limit(100).all()
    )
    return templates.TemplateResponse("shifts.html", {
        "request": request, "mine": mine,
        "report": shop_service.shift_report(db, mine) if mine else None,
        "shifts": shifts, "recent": recent,
    })


@router.get("/shifts/{shift_id}", response_class=HTMLResponse)
def shift_page(shift_id: int, request: Request, db: Session = Depends(get_db),
               current_user: Optional[dict] = Depends(_validate_session)):
    if not current_user:
        return RedirectResponse("/dashboard/login", status_code=302)
    shift = _visible_shift(db, shift_id, current_user)
    return templates.TemplateResponse("shift_report.html", {
        "request": request, "shift": shift, "r": shop_service.shift_report(db, shift),
        "is_admin": current_user["role"] == "admin",
    })


@router.post("/api/shift/open")
def open_shift(body: OpenShiftBody, db: Session = Depends(get_db),
               current_user: Optional[dict] = Depends(_validate_session)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if shop_service.open_shift(db, current_user["username"]):
        raise HTTPException(status_code=409, detail="You already have an open shift")
    shift = Shift(username=current_user["username"], opening_centavos=_centavos(body.opening_cash))
    db.add(shift)
    db.commit()
    return {"status": "open", "id": shift.id}


@router.post("/api/shift/{shift_id}/close")
def close_shift(shift_id: int, body: CloseShiftBody, db: Session = Depends(get_db),
                current_user: Optional[dict] = Depends(_validate_session)):
    """The cashier closes their own shift; the admin can close a forgotten one."""
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    shift = _visible_shift(db, shift_id, current_user)
    if shift.closed_at:
        raise HTTPException(status_code=409, detail="This shift is already closed")
    report = shop_service.close_shift(db, shift, _centavos(body.counted_cash), body.note.strip())
    return {"status": "closed", "id": shift.id, "expected": report["expected"] / 100,
            "difference": report["difference"] / 100}


# ── Expenses ──────────────────────────────────────────────────────────────────

class ExpenseBody(BaseModel):
    amount: float = Field(gt=0, le=_MAX_PESOS)
    category: str
    note: str = Field("", max_length=200)
    spent_on: Optional[date] = None      # None = now
    from_drawer: bool = False


def _month(text: str) -> date:
    try:
        return datetime.strptime(text, "%Y-%m").date()
    except ValueError:
        return localtime.today().replace(day=1)


def _month_expenses(db: Session, month: date, current_user: dict) -> list[Expense]:
    start, end = localtime.month_range(month)
    query = db.query(Expense).filter(Expense.spent_at >= start, Expense.spent_at < end)
    if current_user["role"] != "admin":      # rent and salaries are not the cashier's business
        query = query.filter(Expense.username == current_user["username"])
    return query.order_by(desc(Expense.spent_at)).all()


@router.get("/expenses", response_class=HTMLResponse)
def expenses_page(request: Request, month: str = "", db: Session = Depends(get_db),
                  current_user: Optional[dict] = Depends(_validate_session)):
    if not current_user:
        return RedirectResponse("/dashboard/login", status_code=302)
    if "expenses" not in current_user["perms"]:
        return RedirectResponse("/dashboard", status_code=302)
    first = _month(month)
    expenses = _month_expenses(db, first, current_user)
    by_category: dict[str, int] = {}
    for e in expenses:
        by_category[e.category] = by_category.get(e.category, 0) + e.amount_centavos
    start, end = localtime.month_range(first)
    income = db.query(func.coalesce(func.sum(CoinTransaction.amount_php), 0)).filter(
        CoinTransaction.created_at >= start, CoinTransaction.created_at < end,
        CoinTransaction.voided_at.is_(None)).scalar()
    total = sum(e.amount_centavos for e in expenses)
    return templates.TemplateResponse("expenses.html", {
        "request": request, "month": first, "today": localtime.today(),
        "previous": first - timedelta(days=1), "next": first + timedelta(days=32),
        "expenses": expenses, "total": total, "income": int(income) * 100,
        "by_category": sorted(by_category.items(), key=lambda c: -c[1]),
        "categories": shop_service.EXPENSE_CATEGORIES,
        "is_admin": current_user["role"] == "admin",
    })


@router.post("/api/expenses")
def add_expense(body: ExpenseBody, db: Session = Depends(get_db),
                current_user: Optional[dict] = Depends(_validate_session)):
    _require(current_user, "expenses")
    if body.category not in shop_service.EXPENSE_CATEGORIES:
        raise HTTPException(status_code=422, detail="Unknown category")
    if _centavos(body.amount) < 1:
        raise HTTPException(status_code=422, detail="Enter an amount")
    today = localtime.today()
    spent_at = datetime.utcnow()
    if body.spent_on and body.spent_on != today:
        if body.spent_on > today:
            raise HTTPException(status_code=422, detail="The date is in the future")
        spent_at = localtime.utc_start(body.spent_on) + timedelta(hours=12)
    expense = Expense(amount_centavos=_centavos(body.amount), category=body.category,
                      note=body.note.strip() or None, spent_at=spent_at,
                      username=current_user["username"], from_drawer=body.from_drawer)
    db.add(expense)
    db.commit()
    return {"status": "saved", "id": expense.id}


@router.delete("/api/expenses/{expense_id}")
def delete_expense(expense_id: int, db: Session = Depends(get_db),
                   current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    expense = db.query(Expense).filter(Expense.id == expense_id).first()
    if not expense:
        raise HTTPException(status_code=404, detail="Expense not found")
    db.add(SystemLog(level="WARNING", source="admin", message=(
        f"{current_user['username']} deleted expense #{expense.id}: ₱{expense.amount_centavos / 100:.2f} "
        f"{expense.category} by {expense.username} ({expense.note or 'no note'})")))
    db.delete(expense)
    db.commit()
    return {"status": "deleted"}


@router.get("/expenses/export.csv")
def export_expenses(month: str = "", db: Session = Depends(get_db),
                    current_user: Optional[dict] = Depends(_validate_session)):
    _require_admin_json(current_user)
    first = _month(month)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Category", "Amount (₱)", "Note", "Recorded by", "Paid from the counter"])
    for e in reversed(_month_expenses(db, first, current_user)):
        writer.writerow([_localtime_filter(e.spent_at, "%Y-%m-%d"), e.category, f"{e.amount_centavos / 100:.2f}",
                         _csv_text(e.note), e.username,
                         "yes" if e.from_drawer else "no"])
    # BOM so Excel shows the peso sign correctly
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="pisonex-expenses-{first:%Y-%m}.csv"'})
