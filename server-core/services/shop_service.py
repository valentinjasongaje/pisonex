"""Shop control: what cashiers may do, sales per cashier, shifts and expenses."""

from datetime import datetime

from sqlalchemy import case, func
from sqlalchemy.orm import Session as DBSession

from models import AdminUser, CoinTransaction, Expense, ServerConfig, Shift
from services.session_service import NOT_VOIDED

# key -> (label on the Staff page, allowed by default)
CASHIER_PERMISSIONS = {
    "add_time":       ("Add time to a PC", True),
    "lock":           ("Lock a PC (ends the session)", True),
    "pause_transfer": ("Pause a PC and move time to another PC", True),
    "void":           ("Void their own entries (last 24 hours)", False),
    "expenses":       ("Record expenses", True),
    "announce":       ("Send messages and announcements", True),
    "coin_slot":      ("Turn the coin slot on and off", True),
}

EXPENSE_CATEGORIES = ["Electricity", "Internet", "Rent", "Salary", "Repairs",
                      "Supplies", "Food and drinks", "Other"]


# ── Permissions ───────────────────────────────────────────────────────────────

def cashier_permissions(db: DBSession) -> set[str]:
    cfg = db.query(ServerConfig).first()
    if cfg is None or cfg.cashier_permissions is None:
        return {key for key, (_, default) in CASHIER_PERMISSIONS.items() if default}
    return set(cfg.cashier_permissions.split(",")) & set(CASHIER_PERMISSIONS)


def permissions_of(user: AdminUser, db: DBSession) -> set[str]:
    return set(CASHIER_PERMISSIONS) if user.role == "admin" else cashier_permissions(db)


# ── Sales ─────────────────────────────────────────────────────────────────────

def sales_by_staff(db: DBSession, start: datetime, end: datetime) -> list[dict]:
    """One row per account that added time; staff None = the coin slot."""
    live = CoinTransaction.voided_at.is_(None)
    rows = (
        db.query(
            CoinTransaction.staff_username,
            func.sum(case((live, CoinTransaction.amount_php), else_=0)),
            func.sum(case((live & (CoinTransaction.amount_php > 0), 1), else_=0)),
            func.sum(case((live & (CoinTransaction.amount_php == 0), CoinTransaction.seconds_added), else_=0)),
            func.sum(case((live, 0), else_=1)),
        )
        .filter(CoinTransaction.created_at >= start, CoinTransaction.created_at < end)
        .group_by(CoinTransaction.staff_username)
        .all()
    )
    result = [{"staff": s, "pesos": int(p), "count": int(c), "free_minutes": int(f) // 60, "voided": int(v)}
              for s, p, c, f, v in rows]
    return sorted(result, key=lambda r: -r["pesos"])


# ── Shifts ────────────────────────────────────────────────────────────────────

def open_shift(db: DBSession, username: str) -> Shift | None:
    return db.query(Shift).filter(Shift.username == username, Shift.closed_at.is_(None)).first()


def shift_report(db: DBSession, shift: Shift) -> dict:
    """Everything that happened during a shift. All money in centavos."""
    end = shift.closed_at or datetime.utcnow()
    tx, me = CoinTransaction, shift.username
    during = (tx.created_at >= shift.opened_at, tx.created_at < end)

    mine = db.query(tx).filter(tx.staff_username == me, *during).order_by(tx.created_at).all()
    sold = [t for t in mine if not t.voided_at or t.voided_at >= end]   # a later void changes nothing here
    sales = sum(t.amount_php for t in sold) * 100

    # Money given back out of this drawer for entries that are not in `sales` anyway
    refunded = (
        db.query(tx)
        .filter(tx.voided_by == me, tx.voided_at >= shift.opened_at, tx.voided_at < end)
        .all()
    )
    own_ids = {t.id for t in mine}
    refunds = sum(t.amount_php for t in refunded if t.id not in own_ids) * 100

    expenses = (
        db.query(Expense)
        .filter(Expense.username == me, Expense.from_drawer == True,  # noqa: E712
                Expense.spent_at >= shift.opened_at, Expense.spent_at < end)
        .order_by(Expense.spent_at).all()
    )
    spent = sum(e.amount_centavos for e in expenses)
    coin_slot = db.query(func.coalesce(func.sum(tx.amount_php), 0)).filter(
        tx.staff_username.is_(None), NOT_VOIDED, *during).scalar()

    expected = shift.expected_centavos
    if expected is None:
        expected = shift.opening_centavos + sales - refunds - spent
    return {
        "entries": mine,
        "sales": sales,
        "sales_count": sum(1 for t in sold if t.amount_php > 0),
        "free_minutes": sum(t.seconds_added for t in sold if t.amount_php == 0) // 60,
        "voided_count": len(mine) - len(sold),
        "refunds": refunds,
        "expenses": expenses,
        "spent": spent,
        "coin_slot": int(coin_slot) * 100,
        "expected": expected,
        "difference": None if shift.counted_centavos is None else shift.counted_centavos - expected,
    }


def close_shift(db: DBSession, shift: Shift, counted_centavos: int, note: str | None) -> dict:
    shift.closed_at = datetime.utcnow()
    shift.counted_centavos = counted_centavos
    shift.note = note or None
    shift.expected_centavos = shift_report(db, shift)["expected"]
    db.commit()
    return shift_report(db, shift)


def rename_staff(db: DBSession, old: str, new: str) -> None:
    """Sales, shifts and expenses keep the account's name, so they follow a rename."""
    for column in (CoinTransaction.staff_username, CoinTransaction.voided_by, Shift.username, Expense.username):
        db.query(column.class_).filter(column == old).update({column: new}, synchronize_session=False)
