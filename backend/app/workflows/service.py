"""Workflow service - orchestrates graph invocation + DB bootstrapping.

Holds a compiled graph (with its checkpointer) and a session factory. The
session factory is published to nodes via a ContextVar around each invocation.

Runs execute in the background so the API can return immediately and the UI can
poll :meth:`WorkflowService.get_status` for live stage progress.

With a durable checkpointer (PostgreSQL / SQLite, see ``checkpointer.py``) the
graph state survives restarts: a run paused at human review can still be
reviewed, and a run cut off mid-pipeline shows as ``interrupted`` and can be
resumed from its last completed stage via :meth:`resume_interrupted`.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select

from app.agents.publishing import retry_queue
from app.core.logging import get_logger
from app.models.enums import ExecutionStatus, NewsletterStatus
from app.models.newsletter import Newsletter
from app.models.publication_record import PublicationRecord
from app.models.retry_queue import RetryQueueEntry
from app.models.workflow_run import WorkflowRun
from app.workflows.checkpointer import CheckpointerHandle, memory_checkpointer, open_checkpointer
from app.workflows.graph import (
    build_newsletter_graph,
    resume_workflow_after_review,
    thread_config,
)
from app.workflows.runtime import (
    SessionFactory,
    reset_session_factory,
    set_session_factory,
)
from app.workflows.state import Approval, Nodes, WorkflowState

logger = get_logger("workflow")


# --------------------------------------------------------------------------- #
# Stage model (drives the UI progress bar / stepper)
# --------------------------------------------------------------------------- #
STAGE_ORDER: list[str] = [
    Nodes.SOURCE_COLLECTION,
    Nodes.RELEVANCE_FILTER,
    Nodes.CATEGORIZATION,
    Nodes.FACT_CHECK,
    Nodes.NEWSLETTER_WRITER,
    Nodes.LINKEDIN_WRITER,
    Nodes.VISUAL_GENERATION,
    Nodes.EDITORIAL_REVIEW,
    Nodes.HUMAN_REVIEW,
    Nodes.PUBLISHER,
    Nodes.COMPLETION,
]
STAGE_LABELS: dict[str, str] = {
    Nodes.SOURCE_COLLECTION: "Collecting sources",
    Nodes.RELEVANCE_FILTER: "Filtering relevance",
    Nodes.CATEGORIZATION: "Categorizing",
    Nodes.FACT_CHECK: "Fact-checking",
    Nodes.NEWSLETTER_WRITER: "Writing newsletter",
    Nodes.LINKEDIN_WRITER: "Writing LinkedIn post",
    Nodes.VISUAL_GENERATION: "Generating visuals",
    Nodes.EDITORIAL_REVIEW: "Editorial review",
    Nodes.HUMAN_REVIEW: "Human review",
    Nodes.PUBLISHER: "Publishing",
    Nodes.COMPLETION: "Completed",
}
_STAGE_INDEX = {node: i for i, node in enumerate(STAGE_ORDER)}
# Internal nodes map onto the nearest visible stage.
_STAGE_ALIAS: dict[str, str | None] = {
    Nodes.START: None,
    Nodes.APPROVAL_ROUTER: Nodes.HUMAN_REVIEW,
    Nodes.FEEDBACK_PROCESSOR: Nodes.EDITORIAL_REVIEW,
    Nodes.DRAFT_REGENERATION: Nodes.EDITORIAL_REVIEW,
    Nodes.ERROR_HANDLER: None,
}


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _initial_state(wf_id: str, nl_id: str, issue_number: int) -> WorkflowState:
    now = _utcnow_iso()
    return {
        "workflow_run_id": wf_id,
        "newsletter_id": nl_id,
        "issue_number": issue_number,
        "collected_article_ids": [],
        "selected_article_ids": [],
        "category_map": {},
        "fact_check_results": [],
        "newsletter_draft": None,
        "linkedin_draft": None,
        "visual_ids": [],
        "review_session_id": None,
        "feedback_items": [],
        "approval_status": Approval.PENDING,
        "publish_status": "pending",
        "errors": [],
        "current_step": "created",
        "created_at": now,
        "updated_at": now,
        "regeneration_count": 0,
    }


def _stage_view(values: dict[str, Any], next_nodes: list[str], running: bool) -> dict[str, Any]:
    """Derive run_state, progress %, and the per-stage stepper for the UI."""
    cur = values.get("current_step")
    errors = values.get("errors") or []
    approval = values.get("approval_status")
    failed = bool(errors) or cur == Nodes.ERROR_HANDLER
    # A run paused at review whose resume task is active counts as running again.
    paused = (Nodes.APPROVAL_ROUTER in next_nodes) and not running
    # Pending nodes but no live task in this process: the process that was
    # executing the run stopped (restart / crash / deploy). Resumable.
    interrupted = bool(next_nodes) and not running and not paused

    if failed:
        run_state = "failed"
    elif paused:
        run_state = "awaiting_review"
    elif cur == Nodes.COMPLETION:
        run_state = "rejected" if approval == Approval.REJECTED else "completed"
    elif interrupted:
        run_state = "interrupted"
    elif running:
        run_state = "running"
    else:
        run_state = "completed"

    terminal = run_state in ("completed", "rejected")
    if cur == Nodes.COMPLETION or terminal:
        cur_idx = len(STAGE_ORDER) - 1
    elif paused:
        cur_idx = _STAGE_INDEX[Nodes.HUMAN_REVIEW]
    elif interrupted:
        # Point at the stage that was about to run when the process stopped.
        nxt = next_nodes[0]
        cur_idx = _STAGE_INDEX.get(_STAGE_ALIAS.get(nxt, nxt) or "", -1)
        if cur_idx < 0:
            stage = _STAGE_ALIAS.get(cur, cur)
            cur_idx = _STAGE_INDEX.get(stage, -1)
    else:
        stage = _STAGE_ALIAS.get(cur, cur)
        cur_idx = _STAGE_INDEX.get(stage, -1)

    stages = []
    for i, node in enumerate(STAGE_ORDER):
        if terminal:
            state = "done"
        elif i < cur_idx:
            state = "done"
        elif i == cur_idx:
            state = "failed" if failed else ("interrupted" if interrupted else "active")
        else:
            state = "pending"
        stages.append({"key": node, "label": STAGE_LABELS[node], "state": state})

    if terminal:
        progress = 100
    elif cur_idx < 0:
        progress = 0
    else:
        progress = round((cur_idx + 1) / len(STAGE_ORDER) * 100)

    current_label = STAGE_LABELS.get(_STAGE_ALIAS.get(cur, cur) or "", None)
    if interrupted and 0 <= cur_idx < len(STAGE_ORDER):
        current_label = f"Interrupted at: {STAGE_LABELS[STAGE_ORDER[cur_idx]]}"
    return {
        "run_state": run_state,
        "progress_percent": progress,
        "stages": stages,
        "current_stage": current_label or (cur or "Starting"),
    }


class WorkflowConflictError(RuntimeError):
    """The requested action doesn't fit the run's current state (HTTP 409)."""


_DB_RUN_STATE = {
    ExecutionStatus.SUCCESS: "completed",
    ExecutionStatus.FAILED: "failed",
    ExecutionStatus.RUNNING: "running",
}


def _iso(value: datetime | None) -> str | None:
    """ISO-8601 with an explicit UTC offset (SQLite hands back naive datetimes)."""
    return retry_queue.as_utc(value).isoformat() if value else None


def _publication_view(record: PublicationRecord, retry: RetryQueueEntry | None = None) -> dict[str, Any]:
    meta = record.channel_metadata or {}
    channel = record.channel.value if record.channel else None
    # "simulated" = nothing actually went out: simulated Beehiiv/LinkedIn posts,
    # and email packages that were prepared but not delivered.
    simulated = bool(meta.get("simulated", False)) or (channel == "email" and not meta.get("delivered", False))
    return {
        "channel": channel,
        "status": record.publish_state or (record.publication_status.value if record.publication_status else None),
        "url": meta.get("web_url"),
        "simulated": simulated,
        "external_id": record.external_publication_id,
        "published_at": _iso(record.publication_date),
        "error": record.error_message,
        # Queued automatic retry (when this channel failed transiently).
        "retry": retry_queue.entry_view(retry) if retry is not None else None,
    }


class WorkflowService:
    def __init__(self, graph, session_factory: SessionFactory, checkpointer_kind: str = "memory") -> None:
        self.graph = graph
        self.session_factory = session_factory
        self.checkpointer_kind = checkpointer_kind
        self._tasks: dict[str, asyncio.Task] = {}

    async def shutdown(self) -> None:
        """Cancel in-flight background runs (they become ``interrupted``)."""
        tasks = [t for t in self._tasks.values() if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _with_session_factory(self, coro_factory):
        token = set_session_factory(self.session_factory)
        try:
            return await coro_factory()
        finally:
            reset_session_factory(token)

    def _is_running(self, workflow_run_id: str) -> bool:
        task = self._tasks.get(workflow_run_id)
        return task is not None and not task.done()

    async def _run_tracked(self, workflow_run_id: str, coro_factory):
        """Execute graph work in-line but registered as this run's live task.

        Without this, a synchronous start/review would look ``interrupted`` to
        concurrent status requests (and could be resumed twice).
        """
        if self._is_running(workflow_run_id):
            raise WorkflowConflictError("Run is already running.")
        task = asyncio.create_task(self._with_session_factory(coro_factory))
        self._tasks[workflow_run_id] = task
        return await task

    async def _create_run(self) -> tuple[str, str, int]:
        """Create the newsletter + workflow_run rows; return their ids."""
        async with self.session_factory() as session:
            max_issue = await session.scalar(select(func.max(Newsletter.issue_number)))
            issue_number = (max_issue or 0) + 1
            newsletter = Newsletter(
                title=f"Weekly AI Newsletter - Issue {issue_number}",
                issue_number=issue_number,
                status=NewsletterStatus.DRAFT,
            )
            session.add(newsletter)
            await session.flush()
            workflow_run = WorkflowRun(
                workflow_name="weekly_newsletter",
                workflow_status=ExecutionStatus.PENDING,
                newsletter_id=newsletter.id,
            )
            session.add(workflow_run)
            await session.commit()
            return str(workflow_run.id), str(newsletter.id), issue_number

    async def _run_graph(self, wf_id: str, graph_input: Any) -> None:
        try:
            await self._with_session_factory(lambda: self.graph.ainvoke(graph_input, thread_config(wf_id)))
        except Exception as exc:  # pragma: no cover - background safety net
            logger.error("workflow_run_failed", workflow_run_id=wf_id, error=str(exc))

    async def start_newsletter_workflow(self) -> dict[str, Any]:
        """Run to the first interrupt (human review) and return the final state.

        Synchronous; used by tests and callers that want the paused state
        directly. The API uses :meth:`start_newsletter_workflow_background`.
        """
        wf_id, nl_id, issue_number = await self._create_run()
        logger.info("workflow_started", workflow_run_id=wf_id, issue_number=issue_number)
        state = await self._run_tracked(
            wf_id, lambda: self.graph.ainvoke(_initial_state(wf_id, nl_id, issue_number), thread_config(wf_id))
        )
        return {
            "workflow_run_id": wf_id,
            "newsletter_id": nl_id,
            "issue_number": issue_number,
            "state": state,
            "paused": await self._is_paused(wf_id),
        }

    async def start_newsletter_workflow_background(self) -> dict[str, Any]:
        """Kick off a run on the event loop and return immediately (used by API).

        The UI polls :meth:`get_status` for live stage progress while the run
        advances in the background.
        """
        wf_id, nl_id, issue_number = await self._create_run()
        logger.info("workflow_started", workflow_run_id=wf_id, issue_number=issue_number)
        self._tasks[wf_id] = asyncio.create_task(self._run_graph(wf_id, _initial_state(wf_id, nl_id, issue_number)))
        return {
            "workflow_run_id": wf_id,
            "newsletter_id": nl_id,
            "issue_number": issue_number,
            "current_step": "created",
            "approval_status": Approval.PENDING,
            "publish_status": "pending",
            "paused": False,
            "run_state": "running",
        }

    async def _snapshot(self, workflow_run_id: str):
        return await self.graph.aget_state(thread_config(workflow_run_id))

    async def _is_paused(self, workflow_run_id: str) -> bool:
        snapshot = await self._snapshot(workflow_run_id)
        return bool(snapshot and Nodes.APPROVAL_ROUTER in (snapshot.next or ()))

    async def _status_from_db(self, workflow_run_id: str) -> dict[str, Any] | None:
        """Fallback when no in-memory checkpoint exists yet (or after restart)."""
        try:
            run_uuid = uuid.UUID(workflow_run_id)
        except ValueError:
            return None
        async with self.session_factory() as session:
            run = await session.get(WorkflowRun, run_uuid)
            if run is None:
                return None
            nl_id = str(run.newsletter_id) if run.newsletter_id else None
            db_state = {
                ExecutionStatus.SUCCESS: "completed",
                ExecutionStatus.FAILED: "failed",
            }.get(run.workflow_status, "running")
            publications = await self._publications_for(session, [run.newsletter_id])
        running = self._is_running(workflow_run_id)
        run_state = "running" if running else db_state
        terminal = run_state in ("completed", "failed")
        stages = [
            {
                "key": n,
                "label": STAGE_LABELS[n],
                "state": ("done" if terminal and run_state == "completed" else "pending"),
            }
            for n in STAGE_ORDER
        ]
        return {
            "workflow_run_id": workflow_run_id,
            "newsletter_id": nl_id,
            "current_step": "created",
            "approval_status": Approval.PENDING,
            "publish_status": "pending",
            "review_session_id": None,
            "errors": [],
            "next": [],
            "paused": False,
            "run_state": run_state,
            "progress_percent": 100 if run_state == "completed" else 0,
            "stages": stages,
            "current_stage": "Starting" if run_state == "running" else run_state.title(),
            "publications": publications.get(nl_id, []),
            "checkpointer": self.checkpointer_kind,
        }

    async def _publications_for(self, session, newsletter_ids: list) -> dict[str, list[dict[str, Any]]]:
        """Publication records (incl. public URLs) grouped by newsletter id."""
        ids = [i for i in newsletter_ids if i is not None]
        if not ids:
            return {}
        rows = (
            (await session.execute(select(PublicationRecord).where(PublicationRecord.newsletter_id.in_(ids))))
            .scalars()
            .all()
        )
        retries: dict[Any, RetryQueueEntry] = {}
        if rows:
            entries = (
                (
                    await session.execute(
                        select(RetryQueueEntry)
                        .where(RetryQueueEntry.publication_record_id.in_([r.id for r in rows]))
                        .order_by(RetryQueueEntry.created_at.asc())
                    )
                )
                .scalars()
                .all()
            )
            for entry in entries:  # newest entry per record wins
                if entry.status != retry_queue.DONE:
                    retries[entry.publication_record_id] = entry
                else:
                    retries.pop(entry.publication_record_id, None)
        out: dict[str, list[dict[str, Any]]] = {}
        for rec in sorted(rows, key=lambda r: r.channel.value if r.channel else ""):
            out.setdefault(str(rec.newsletter_id), []).append(_publication_view(rec, retries.get(rec.id)))
        return out

    async def get_status(self, workflow_run_id: str) -> dict[str, Any] | None:
        snapshot = await self._snapshot(workflow_run_id)
        if not snapshot or not snapshot.values:
            return await self._status_from_db(workflow_run_id)
        values = snapshot.values
        next_nodes = list(snapshot.next or ())
        view = _stage_view(values, next_nodes, self._is_running(workflow_run_id))
        nl_id = values.get("newsletter_id")
        publications: list[dict[str, Any]] = []
        if nl_id:
            async with self.session_factory() as session:
                publications = (await self._publications_for(session, [uuid.UUID(str(nl_id))])).get(str(nl_id), [])
        return {
            "workflow_run_id": workflow_run_id,
            "newsletter_id": values.get("newsletter_id"),
            "current_step": values.get("current_step"),
            "approval_status": values.get("approval_status"),
            "publish_status": values.get("publish_status"),
            "review_session_id": values.get("review_session_id"),
            "errors": values.get("errors") or [],
            "next": next_nodes,
            "paused": view["run_state"] == "awaiting_review",
            "publications": publications,
            "checkpointer": self.checkpointer_kind,
            **view,
        }

    async def submit_review(
        self,
        workflow_run_id: str,
        approval_status: str,
        feedback_items: list[dict[str, Any]] | None,
    ) -> dict[str, Any] | None:
        snapshot = await self._snapshot(workflow_run_id)
        if not snapshot or not snapshot.values:
            return None
        if self._is_running(workflow_run_id) or Nodes.APPROVAL_ROUTER not in (snapshot.next or ()):
            raise WorkflowConflictError("Run is not awaiting review.")
        review_session_id = snapshot.values.get("review_session_id")
        await self._run_tracked(
            workflow_run_id,
            lambda: resume_workflow_after_review(
                self.graph,
                workflow_run_id,
                review_session_id,
                approval_status,
                feedback_items,
            ),
        )
        return await self.get_status(workflow_run_id)

    async def resume_interrupted(self, workflow_run_id: str) -> dict[str, Any] | None:
        """Continue an interrupted run from its last checkpoint (in background).

        The stage that was executing when the process stopped is re-run from
        its start; publishing skips channels already published, so a resume
        never double-posts.
        """
        snapshot = await self._snapshot(workflow_run_id)
        if not snapshot or not snapshot.values:
            return None
        next_nodes = list(snapshot.next or ())
        if self._is_running(workflow_run_id):
            raise WorkflowConflictError("Run is already running.")
        if not next_nodes:
            raise WorkflowConflictError("Run has already finished.")
        if Nodes.APPROVAL_ROUTER in next_nodes:
            raise WorkflowConflictError("Run is awaiting review; submit a review decision instead.")

        await self._mark_running(workflow_run_id)
        logger.info("workflow_resumed_after_interruption", workflow_run_id=workflow_run_id, next=next_nodes)
        self._tasks[workflow_run_id] = asyncio.create_task(self._run_graph(workflow_run_id, None))
        return await self.get_status(workflow_run_id)

    async def _mark_running(self, workflow_run_id: str) -> None:
        async with self.session_factory() as session:
            run = await session.get(WorkflowRun, uuid.UUID(workflow_run_id))
            if run is not None:
                run.workflow_status = ExecutionStatus.RUNNING
                run.finished_at = None
                await session.commit()

    async def _live_run_state(self, workflow_run_id: str) -> str | None:
        """Run state derived from the checkpoint (None if no checkpoint)."""
        snapshot = await self._snapshot(workflow_run_id)
        if not snapshot or not snapshot.values:
            return None
        return _stage_view(snapshot.values, list(snapshot.next or ()), self._is_running(workflow_run_id))["run_state"]

    async def get_state(self, workflow_run_id: str) -> dict[str, Any] | None:
        snapshot = await self._snapshot(workflow_run_id)
        if not snapshot or not snapshot.values:
            return None
        return dict(snapshot.values)

    async def list_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent runs joined with their newsletter (durable history)."""
        async with self.session_factory() as session:
            stmt = (
                select(WorkflowRun, Newsletter)
                .join(Newsletter, WorkflowRun.newsletter_id == Newsletter.id, isouter=True)
                .order_by(WorkflowRun.created_at.desc())
                .limit(limit)
            )
            rows = (await session.execute(stmt)).all()
            publications = await self._publications_for(session, [nl.id for _, nl in rows if nl is not None])
        out: list[dict[str, Any]] = []
        for run, nl in rows:
            wf_id = str(run.id)
            if self._is_running(wf_id):
                run_state = "running"
            elif run.workflow_status == ExecutionStatus.SUCCESS:
                run_state = "completed"
            else:
                # Not finished per the DB: the checkpoint knows whether it is
                # paused for review, interrupted, failed, or rejected.
                run_state = await self._live_run_state(wf_id) or _DB_RUN_STATE.get(run.workflow_status, "pending")
            out.append(
                {
                    "workflow_run_id": wf_id,
                    "newsletter_id": str(nl.id) if nl else None,
                    "issue_number": nl.issue_number if nl else None,
                    "title": nl.title if nl else None,
                    "newsletter_status": (nl.status.value if nl and nl.status else None),
                    "run_state": run_state,
                    "publications": publications.get(str(nl.id), []) if nl else [],
                    "created_at": _iso(run.created_at),
                    "started_at": _iso(run.started_at),
                    "finished_at": _iso(run.finished_at),
                }
            )
        return out


# --------------------------------------------------------------------------- #
# Application singleton (production wiring)
# --------------------------------------------------------------------------- #
_service: WorkflowService | None = None
_checkpointer: CheckpointerHandle | None = None


def _build_service(handle: CheckpointerHandle) -> WorkflowService:
    from app.db.session import AsyncSessionLocal

    return WorkflowService(build_newsletter_graph(checkpointer=handle.saver), AsyncSessionLocal, handle.kind)


async def init_workflow_service() -> WorkflowService:
    """Open the configured (durable) checkpointer and build the service.

    Called from the app lifespan on startup.
    """
    global _service, _checkpointer
    if _service is not None:
        return _service
    _checkpointer = await open_checkpointer()
    _service = _build_service(_checkpointer)
    return _service


async def shutdown_workflow_service() -> None:
    """Cancel background runs and close the checkpointer (app shutdown)."""
    global _service, _checkpointer
    if _service is not None:
        await _service.shutdown()
    if _checkpointer is not None:
        await _checkpointer.close()
    _service, _checkpointer = None, None


def get_workflow_service() -> WorkflowService:
    """FastAPI dependency: process-wide workflow service.

    Normally initialised by :func:`init_workflow_service` at startup with a
    durable checkpointer. If used before that (scripts, ad-hoc), it falls back
    to an in-memory checkpointer and logs a warning.
    """
    global _service, _checkpointer
    if _service is None:
        logger.warning("workflow_service_not_initialised_using_memory_checkpointer")
        _checkpointer = memory_checkpointer()
        _service = _build_service(_checkpointer)
    return _service
