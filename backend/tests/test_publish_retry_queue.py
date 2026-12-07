"""Publication retry queue: enqueue, scheduled drain with backoff, claims,
abandonment, plus live-run tracking for synchronous review/start.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.agents.publishing import linkedin_publisher, retry_manager
from app.agents.publishing import retry_queue as rq
from app.agents.publishing.exceptions import PermanentPublishError, RetryablePublishError
from app.agents.publishing.publisher_agent import PublisherAgent
from app.agents.source_collection import scheduler as sched_module
from app.core.config import settings
from app.models.publication_record import PublicationRecord
from app.models.retry_queue import RetryQueueEntry
from app.workflows.graph import build_newsletter_graph
from app.workflows.nodes import NODE_LOGIC
from app.workflows.service import WorkflowConflictError, WorkflowService
from app.workflows.state import Nodes


async def _no_sleep(_s):
    return None


@pytest.fixture
def linkedin(monkeypatch):
    """Controllable LinkedIn post publisher: 'retryable' | 'permanent' | 'ok'."""
    state = {"mode": "retryable", "calls": 0}
    original = linkedin_publisher.publish_post

    async def fake(package):
        state["calls"] += 1
        if state["mode"] == "retryable":
            raise RetryablePublishError("LinkedIn 503")
        if state["mode"] == "permanent":
            raise PermanentPublishError("LinkedIn authentication failed")
        return await original(package)

    monkeypatch.setattr(retry_manager.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(linkedin_publisher, "publish_post", fake)
    return state


async def _partial_publish(workflow_service) -> dict:
    """Run → approve with LinkedIn failing transiently → partial publish."""
    wf_id = (await workflow_service.start_newsletter_workflow())["workflow_run_id"]
    status = await workflow_service.submit_review(wf_id, "approved", [])
    assert status["publish_status"] == "partial"
    return status


async def _entries(session_factory) -> list[RetryQueueEntry]:
    async with session_factory() as s:
        return list((await s.execute(select(RetryQueueEntry))).scalars().all())


async def _make_due(session_factory) -> None:
    async with session_factory() as s:
        for e in (await s.execute(select(RetryQueueEntry))).scalars():
            if e.next_attempt_at is not None:
                e.next_attempt_at = rq.utcnow() - timedelta(seconds=1)
        await s.commit()


# --------------------------------------------------------------------------- #
def test_backoff_schedule(monkeypatch) -> None:
    monkeypatch.setattr(settings, "PUBLISH_RETRY_QUEUE_BASE_DELAY_SECONDS", 300)
    monkeypatch.setattr(settings, "PUBLISH_RETRY_QUEUE_MAX_DELAY_SECONDS", 3600)
    assert [rq.next_delay(a).total_seconds() for a in range(5)] == [300, 600, 1200, 2400, 3600]


async def test_failure_enqueues_one_entry_with_backoff(workflow_service, session_factory, linkedin) -> None:
    status = await _partial_publish(workflow_service)

    entries = await _entries(session_factory)
    assert len(entries) == 1
    e = entries[0]
    assert (e.channel, e.status, e.attempt) == ("linkedin", "pending", 0)
    assert e.max_retries == settings.PUBLISH_RETRY_QUEUE_MAX_ATTEMPTS
    assert rq.as_utc(e.next_attempt_at) > rq.utcnow()  # not retried immediately

    li = next(p for p in status["publications"] if p["channel"] == "linkedin")
    assert li["status"] == "retrying"
    assert li["retry"]["status"] == "pending" and li["retry"]["next_attempt_at"]


async def test_drain_respects_schedule_and_never_duplicates(workflow_service, session_factory, linkedin) -> None:
    await _partial_publish(workflow_service)
    drainer = rq.RetryQueueDrainer(session_factory)

    # Not due yet → nothing happens.
    assert (await drainer.drain())["processed"] == 0
    calls_before = linkedin["calls"]

    # Due, still failing → rescheduled with a longer backoff; still ONE entry.
    await _make_due(session_factory)
    summary = await drainer.drain()
    assert summary["processed"] == 1 and summary["rescheduled"] == 1
    assert linkedin["calls"] > calls_before
    entries = await _entries(session_factory)
    assert len(entries) == 1
    e = entries[0]
    assert (e.status, e.attempt) == ("pending", 1)
    wait = rq.as_utc(e.next_attempt_at) - rq.utcnow()
    assert timedelta(seconds=settings.PUBLISH_RETRY_QUEUE_BASE_DELAY_SECONDS) < wait <= rq.next_delay(1)


async def test_drain_recovers_when_channel_comes_back(workflow_service, session_factory, linkedin) -> None:
    status = await _partial_publish(workflow_service)
    linkedin["mode"] = "ok"
    await _make_due(session_factory)

    summary = await rq.RetryQueueDrainer(session_factory).drain()
    assert summary == {"processed": 1, "recovered": 1, "rescheduled": 0, "abandoned": 0, "skipped": 0}
    assert (await _entries(session_factory))[0].status == "done"

    final = await workflow_service.get_status(status["workflow_run_id"])
    li = next(p for p in final["publications"] if p["channel"] == "linkedin")
    assert li["status"] == "published" and li["retry"] is None


async def test_gives_up_after_max_attempts(workflow_service, session_factory, linkedin, monkeypatch) -> None:
    monkeypatch.setattr(settings, "PUBLISH_RETRY_QUEUE_MAX_ATTEMPTS", 2)
    await _partial_publish(workflow_service)
    drainer = rq.RetryQueueDrainer(session_factory)

    assert (await drainer.drain(force=True))["rescheduled"] == 1
    assert (await drainer.drain(force=True))["abandoned"] == 1
    assert (await drainer.drain(force=True))["processed"] == 0  # nothing left to do

    e = (await _entries(session_factory))[0]
    assert (e.status, e.attempt, e.next_attempt_at) == ("abandoned", 2, None)
    async with session_factory() as s:
        rec = await s.scalar(select(PublicationRecord).where(PublicationRecord.channel == "linkedin"))
    assert rec.publish_state == "failed"
    assert rec.error_message.startswith("Gave up after 2 queued attempts")


async def test_permanent_error_abandons_immediately(workflow_service, session_factory, linkedin) -> None:
    await _partial_publish(workflow_service)
    linkedin["mode"] = "permanent"

    summary = await rq.RetryQueueDrainer(session_factory).drain(force=True)
    assert summary["abandoned"] == 1
    e = (await _entries(session_factory))[0]
    assert e.status == "abandoned" and "authentication" in e.last_error


async def test_concurrent_drains_retry_each_entry_once(workflow_service, session_factory, linkedin) -> None:
    await _partial_publish(workflow_service)
    linkedin["mode"] = "ok"
    calls_before = linkedin["calls"]

    drainer_a, drainer_b = rq.RetryQueueDrainer(session_factory), rq.RetryQueueDrainer(session_factory)
    a, b = await asyncio.gather(drainer_a.drain(force=True), drainer_b.drain(force=True))
    assert a["recovered"] + b["recovered"] == 1
    assert linkedin["calls"] - calls_before == 1  # exactly one real retry


async def test_expired_claim_is_reclaimed(workflow_service, session_factory, linkedin) -> None:
    await _partial_publish(workflow_service)
    linkedin["mode"] = "ok"
    async with session_factory() as s:  # a drain "crashed" while holding the claim
        e = (await s.execute(select(RetryQueueEntry))).scalar_one()
        e.status = "processing"
        e.next_attempt_at = rq.utcnow() + timedelta(minutes=10)
        await s.commit()

    drainer = rq.RetryQueueDrainer(session_factory)
    assert (await drainer.drain(force=True))["processed"] == 0  # lease still held
    await _make_due(session_factory)  # lease expires
    assert (await drainer.drain())["recovered"] == 1


async def test_manual_retry_success_resolves_queue(workflow_service, session_factory, linkedin) -> None:
    await _partial_publish(workflow_service)
    linkedin["mode"] = "ok"
    async with session_factory() as s:
        rec_id = await s.scalar(select(PublicationRecord.id).where(PublicationRecord.channel == "linkedin"))

    out = await PublisherAgent(session_factory).retry_publication(str(rec_id))
    assert out["result"]["status"] == "published"
    assert (await _entries(session_factory))[0].status == "done"
    assert await rq.RetryQueueDrainer(session_factory).refresh_gauge() == 0


async def test_list_entries(workflow_service, session_factory, linkedin) -> None:
    await _partial_publish(workflow_service)
    drainer = rq.RetryQueueDrainer(session_factory)
    rows = await drainer.list_entries(["pending"])
    assert len(rows) == 1 and rows[0]["channel"] == "linkedin" and rows[0]["next_attempt_at"]
    assert await drainer.list_entries(["abandoned"]) == []


async def test_scheduler_job_swallows_errors(monkeypatch) -> None:
    async def boom(self, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(rq.RetryQueueDrainer, "drain", boom)
    await sched_module.run_publish_retry_drain()  # must not raise


async def test_scheduler_weekly_job_starts_in_background(monkeypatch) -> None:
    started = {}

    class FakeService:
        async def start_newsletter_workflow_background(self):
            started["bg"] = True
            return {"workflow_run_id": "x"}

    import app.workflows.service as service_module

    monkeypatch.setattr(service_module, "get_workflow_service", lambda: FakeService())
    await sched_module.run_weekly_newsletter()
    assert started == {"bg": True}


# --------------------------------------------------------------------------- #
# A synchronous review/start is tracked as a live run (not "interrupted")
# --------------------------------------------------------------------------- #
async def test_sync_review_is_tracked_as_running(session_factory) -> None:
    from langgraph.checkpoint.memory import MemorySaver

    gate, reached = asyncio.Event(), asyncio.Event()

    async def slow_publisher(state):
        reached.set()
        await gate.wait()
        return {"publish_status": "published"}

    logic = dict(NODE_LOGIC)
    logic[Nodes.PUBLISHER] = slow_publisher
    svc = WorkflowService(build_newsletter_graph(MemorySaver(), logic), session_factory)
    wf_id = (await svc.start_newsletter_workflow())["workflow_run_id"]

    review = asyncio.create_task(svc.submit_review(wf_id, "approved", []))
    await asyncio.wait_for(reached.wait(), 10)
    try:
        assert (await svc.get_status(wf_id))["run_state"] == "running"
        with pytest.raises(WorkflowConflictError):
            await svc.resume_interrupted(wf_id)
        with pytest.raises(WorkflowConflictError):
            await svc.submit_review(wf_id, "approved", [])
    finally:
        gate.set()
    done = await review
    assert done["run_state"] == "completed"


async def test_retry_queue_has_single_open_entry_per_record(workflow_service, session_factory, linkedin) -> None:
    await _partial_publish(workflow_service)
    async with session_factory() as s:
        rec_id = await s.scalar(select(PublicationRecord.id).where(PublicationRecord.channel == "linkedin"))
    agent = PublisherAgent(session_factory)
    for _ in range(3):  # repeated manual retries while LinkedIn is still down
        await agent.retry_publication(str(rec_id))
    async with session_factory() as s:
        open_count = await s.scalar(
            select(func.count()).select_from(RetryQueueEntry).where(RetryQueueEntry.status.in_(rq.OPEN_STATES))
        )
    assert open_count == 1
