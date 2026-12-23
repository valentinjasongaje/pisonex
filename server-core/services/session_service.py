import uuid
import logging
from datetime import datetime, timezone
from sqlalchemy.orm import Session as DBSession
from sqlalchemy import func
from models import PC, Session, CoinTransaction, SystemLog, User, ServerConfig
from services.rate_service import pesos_to_seconds, pesos_for_seconds
import command_store

logger = logging.getLogger(__name__)

# ── Module-level pending state (survives requests, resets on server restart) ──
# Tracks PCs with a brand-new session that the client hasn't acknowledged yet.
# On first client heartbeat we reset started_at so the full time is granted.
_pending_start: set[int] = set()
# How many seconds were added since the client's last heartbeat (for notification).
_pending_notify: dict[int, int] = {}


# Entries that count as sales: a voided one stays in the list but counts nowhere.
NOT_VOIDED = CoinTransaction.voided_at.is_(None)


class SessionService:
    def __init__(self, db: DBSession):
        self._db = db

    # ── PC helpers ────────────────────────────────────────────────

    def get_pc(self, pc_number: int) -> PC | None:
        return (
            self._db.query(PC)
            .filter(PC.pc_number == pc_number, PC.deleted_at.is_(None))
            .first()
        )

    def get_all_pcs(self) -> list[PC]:
        return self._db.query(PC).filter(PC.deleted_at.is_(None)).order_by(PC.pc_number).all()

    def _restore_if_deleted(self, pc_number: int) -> None:
        """A removed PC that connects again is evidently still in use: bring it back."""
        pc = (self._db.query(PC)
              .filter(PC.pc_number == pc_number, PC.deleted_at.isnot(None)).first())
        if pc:
            pc.deleted_at = None
            pc.is_locked = True
            self._log("INFO", "pc", f"PC {pc_number:02d} connected again after it was removed")
            self._db.flush()

    def edit_pc(self, pc_number: int, name: str, mac_address: str | None) -> PC:
        """Raises LookupError (unknown PC) or ValueError (MAC used by another PC)."""
        pc = self.get_pc(pc_number)
        if not pc:
            raise LookupError(f"PC {pc_number} not found")
        if mac_address:
            other = (self._db.query(PC)
                     .filter(func.upper(PC.mac_address) == mac_address.upper(), PC.id != pc.id).first())
            if other:
                raise ValueError(f"PC {other.pc_number:02d} already has this MAC address")
        pc.name = name
        pc.mac_address = mac_address or None
        self._db.commit()
        return pc

    def delete_pc(self, pc_number: int, staff: str) -> None:
        """Remove a PC from the dashboard; its sales stay in the reports.
        The caller checks that the PC is off. Raises LookupError / ValueError."""
        pc = self.get_pc(pc_number)
        if not pc:
            raise LookupError(f"PC {pc_number} not found")
        if self.remaining_seconds(self.get_active_session(pc_number)) > 0:
            raise ValueError(f"PC {pc_number:02d} still has time left. Move the time to another PC or lock it first.")
        self.end_session(pc_number)
        for user in self._db.query(User).filter(User.logged_in_pc_id == pc.id).all():
            user.logged_in_pc_id = None
        command_store.forget_pc(pc_number)
        pc.deleted_at = datetime.utcnow()
        pc.mac_address = None          # free it for the machine's new PC number
        pc.is_online = False
        pc.rate_profile_id = None
        pc.name = f"PC {pc_number:02d}"
        self._log("INFO", "pc", f"{staff} removed PC {pc_number:02d}")
        self._db.commit()

    def register_pc(self, pc_number: int, mac_address: str, ip_address: str = None) -> PC:
        # A MAC identifies the physical machine, and pcs.mac_address is UNIQUE.
        # When a machine is renumbered in the client setup (e.g. PC 1 -> PC 2),
        # its MAC is still on the old row; registering the new number then
        # crashed with an IntegrityError (500) and the client showed "can't
        # connect" forever. Release the MAC from the old row first.
        if mac_address:
            stale = (self._db.query(PC)
                     .filter(PC.mac_address == mac_address, PC.pc_number != pc_number)
                     .all())
            for old in stale:
                old.mac_address = None
                self._log("WARNING", "pc",
                          f"Machine {mac_address} moved from PC {old.pc_number:02d} "
                          f"to PC {pc_number:02d} (renumbered in the client setup)")
            if stale:
                self._db.flush()   # release before the new row claims the MAC

        self._restore_if_deleted(pc_number)
        pc = self.get_pc(pc_number)
        if pc:
            pc.mac_address = mac_address
            pc.ip_address = ip_address
            pc.last_seen = datetime.utcnow()
            pc.is_online = True
        else:
            pc = PC(
                pc_number=pc_number,
                name=f"PC {pc_number:02d}",
                mac_address=mac_address,
                ip_address=ip_address,
                is_locked=True,
                is_online=True,
                last_seen=datetime.utcnow(),
            )
            self._db.add(pc)
            self._log("INFO", "pc", f"Registered PC {pc_number:02d} ({mac_address})")
        self._db.commit()
        self._db.refresh(pc)
        return pc

    def update_heartbeat(self, pc_number: int, ip_address: str = None) -> PC | None:
        pc = self.get_pc(pc_number)
        if not pc:
            self._restore_if_deleted(pc_number)
            pc = self.get_pc(pc_number)
        if not pc:
            return None
        pc.last_seen = datetime.utcnow()
        pc.is_online = True
        if ip_address:
            pc.ip_address = ip_address
        self._db.commit()
        return pc

    # ── Session helpers ───────────────────────────────────────────

    def get_active_session(self, pc_number: int) -> Session | None:
        pc = self.get_pc(pc_number)
        if not pc:
            return None
        return (
            self._db.query(Session)
            .filter(Session.pc_id == pc.id, Session.is_active == True)
            .first()
        )

    def remaining_seconds(self, session: Session) -> int:
        if not session or not session.is_active:
            return 0
        return max(0, int(session.granted_seconds - self.elapsed_seconds(session)))

    @staticmethod
    def elapsed_seconds(session: Session) -> float:
        """Time used so far. While paused the clock stands at paused_at."""
        now = session.paused_at or datetime.utcnow()
        return (now - session.started_at).total_seconds()

    # ── Pause / move ──────────────────────────────────────────────

    def pause_session(self, pc_number: int, staff: str) -> Session:
        """Lock the PC and stop its clock. Raises ValueError with the reason if it can't."""
        session = self._running_session(pc_number)
        if session.paused_at:
            raise ValueError(f"PC {pc_number:02d} is already paused")
        now = datetime.utcnow()
        if pc_number in _pending_start:
            session.started_at = now     # the client hasn't started this session yet
        session.paused_at = now
        self.get_pc(pc_number).is_locked = True
        self._log("INFO", "session", f"{staff} paused PC {pc_number:02d} "
                                     f"({self.remaining_seconds(session)}s left)")
        self._db.commit()
        return session

    def resume_session(self, pc_number: int, staff: str) -> Session:
        session = self.get_active_session(pc_number)
        if not session or not session.paused_at:
            raise ValueError(f"PC {pc_number:02d} is not paused")
        session.started_at += datetime.utcnow() - session.paused_at
        session.paused_at = None
        self.get_pc(pc_number).is_locked = False
        self._log("INFO", "session", f"{staff} continued PC {pc_number:02d} "
                                     f"({self.remaining_seconds(session)}s left)")
        self._db.commit()
        return session

    def transfer_session(self, from_pc: int, to_pc: int, staff: str) -> Session:
        """Move the running session, its time and its member to another free PC."""
        if from_pc == to_pc:
            raise ValueError("Choose a different PC")
        session = self._running_session(from_pc)
        source, target = self.get_pc(from_pc), self.get_pc(to_pc)
        if not target:
            raise ValueError(f"PC {to_pc} not found")
        if not target.is_online:
            raise ValueError(f"PC {to_pc:02d} is offline. Turn it on first.")
        if (self.get_active_session(to_pc) or command_store.get_member_for_pc(to_pc) is not None
                or command_store.is_receiving_coins(to_pc)):
            raise ValueError(f"PC {to_pc:02d} is in use")

        if session.paused_at:       # it continues on the new PC
            session.started_at += datetime.utcnow() - session.paused_at
            session.paused_at = None
        session.pc_id = target.id
        source.is_locked, target.is_locked = True, False
        if from_pc in _pending_start:
            _pending_start.discard(from_pc)
            _pending_start.add(to_pc)
        _pending_notify.pop(from_pc, None)

        member_id = command_store.get_member_for_pc(from_pc)
        if member_id is not None:
            member = self._db.query(User).filter(User.id == member_id).first()
            command_store.unbind_member(from_pc)
            if member:
                member.logged_in_pc_id = target.id
                member.last_activity_at = datetime.utcnow()
                command_store.bind_member(to_pc, member.id)
        for number in (from_pc, to_pc):
            command_store.clear_zero_time_since(number)
            command_store.clear_idle_since(number)
        command_store.mark_pc_had_session(to_pc)
        self._log("INFO", "session", f"{staff} moved {self.remaining_seconds(session)}s "
                                     f"from PC {from_pc:02d} to PC {to_pc:02d}")
        self._db.commit()
        return session

    def _running_session(self, pc_number: int) -> Session:
        if not self.get_pc(pc_number):
            raise ValueError(f"PC {pc_number} not found")
        if command_store.is_receiving_coins(pc_number):
            raise ValueError(f"PC {pc_number:02d} is receiving coins. Wait until the customer is done.")
        session = self.get_active_session(pc_number)
        if self.remaining_seconds(session) <= 0:
            raise ValueError(f"PC {pc_number:02d} has no time left")
        return session

    # ── Void ──────────────────────────────────────────────────────

    def void_transaction(self, tx: CoinTransaction, staff: str, reason: str) -> int:
        """Cancel a sale: it stops counting, and what is left of its time is taken
        back from its session (wherever that was moved to). Returns the seconds taken."""
        if tx.voided_at:
            raise ValueError("This entry is already voided")
        tx.voided_at, tx.voided_by, tx.void_reason = datetime.utcnow(), staff, reason
        taken = 0
        session = None
        if tx.session_id:
            session = (self._db.query(Session)
                       .filter(Session.id == tx.session_id, Session.is_active == True).first())  # noqa: E712
        if session:
            taken = min(tx.seconds_added, self.remaining_seconds(session))
            session.granted_seconds -= taken
        self._log("WARNING", "admin", f"{staff} voided transaction #{tx.id} (₱{tx.amount_php}, "
                                      f"{taken}s taken back): {reason}")
        self._db.commit()
        if session and self.remaining_seconds(session) == 0:
            self.end_session(session.pc.pc_number)
        return taken

    def add_time_by_pesos(self, pc_number: int, pesos: int, user_id: int = None,
                          staff: str = None) -> tuple[int, Session]:
        """
        Converts pesos to seconds, creates or extends an active session.
        If user_id is provided, associates the transaction with that member.
        staff = the dashboard account that took the money; None = the coin slot.
        Returns (seconds_added, session).
        """
        pc = self.get_pc(pc_number)
        if not pc:
            raise ValueError(f"PC {pc_number} not found")

        # Use the PC's assigned rate profile (falls back to Default if None)
        profile_id = pc.rate_profile_id or 1
        seconds = pesos_to_seconds(pesos, self._db, profile_id=profile_id)
        if seconds == 0:
            raise ValueError(f"₱{pesos} does not convert to any time")

        session = self.get_active_session(pc_number)

        if session:
            session.granted_seconds += seconds
        else:
            session = Session(
                pc_id=pc.id,
                user_id=user_id,
                granted_seconds=seconds,
                session_token=str(uuid.uuid4()),
                started_at=datetime.utcnow(),
            )
            self._db.add(session)
            pc.is_locked = False
            _pending_start.add(pc_number)
            command_store.mark_pc_had_session(pc_number)

        _pending_notify[pc_number] = _pending_notify.get(pc_number, 0) + seconds

        self._record(pc, session, user_id, pesos, seconds, staff)
        self._log(
            "INFO", "session",
            f"₱{pesos} → {seconds}s added to PC {pc_number:02d}" + (f" by {staff}" if staff else "")
        )
        self._db.commit()
        self._db.refresh(session)
        return seconds, session

    def _record(self, pc: PC, session: Session, user_id: int | None, pesos: int,
                seconds: int, staff: str | None) -> None:
        self._db.flush()            # gives a new session its id
        self._db.add(CoinTransaction(
            pc_id=pc.id, user_id=user_id, amount_php=pesos, seconds_added=seconds,
            session_id=session.id, staff_username=staff,
        ))

    def last_transaction_id(self, session: Session) -> int | None:
        return (self._db.query(func.max(CoinTransaction.id))
                .filter(CoinTransaction.session_id == session.id).scalar())

    def add_time_seconds(self, pc_number: int, seconds: int, user_id: int = None,
                         staff: str = None) -> Session:
        """Dashboard: add minutes without a peso amount.

        In Traditional Café Mode this is how the cashier sells time, so the sale is
        recorded with the price of those minutes at the PC's rate. With a coin slot
        it is time given for free: recorded as ₱0, so it can be voided and shows up
        in the cashier's shift report without changing the income.
        """
        pc = self.get_pc(pc_number)
        if not pc:
            raise ValueError(f"PC {pc_number} not found")

        session = self.get_active_session(pc_number)
        if session:
            session.granted_seconds += seconds
        else:
            session = Session(
                pc_id=pc.id,
                user_id=user_id,
                granted_seconds=seconds,
                session_token=str(uuid.uuid4()),
                started_at=datetime.utcnow(),
            )
            self._db.add(session)
            pc.is_locked = False
            _pending_start.add(pc_number)
            command_store.mark_pc_had_session(pc_number)

        _pending_notify[pc_number] = _pending_notify.get(pc_number, 0) + seconds

        srv_cfg = self._db.query(ServerConfig).first()
        sold = bool(srv_cfg and srv_cfg.traditional_mode_enabled)
        pesos = pesos_for_seconds(seconds, self._db, profile_id=pc.rate_profile_id or 1) if sold else 0
        self._record(pc, session, user_id, pesos, seconds, staff or "admin")
        self._log("INFO", "admin", f"{staff or 'Admin'} added {seconds}s to PC {pc_number:02d}"
                                   + (f" for ₱{pesos}" if sold else ""))
        self._db.commit()
        self._db.refresh(session)
        return session

    def acknowledge_session_start(self, pc_number: int, session) -> None:
        """
        Called on each client heartbeat. Keeps `started_at` pinned to "now"
        while the session is "pending" — i.e. created but not yet acknowledged
        as ticking by the user.

        A session enters pending state in two situations:
          1. A new session was just created (first coin or admin add-time) and
             the client hasn't received it yet — without the reset, the gap
             between server-side creation and the client's next heartbeat poll
             would be deducted from the granted time.
          2. The coin slot is still open (`receiving_coins == True`).  The lock
             screen is in front showing the Receiving Coins card while the user
             keeps inserting coins; the user hasn't "started using" the PC yet,
             so the session clock must not tick during this window.  Without
             this, every second spent feeding coins (often 30 s+) is silently
             deducted before the timer even appears.

        The pending flag is only cleared once the slot is closed AND the client
        has seen the heartbeat — so the timer starts ticking the moment the
        user presses "Done inserting Coins" and the lock screen dismisses.
        """
        if pc_number not in _pending_start or not session or session.paused_at:
            return
        session.started_at = datetime.utcnow()
        self._db.commit()
        # Hold the pending flag until the slot actually closes.  As long as
        # the user is still inserting coins, every heartbeat refreshes
        # started_at so the clock effectively pauses.
        if not command_store.is_receiving_coins(pc_number):
            _pending_start.discard(pc_number)

    def pop_pending_notification(self, pc_number: int) -> int:
        """Returns seconds added since the last heartbeat and clears the counter."""
        return _pending_notify.pop(pc_number, 0)

    def end_session(self, pc_number: int) -> bool:
        session = self.get_active_session(pc_number)
        pc = self.get_pc(pc_number)
        if not pc:
            return False

        # ── Member-aware termination ─────────────────────────────────────
        # If a member is currently logged in to this PC AND the session is
        # being ended with time still remaining (admin Lock / forced end —
        # NOT the natural-expiry path where remaining is already 0), preserve
        # their unused time by saving it back to user.balance_seconds and
        # cleanly logging them out.  Without this, an admin lock silently
        # discards paid-for time, leaving the member stuck bound to a locked
        # PC with no session until the zero-time sweep eventually unbinds them.
        #
        # No `logout_deduction_minutes` penalty is applied — that penalty was
        # designed to discourage voluntary mid-session logout, but an admin
        # lock isn't the customer's fault.
        if session:
            remaining_sec = self.remaining_seconds(session)
            member_user_id = command_store.get_member_for_pc(pc_number)
            if remaining_sec > 0 and member_user_id is not None:
                member_user = (
                    self._db.query(User).filter(User.id == member_user_id).first()
                )
                if member_user is not None:
                    member_user.balance_seconds = remaining_sec
                    member_user.logged_in_pc_id = None
                    command_store.unbind_member(pc_number)
                    command_store.clear_zero_time_since(pc_number)
                    command_store.clear_idle_since(pc_number)
                    self._log(
                        "INFO", "session",
                        f"Admin-end on PC {pc_number:02d} preserved {remaining_sec}s "
                        f"to member {member_user.username}'s balance",
                    )

            session.used_seconds = min(int(self.elapsed_seconds(session)), session.granted_seconds)
            session.is_active = False
            session.ended_at = datetime.utcnow()
            session.paused_at = None
        pc.is_locked = True
        self._log("INFO", "session", f"Session ended for PC {pc_number:02d}")
        self._db.commit()
        return True

    def get_today_earnings(self, pc_number: int | None = None) -> dict:
        """
        Returns today's session earnings (since midnight UTC) for a specific PC
        or for all PCs if pc_number is None.

        The earnings are derived from CoinTransaction records — amount_php is the
        peso amount collected, seconds_added / 60 gives approximate minutes.

        Returns {"total_pesos": int, "total_sessions": int, "total_minutes": int}.
        """
        today_midnight = datetime.utcnow().replace(
            hour=0, minute=0, second=0, microsecond=0
        )

        # Free minutes (₱0) are not sales; leave them out of the minutes sold.
        query = self._db.query(CoinTransaction).filter(
            CoinTransaction.created_at >= today_midnight, NOT_VOIDED, CoinTransaction.amount_php > 0
        )

        pc_obj = None
        if pc_number is not None:
            pc_obj = self.get_pc(pc_number)
            if not pc_obj:
                return {"total_pesos": 0, "total_sessions": 0, "total_minutes": 0}
            query = query.filter(CoinTransaction.pc_id == pc_obj.id)

        rows = query.all()
        total_pesos = sum(r.amount_php for r in rows)
        total_minutes = sum(r.seconds_added for r in rows) // 60

        # Count distinct sessions started today for this PC (or all PCs)
        session_query = self._db.query(func.count(Session.id)).filter(
            Session.started_at >= today_midnight
        )
        if pc_number is not None:
            if pc_obj:
                session_query = session_query.filter(Session.pc_id == pc_obj.id)
            else:
                session_query = session_query.filter(False)

        total_sessions = session_query.scalar() or 0

        return {
            "total_pesos": int(total_pesos),
            "total_sessions": int(total_sessions),
            "total_minutes": int(total_minutes),
        }

    def get_all_pcs_today_earnings(self) -> list[dict]:
        """
        Returns yesterday's (UTC) earnings for every PC — used by the nightly
        archive task to sync to pisonex.com.
        """
        from datetime import timedelta
        today_midnight = datetime.utcnow().replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return self.get_earnings_for_utc_date(today_midnight - timedelta(days=1))

    def get_earnings_for_utc_date(self, utc_date: datetime) -> list[dict]:
        """
        Returns per-PC earnings for a specific UTC calendar day.
        utc_date can be any datetime — the time component is ignored; the
        query covers the full UTC day containing that datetime.

        Returns a list of dicts:
          {"pc_number": int, "total_pesos": int, "total_sessions": int, "total_minutes": int}
        """
        from datetime import timedelta
        day_start = utc_date.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)

        result = []
        for pc in self._db.query(PC).order_by(PC.pc_number).all():   # removed PCs had sales too
            tx_rows = self._db.query(CoinTransaction).filter(
                CoinTransaction.pc_id == pc.id,
                CoinTransaction.created_at >= day_start,
                CoinTransaction.created_at < day_end,
                NOT_VOIDED, CoinTransaction.amount_php > 0,
            ).all()

            total_pesos = sum(r.amount_php for r in tx_rows)
            total_minutes = sum(r.seconds_added for r in tx_rows) // 60

            total_sessions = self._db.query(func.count(Session.id)).filter(
                Session.pc_id == pc.id,
                Session.started_at >= day_start,
                Session.started_at < day_end,
            ).scalar() or 0
            if pc.deleted_at and not tx_rows and not total_sessions:
                continue

            result.append({
                "pc_number": pc.pc_number,
                "total_pesos": int(total_pesos),
                "total_sessions": int(total_sessions),
                "total_minutes": int(total_minutes),
            })
        return result

    def expire_sessions(self):
        """Called periodically to expire sessions whose time has run out."""
        sessions = (
            self._db.query(Session)
            .filter(Session.is_active == True)
            .all()
        )
        for s in sessions:
            if self.remaining_seconds(s) == 0:
                s.is_active = False
                s.ended_at = datetime.utcnow()
                pc = s.pc
                if pc:
                    pc.is_locked = True
                    self._log(
                        "INFO", "session",
                        f"Session expired for PC {pc.pc_number:02d}"
                    )
        self._db.commit()

    # ── Logging ───────────────────────────────────────────────────

    def _log(self, level: str, source: str, message: str):
        entry = SystemLog(level=level, source=source, message=message)
        self._db.add(entry)
        logger.log(
            logging.getLevelName(level),
            "[%s] %s", source, message
        )
