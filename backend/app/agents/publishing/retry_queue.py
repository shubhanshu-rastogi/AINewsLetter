"""Publication retry queue: enqueue transient failures, drain them with backoff.

Lifecycle of a ``retry_queue`` entry (one *open* entry per publication record):

    pending ──claim──▶ processing ──published──▶ done
       ▲                    │
       └──transient fail────┤ (attempt += 1, next_attempt_at = now + backoff)
                            └──permanent fail / attempts exhausted──▶ abandoned

* ``attempt`` counts queued retry attempts (not the in-call retries done by
  ``run_with_retry``); ``next_attempt_at`` is when it is next due.
* A drain *claims* an entry with a conditional UPDATE (``pending → processing``)
  so two drains — overlapping jobs, the manual "retry now" endpoint, or several
  replicas — never retry the same entry twice. A claim is a lease: if the
  process dies mid-retry, the entry becomes claimable again after
  ``PUBLISH_RETRY_LEASE_SECONDS``.
* Publishing is idempotent per channel, so even a retry of an already
  published channel is a harmless no-op.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.publishing.exceptions import PermanentPublishError
from app.core.config import settings
from app.core.logging import get_logger
from app.core.metrics import PUBLISH_RETRY_OUTCOMES, PUBLISH_RETRY_QUEUE_OPEN
from app.models.enums import PublicationStatus, PublishState
from app.models.publication_record import PublicationRecord
from app.models.retry_queue import RetryQueueEntry

logger = get_logger("publishing.retry_queue")

PENDING, PROCESSING, DONE, ABANDONED = "pending", "processing", "done", "abandoned"
OPEN_STATES = (PENDING, PROCESSING)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; treat them as UTC."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def next_delay(attempt: int) -> timedelta:
    """Backoff before queued attempt ``attempt + 1``: base * 2**attempt, capped."""
    base = settings.PUBLISH_RETRY_QUEUE_BASE_DELAY_SECONDS
    seconds = min(base * (2 ** max(attempt, 0)), settings.PUBLISH_RETRY_QUEUE_MAX_DELAY_SECONDS)
    return timedelta(seconds=seconds)


async def open_entry(session: AsyncSession, record_id: uuid.UUID) -> RetryQueueEntry | None:
    return await session.scalar(
        select(RetryQueueEntry)
        .where(RetryQueueEntry.publication_record_id == record_id, RetryQueueEntry.status.in_(OPEN_STATES))
        .order_by(RetryQueueEntry.created_at.desc())
        .limit(1)
    )


async def enqueue_or_update(session: AsyncSession, record: PublicationRecord, error: str) -> RetryQueueEntry:
    """Queue a retry for ``record`` — or refresh the already-open entry.

    Never creates a second open entry for the same record (a failed retry
    must not grow the queue).
    """
    entry = await open_entry(session, record.id)
    if entry is not None:
        entry.last_error = error
        return entry
    entry = RetryQueueEntry(
        publication_record_id=record.id,
        newsletter_id=record.newsletter_id,
        channel=record.channel.value if record.channel else "",
        attempt=0,
        max_retries=settings.PUBLISH_RETRY_QUEUE_MAX_ATTEMPTS,
        next_attempt_at=utcnow() + next_delay(0),
        status=PENDING,
        last_error=error,
    )
    session.add(entry)
    logger.info("retry_enqueued", channel=entry.channel, next_attempt_at=entry.next_attempt_at.isoformat())
    return entry


async def close_open_entries(session: AsyncSession, record_id: uuid.UUID, status: str, error: str | None = None) -> int:
    """Mark the record's open entries ``done`` / ``abandoned`` (e.g. after a manual retry)."""
    values: dict[str, Any] = {"status": status, "next_attempt_at": None}
    if error is not None:
        values["last_error"] = error
    result = await session.execute(
        update(RetryQueueEntry)
        .where(RetryQueueEntry.publication_record_id == record_id, RetryQueueEntry.status.in_(OPEN_STATES))
        .values(**values)
    )
    return result.rowcount or 0


def entry_view(entry: RetryQueueEntry) -> dict[str, Any]:
    nxt = as_utc(entry.next_attempt_at)
    return {
        "id": str(entry.id),
        "publication_record_id": str(entry.publication_record_id),
        "newsletter_id": str(entry.newsletter_id),
        "channel": entry.channel,
        "status": entry.status,
        "attempt": entry.attempt,
        "max_retries": entry.max_retries,
        "next_attempt_at": nxt.isoformat() if nxt and entry.status == PENDING else None,
        "last_error": entry.last_error,
        "created_at": as_utc(entry.created_at).isoformat() if entry.created_at else None,
        "updated_at": as_utc(entry.updated_at).isoformat() if entry.updated_at else None,
    }


class RetryQueueDrainer:
    """Retries due queue entries through the publisher agent."""

    def __init__(self, session_factory: Callable[[], AsyncSession]) -> None:
        self.session_factory = session_factory

    async def _due_ids(self, *, force: bool, limit: int) -> list[uuid.UUID]:
        now = utcnow()
        due = or_(RetryQueueEntry.next_attempt_at.is_(None), RetryQueueEntry.next_attempt_at <= now)
        claimable_pending = RetryQueueEntry.status == PENDING
        if not force:
            claimable_pending = claimable_pending & due
        # Expired leases: a drain that crashed while holding the claim.
        expired_lease = (RetryQueueEntry.status == PROCESSING) & due
        async with self.session_factory() as session:
            rows = await session.execute(
                select(RetryQueueEntry.id)
                .where(or_(claimable_pending, expired_lease))
                .order_by(RetryQueueEntry.next_attempt_at.asc().nulls_first(), RetryQueueEntry.created_at.asc())
                .limit(limit)
            )
            return [r[0] for r in rows]

    async def _claim(self, entry_id: uuid.UUID, *, force: bool) -> bool:
        """Atomically take ownership of an entry (``pending``/expired → ``processing``)."""
        now = utcnow()
        due = or_(RetryQueueEntry.next_attempt_at.is_(None), RetryQueueEntry.next_attempt_at <= now)
        claimable = (RetryQueueEntry.status == PENDING) if force else ((RetryQueueEntry.status == PENDING) & due)
        claimable = or_(claimable, (RetryQueueEntry.status == PROCESSING) & due)
        lease = now + timedelta(seconds=settings.PUBLISH_RETRY_LEASE_SECONDS)
        async with self.session_factory() as session:
            result = await session.execute(
                update(RetryQueueEntry)
                .where(RetryQueueEntry.id == entry_id, claimable)
                .values(status=PROCESSING, next_attempt_at=lease)
            )
            await session.commit()
            return (result.rowcount or 0) == 1

    async def _retry(self, entry_id: uuid.UUID) -> tuple[str, str | None]:
        """Run one retry. Returns (outcome, error): published | retrying | failed."""
        from app.agents.publishing.publisher_agent import PublisherAgent

        async with self.session_factory() as session:
            entry = await session.get(RetryQueueEntry, entry_id)
            record_id = str(entry.publication_record_id) if entry else None
        if record_id is None:
            return "failed", "queue entry disappeared"
        try:
            out = await PublisherAgent(self.session_factory).retry_publication(record_id)
        except PermanentPublishError as exc:  # not approved / record gone / invalid package
            return "failed", str(exc)
        except Exception as exc:  # noqa: BLE001 - DB hiccup etc.: try again later
            return "retrying", str(exc)
        result = out.get("result") or {}
        status = result.get("status")
        if status == "published":
            return "published", None
        return ("retrying" if status == "retrying" else "failed"), result.get("error")

    async def _settle(self, entry_id: uuid.UUID, outcome: str, error: str | None) -> str:
        """Persist the attempt's outcome on the entry (and the record if abandoned)."""
        async with self.session_factory() as session:
            entry = await session.get(RetryQueueEntry, entry_id)
            if entry is None:
                return outcome
            if outcome == "published":
                entry.status, entry.next_attempt_at = DONE, None
                final = DONE
            else:
                entry.attempt += 1
                if error:
                    entry.last_error = error
                exhausted = entry.attempt >= entry.max_retries
                if outcome == "failed" or exhausted:
                    entry.status, entry.next_attempt_at = ABANDONED, None
                    final = ABANDONED
                    record = await session.get(PublicationRecord, entry.publication_record_id)
                    if record is not None and record.publish_state != PublishState.PUBLISHED.value:
                        record.publication_status = PublicationStatus.FAILED
                        record.publish_state = PublishState.FAILED.value
                        why = "permanent error" if outcome == "failed" else f"{entry.attempt} queued attempts"
                        record.error_message = f"Gave up after {why}: {entry.last_error or 'unknown error'}"
                else:
                    entry.status = PENDING
                    entry.next_attempt_at = utcnow() + next_delay(entry.attempt)
                    final = PENDING
            await session.commit()
            logger.info(
                "retry_attempt_settled",
                channel=entry.channel,
                outcome=final,
                attempt=entry.attempt,
                next_attempt_at=entry.next_attempt_at.isoformat() if entry.next_attempt_at else None,
            )
            return final

    async def drain(self, *, force: bool = False, limit: int | None = None) -> dict[str, int]:
        """Retry every due entry once.

        ``force=True`` ignores the backoff schedule (manual "retry now"); the
        attempt still counts toward ``max_retries``.
        """
        limit = limit or settings.PUBLISH_RETRY_DRAIN_BATCH
        summary = {"processed": 0, "recovered": 0, "rescheduled": 0, "abandoned": 0, "skipped": 0}
        for entry_id in await self._due_ids(force=force, limit=limit):
            if not await self._claim(entry_id, force=force):
                summary["skipped"] += 1  # another drain got it first
                continue
            outcome, error = await self._retry(entry_id)
            final = await self._settle(entry_id, outcome, error)
            summary["processed"] += 1
            key = {DONE: "recovered", PENDING: "rescheduled", ABANDONED: "abandoned"}[final]
            summary[key] += 1
            PUBLISH_RETRY_OUTCOMES.labels(outcome=key).inc()
        await self.refresh_gauge()
        if summary["processed"] or summary["skipped"]:
            logger.info("retry_queue_drained", **summary)
        return summary

    async def refresh_gauge(self) -> int:
        async with self.session_factory() as session:
            count = await session.scalar(
                select(func.count()).select_from(RetryQueueEntry).where(RetryQueueEntry.status.in_(OPEN_STATES))
            )
        PUBLISH_RETRY_QUEUE_OPEN.set(count or 0)
        return count or 0

    async def list_entries(self, statuses: list[str] | None = None, limit: int = 100) -> list[dict[str, Any]]:
        async with self.session_factory() as session:
            stmt = select(RetryQueueEntry).order_by(RetryQueueEntry.updated_at.desc()).limit(limit)
            if statuses:
                stmt = stmt.where(RetryQueueEntry.status.in_(statuses))
            entries = (await session.execute(stmt)).scalars().all()
            return [entry_view(e) for e in entries]
