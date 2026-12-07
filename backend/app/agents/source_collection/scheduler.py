"""APScheduler-based scheduling for collection, the weekly run, and retries.

Schedules:
  - Daily content collection at 08:00 UTC
  - Weekly newsletter workflow every Friday at 06:00 UTC
  - Publication retry-queue drain every PUBLISH_RETRY_DRAIN_INTERVAL_SECONDS
    (when ENABLE_PUBLISH_RETRY_DRAINER is on)

Overlap is prevented via ``max_instances=1`` + ``coalesce=True``.
"""

from __future__ import annotations

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.core.config import settings
from app.core.logging import get_logger
from app.core.metrics import SCHEDULER_RUNS

logger = get_logger("collection.scheduler")

DAILY_COLLECTION_JOB_ID = "daily_source_collection"
WEEKLY_NEWSLETTER_JOB_ID = "weekly_newsletter_run"
PUBLISH_RETRY_JOB_ID = "publish_retry_drain"


async def run_daily_collection() -> None:
    """Job: collect all active sources."""
    from app.agents.source_collection.collector import SourceCollectionAgent
    from app.db.session import AsyncSessionLocal

    logger.info("scheduled_collection_started")
    agent = SourceCollectionAgent(AsyncSessionLocal)
    new_ids = await agent.collect_all_sources()
    logger.info("scheduled_collection_finished", new_articles=len(new_ids))


async def run_weekly_newsletter() -> None:
    """Job: kick off the weekly newsletter workflow."""
    from app.workflows.service import get_workflow_service

    logger.info("scheduled_newsletter_started")
    service = get_workflow_service()
    # Background start: the run is tracked as live, so the UI shows real
    # progress (and it is never mistaken for an interrupted run).
    result = await service.start_newsletter_workflow_background()
    logger.info("scheduled_newsletter_started_run", workflow_run_id=result["workflow_run_id"])


async def run_publish_retry_drain() -> None:
    """Job: retry publications whose backoff has elapsed."""
    from app.agents.publishing.retry_queue import RetryQueueDrainer
    from app.db.session import AsyncSessionLocal

    SCHEDULER_RUNS.labels(job=PUBLISH_RETRY_JOB_ID).inc()
    try:
        await RetryQueueDrainer(AsyncSessionLocal).drain()
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler
        logger.error("publish_retry_drain_failed", error=str(exc))


class CollectionScheduler:
    """Thin wrapper around an AsyncIOScheduler with our two cron jobs."""

    def __init__(self) -> None:
        self._scheduler: AsyncIOScheduler | None = None

    @property
    def running(self) -> bool:
        return self._scheduler is not None and self._scheduler.running

    def start(self) -> None:
        if self.running:
            return
        scheduler = AsyncIOScheduler(timezone="UTC")
        scheduler.add_job(
            run_daily_collection,
            CronTrigger(hour=8, minute=0, timezone="UTC"),
            id=DAILY_COLLECTION_JOB_ID,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
            replace_existing=True,
        )
        scheduler.add_job(
            run_weekly_newsletter,
            CronTrigger(day_of_week="fri", hour=6, minute=0, timezone="UTC"),
            id=WEEKLY_NEWSLETTER_JOB_ID,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
            replace_existing=True,
        )
        jobs = [DAILY_COLLECTION_JOB_ID, WEEKLY_NEWSLETTER_JOB_ID]
        if settings.ENABLE_PUBLISH_RETRY_DRAINER:
            scheduler.add_job(
                run_publish_retry_drain,
                IntervalTrigger(seconds=max(10, settings.PUBLISH_RETRY_DRAIN_INTERVAL_SECONDS)),
                id=PUBLISH_RETRY_JOB_ID,
                max_instances=1,
                coalesce=True,
                replace_existing=True,
            )
            jobs.append(PUBLISH_RETRY_JOB_ID)
        scheduler.start()
        self._scheduler = scheduler
        logger.info("scheduler_started", jobs=jobs)

    def shutdown(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None
            logger.info("scheduler_stopped")


scheduler = CollectionScheduler()
