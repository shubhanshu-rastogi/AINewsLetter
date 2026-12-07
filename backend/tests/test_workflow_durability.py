"""Durable checkpointing: paused/interrupted runs survive a process restart,
interrupted runs resume, publishing is idempotent, and published URLs surface.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.agents.publishing import beehiiv_publisher, linkedin_publisher
from app.core.config import settings
from app.models.enums import ExecutionStatus
from app.models.publication_record import PublicationRecord
from app.models.workflow_run import WorkflowRun
from app.services.workflow_recovery import WorkflowRecoveryService
from app.workflows import checkpointer as cp
from app.workflows.graph import build_newsletter_graph
from app.workflows.nodes import NODE_LOGIC
from app.workflows.service import WorkflowConflictError, WorkflowService
from app.workflows.state import Nodes


# --------------------------------------------------------------------------- #
# Checkpointer selection
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("mode", "url", "expected"),
    [
        ("auto", "postgresql+asyncpg://u:p@h:5432/db", "postgres"),
        ("auto", "sqlite+aiosqlite:///./dev.db", "sqlite"),
        ("auto", "sqlite+aiosqlite://", "memory"),
        ("auto", "sqlite+aiosqlite:///:memory:", "memory"),
        ("memory", "postgresql+asyncpg://u:p@h/db", "memory"),
        ("SQLite", "postgresql+asyncpg://u:p@h/db", "sqlite"),
    ],
)
def test_resolve_mode(mode: str, url: str, expected: str) -> None:
    assert cp.resolve_mode(mode, url) == expected


def test_resolve_mode_rejects_unknown() -> None:
    with pytest.raises(ValueError):
        cp.resolve_mode("redis", "sqlite+aiosqlite://")


def test_postgres_conninfo_strips_async_driver() -> None:
    assert cp.postgres_conninfo("postgresql+asyncpg://u:p%40ss@db:5432/news") == "postgresql://u:p%40ss@db:5432/news"


async def test_open_sqlite_checkpointer_is_durable(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "WORKFLOW_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp" / "ckpt.sqlite"))
    handle = await cp.open_checkpointer("sqlite")
    try:
        assert handle.kind == "sqlite" and handle.durable
        assert (tmp_path / "cp" / "ckpt.sqlite").exists()
    finally:
        await handle.close()


async def test_auto_falls_back_to_memory_when_store_unavailable(monkeypatch) -> None:
    async def boom() -> cp.CheckpointerHandle:
        raise OSError("connection refused")

    monkeypatch.setattr(cp, "_open_postgres", boom)
    monkeypatch.setattr(settings, "DATABASE_URL_OVERRIDE", "postgresql+asyncpg://u:p@nowhere:1/db")
    handle = await cp.open_checkpointer("auto")
    assert handle.kind == "memory" and not handle.durable

    with pytest.raises(OSError):  # explicit mode fails fast instead
        await cp.open_checkpointer("postgres")


# --------------------------------------------------------------------------- #
# Restart survival (SQLite-file checkpointer standing in for Postgres)
# --------------------------------------------------------------------------- #
async def _sqlite_service(path, session_factory, node_logic=None) -> tuple[WorkflowService, cp.CheckpointerHandle]:
    settings.WORKFLOW_CHECKPOINT_SQLITE_PATH = str(path)
    handle = await cp.open_checkpointer("sqlite")
    graph = build_newsletter_graph(checkpointer=handle.saver, node_logic=node_logic)
    return WorkflowService(graph, session_factory, handle.kind), handle


async def test_paused_run_survives_restart_and_can_be_approved(tmp_path, session_factory, monkeypatch) -> None:
    monkeypatch.setattr(settings, "WORKFLOW_CHECKPOINT_SQLITE_PATH", settings.WORKFLOW_CHECKPOINT_SQLITE_PATH)
    path = tmp_path / "ckpt.sqlite"

    # "Process 1": run to the human-review pause, then shut down.
    svc1, h1 = await _sqlite_service(path, session_factory)
    wf_id = (await svc1.start_newsletter_workflow())["workflow_run_id"]
    await svc1.shutdown()
    await h1.close()

    # "Process 2": a fresh graph + checkpointer connection on the same store.
    svc2, h2 = await _sqlite_service(path, session_factory)
    try:
        status = await svc2.get_status(wf_id)
        assert status["run_state"] == "awaiting_review"
        assert status["checkpointer"] == "sqlite"
        runs = await svc2.list_runs()
        assert next(r for r in runs if r["workflow_run_id"] == wf_id)["run_state"] == "awaiting_review"

        done = await svc2.submit_review(wf_id, "approved", [])
        assert done["run_state"] == "completed"
        assert done["publish_status"] == "published"
        channels = {p["channel"] for p in done["publications"]}
        assert channels == {"beehiiv", "linkedin", "email"}
        assert all(p["simulated"] and p["url"] is None for p in done["publications"] if p["channel"] != "email")
    finally:
        await h2.close()


async def test_interrupted_run_is_detected_and_resumed(tmp_path, session_factory, monkeypatch) -> None:
    monkeypatch.setattr(settings, "WORKFLOW_CHECKPOINT_SQLITE_PATH", settings.WORKFLOW_CHECKPOINT_SQLITE_PATH)
    path = tmp_path / "ckpt.sqlite"
    reached = asyncio.Event()

    async def hang(_state):  # the process "dies" while fact-checking
        reached.set()
        await asyncio.Event().wait()
        return {}

    logic = dict(NODE_LOGIC)
    logic[Nodes.FACT_CHECK] = hang

    svc1, h1 = await _sqlite_service(path, session_factory, node_logic=logic)
    wf_id = (await svc1.start_newsletter_workflow_background())["workflow_run_id"]
    await asyncio.wait_for(reached.wait(), timeout=10)
    assert (await svc1.get_status(wf_id))["run_state"] == "running"
    await svc1.shutdown()  # cancels the in-flight task (simulated crash/restart)
    await h1.close()

    svc2, h2 = await _sqlite_service(path, session_factory)  # normal logic again
    try:
        status = await svc2.get_status(wf_id)
        assert status["run_state"] == "interrupted"
        assert status["next"] == [Nodes.FACT_CHECK]
        assert status["current_stage"] == "Interrupted at: Fact-checking"
        assert next(s for s in status["stages"] if s["key"] == Nodes.FACT_CHECK)["state"] == "interrupted"
        assert next(s for s in status["stages"] if s["key"] == Nodes.CATEGORIZATION)["state"] == "done"

        # Review is not allowed for an interrupted run.
        with pytest.raises(WorkflowConflictError):
            await svc2.submit_review(wf_id, "approved", [])

        resumed = await svc2.resume_interrupted(wf_id)
        assert resumed["run_state"] == "running"
        with pytest.raises(WorkflowConflictError):  # no double resume
            await svc2.resume_interrupted(wf_id)

        await asyncio.wait_for(svc2._tasks[wf_id], timeout=30)  # noqa: SLF001
        status = await svc2.get_status(wf_id)
        assert status["run_state"] == "awaiting_review"

        with pytest.raises(WorkflowConflictError):  # paused runs are reviewed, not resumed
            await svc2.resume_interrupted(wf_id)
        assert await svc2.resume_interrupted("00000000-0000-0000-0000-000000000000") is None
    finally:
        await h2.close()


# --------------------------------------------------------------------------- #
# Publishing: idempotency + public URLs
# --------------------------------------------------------------------------- #
async def test_publish_captures_real_urls_and_is_idempotent(workflow_service, session_factory, monkeypatch) -> None:
    calls = {"beehiiv": 0, "linkedin": 0}

    async def fake_beehiiv(payload):
        calls["beehiiv"] += 1
        return {"id": "post_abc", "web_url": "https://aiqe.beehiiv.com/p/issue-1"}

    async def fake_linkedin(endpoint, payload):
        calls["linkedin"] += 1
        return "urn:li:share:7001" if endpoint == "ugcPosts" else "urn:li:digitalmediaAsset:9"

    monkeypatch.setattr(beehiiv_publisher, "_beehiiv_request", fake_beehiiv)
    monkeypatch.setattr(linkedin_publisher, "_linkedin_request", fake_linkedin)
    monkeypatch.setattr(settings, "ENABLE_REAL_PUBLISHING", True)
    monkeypatch.setattr(settings, "BEEHIIV_API_KEY", "key")
    monkeypatch.setattr(settings, "LINKEDIN_CLIENT_SECRET", "tok")

    wf_id = (await workflow_service.start_newsletter_workflow())["workflow_run_id"]
    status = await workflow_service.submit_review(wf_id, "approved", [])
    pubs = {p["channel"]: p for p in status["publications"]}
    assert pubs["beehiiv"]["url"] == "https://aiqe.beehiiv.com/p/issue-1"
    assert pubs["beehiiv"]["external_id"] == "post_abc" and not pubs["beehiiv"]["simulated"]
    assert pubs["linkedin"]["url"] == "https://www.linkedin.com/feed/update/urn:li:share:7001/"
    assert pubs["email"]["url"] is None

    runs = await workflow_service.list_runs()
    listed = {p["channel"]: p for p in next(r for r in runs if r["workflow_run_id"] == wf_id)["publications"]}
    assert listed["beehiiv"]["url"] == "https://aiqe.beehiiv.com/p/issue-1"

    # Publishing the same issue again (resume / retry) must not re-post.
    from app.agents.publishing.publisher_agent import PublisherAgent

    before = dict(calls)
    again = await PublisherAgent(session_factory).publish_newsletter(status["newsletter_id"])
    assert calls == before
    assert all(r.get("skipped") for r in again["channels"].values())
    assert again["overall"] == "published"


def test_linkedin_post_url() -> None:
    assert linkedin_publisher.post_url("urn:li:ugcPost:1") == "https://www.linkedin.com/feed/update/urn:li:ugcPost:1/"
    assert linkedin_publisher.post_url("li-ugcPosts") is None
    assert linkedin_publisher.post_url(None) is None


# --------------------------------------------------------------------------- #
# Recovery must not fail runs that are simply waiting for a reviewer
# --------------------------------------------------------------------------- #
async def test_recovery_skips_runs_awaiting_review(workflow_service, session_factory) -> None:
    wf_id = (await workflow_service.start_newsletter_workflow())["workflow_run_id"]
    old = datetime.now(timezone.utc) - timedelta(hours=5)
    async with session_factory() as s:
        run = await s.get(WorkflowRun, uuid.UUID(wf_id))
        run.started_at = old
        await s.commit()

    assert await WorkflowRecoveryService(session_factory).recover_stuck_workflows() == 0
    async with session_factory() as s:
        status = await s.scalar(select(WorkflowRun.workflow_status).where(WorkflowRun.id == run.id))
        assert status == ExecutionStatus.RUNNING
        assert await s.scalar(select(PublicationRecord.id)) is None


async def test_partial_publish_can_be_retried_without_reposting(workflow_service, session_factory, monkeypatch) -> None:
    from app.agents.publishing import retry_manager
    from app.agents.publishing.exceptions import RetryablePublishError
    from app.agents.publishing.publisher_agent import PublisherAgent

    async def _no_sleep(_s):
        return None

    async def linkedin_down(package):
        raise RetryablePublishError("LinkedIn down")

    monkeypatch.setattr(retry_manager.asyncio, "sleep", _no_sleep)
    original_post = linkedin_publisher.publish_post
    monkeypatch.setattr(linkedin_publisher, "publish_post", linkedin_down)

    wf_id = (await workflow_service.start_newsletter_workflow())["workflow_run_id"]
    status = await workflow_service.submit_review(wf_id, "approved", [])
    assert status["publish_status"] == "partial"
    pubs = {p["channel"]: p for p in status["publications"]}
    assert pubs["linkedin"]["status"] == "retrying" and pubs["linkedin"]["error"]
    beehiiv_id = pubs["beehiiv"]["external_id"]

    # LinkedIn recovers; retrying the failed channel works even though the
    # newsletter is already marked PUBLISHED, and Beehiiv is not re-posted.
    monkeypatch.setattr(linkedin_publisher, "publish_post", original_post)
    async with session_factory() as s:
        li_id = await s.scalar(select(PublicationRecord.id).where(PublicationRecord.channel == "linkedin"))
    out = await PublisherAgent(session_factory).retry_publication(str(li_id))
    assert out["result"]["status"] == "published"

    final = {p["channel"]: p for p in (await workflow_service.get_status(wf_id))["publications"]}
    assert final["linkedin"]["status"] == "published"
    assert final["beehiiv"]["external_id"] == beehiiv_id
