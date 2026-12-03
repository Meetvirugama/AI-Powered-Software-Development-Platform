"""Postgres SKIP LOCKED / SQLite-safe lease queue for background investigations (§18.2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import random
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.bug_investigation import BugInvestigation

logger = logging.getLogger(__name__)

_WAKE_LIST_KEY = "inv:wake"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def compute_retry_backoff_seconds(attempts: int) -> float:
    """Exponential backoff min(2^attempts * 15s, 15min) with ±20% jitter."""
    base = min(float((2 ** max(1, attempts)) * 15), 900.0)
    jitter = random.uniform(0.8, 1.2)
    return round(base * jitter, 2)


def claim_next(session: Session, worker_id: str, lease_s: int = 120) -> BugInvestigation | None:
    """Atomically claim the next ready or expired-lease investigation."""
    now = utcnow()
    stmt = (
        select(BugInvestigation)
        .where(
            or_(
                and_(
                    BugInvestigation.status.in_(("QUEUED", "RETRY")),
                    BugInvestigation.available_at <= now,
                ),
                and_(
                    BugInvestigation.status == "RUNNING",
                    BugInvestigation.lease_expires_at < now,
                ),
                and_(
                    BugInvestigation.status == "CANCEL_REQUESTED",
                    BugInvestigation.lease_expires_at < now,
                ),
            )
        )
        .order_by(BugInvestigation.available_at.asc(), BugInvestigation.created_at.asc())
        .limit(1)
    )
    bind = session.get_bind()
    if bind is not None and getattr(getattr(bind, "dialect", None), "name", "") == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)

    inv = session.execute(stmt).scalar_one_or_none()
    if inv is None:
        return None

    if inv.status == "CANCEL_REQUESTED":
        inv.status = "CANCELLED"
        inv.finished_at = now
        session.commit()
        return None

    if inv.attempts >= inv.max_attempts:
        inv.status = "DEAD_LETTER"
        inv.error_message = inv.error_message or "Max attempts exceeded (worker lease expired)."
        inv.finished_at = now
        session.commit()
        return None

    inv.status = "RUNNING"
    inv.lease_owner = worker_id
    inv.lease_expires_at = now + timedelta(seconds=max(10, lease_s))
    inv.attempts = int(inv.attempts or 0) + 1
    inv.started_at = inv.started_at or now
    session.commit()
    session.refresh(inv)
    return inv


def heartbeat(session: Session, inv_id: UUID, worker_id: str, lease_s: int = 120) -> bool:
    """Extend active lease only if this worker still owns it."""
    now = utcnow()
    rows = session.execute(
        update(BugInvestigation)
        .where(
            BugInvestigation.id == inv_id,
            BugInvestigation.lease_owner == worker_id,
            BugInvestigation.status.in_(("RUNNING", "CANCEL_REQUESTED")),
        )
        .values(lease_expires_at=now + timedelta(seconds=max(10, lease_s)))
    ).rowcount
    session.commit()
    return int(rows or 0) == 1


def schedule_retry(
    session: Session,
    inv_id: UUID,
    *,
    error_message: str,
) -> str:
    """Reschedule with exponential backoff or move to DEAD_LETTER once max_attempts reached."""
    inv = session.get(BugInvestigation, inv_id)
    if inv is None:
        return "MISSING"
    now = utcnow()
    inv.lease_owner = None
    inv.lease_expires_at = None
    inv.error_message = error_message[:1000]
    if int(inv.attempts or 0) >= int(inv.max_attempts or 4):
        inv.status = "DEAD_LETTER"
        inv.finished_at = now
    else:
        delay = compute_retry_backoff_seconds(int(inv.attempts or 1))
        inv.status = "RETRY"
        inv.available_at = now + timedelta(seconds=delay)
    session.commit()
    return str(inv.status)


def wake_workers_nonblocking() -> None:
    """Best-effort Redis `LPUSH` wake-up hint for investigation workers; never raises."""
    settings = get_settings()
    if not getattr(settings, "investigation_wake_via_redis", True):
        return
    try:
        from app.core.redis import get_redis

        redis_cli = get_redis()
        if redis_cli is not None:
            redis_cli.lpush(_WAKE_LIST_KEY, "1")
            redis_cli.ltrim(_WAKE_LIST_KEY, 0, 15)
    except Exception as exc:  # noqa: BLE001
        logger.debug("investigation_wake_skipped", extra={"error": str(exc)})
