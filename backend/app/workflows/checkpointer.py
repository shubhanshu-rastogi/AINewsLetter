"""Durable LangGraph checkpointer selection + lifecycle.

The checkpointer stores each run's graph state after every node. With a
durable store (PostgreSQL in production, a SQLite file for local SQLite dev),
a run paused at human review — or interrupted mid-pipeline by a restart —
can be inspected and resumed by any process after a restart.

Selection is driven by ``settings.WORKFLOW_CHECKPOINTER`` (see config).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("workflow.checkpointer")

_VALID_MODES = ("auto", "postgres", "sqlite", "memory")


async def _noop() -> None:
    return None


@dataclass(slots=True)
class CheckpointerHandle:
    saver: BaseCheckpointSaver
    kind: str  # postgres | sqlite | memory
    durable: bool
    close: Callable[[], Awaitable[None]] = _noop


def resolve_mode(mode: str | None = None, database_url: str | None = None) -> str:
    """Map the configured mode (incl. ``auto``) to a concrete backend."""
    mode = (mode or settings.WORKFLOW_CHECKPOINTER or "auto").lower()
    if mode not in _VALID_MODES:
        raise ValueError(f"WORKFLOW_CHECKPOINTER must be one of {_VALID_MODES}, got {mode!r}")
    if mode != "auto":
        return mode
    url = database_url or settings.DATABASE_URL
    if url.startswith("postgresql"):
        return "postgres"
    if url.startswith("sqlite"):
        database = make_url(url).database
        return "sqlite" if database and database != ":memory:" else "memory"
    return "memory"


def postgres_conninfo(database_url: str) -> str:
    """Convert an async SQLAlchemy URL to a libpq/psycopg conninfo string."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


async def _open_postgres() -> CheckpointerHandle:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    pool = AsyncConnectionPool(
        postgres_conninfo(settings.DATABASE_URL),
        min_size=1,
        max_size=max(1, settings.WORKFLOW_CHECKPOINT_POOL_SIZE),
        # autocommit + dict_row are required by AsyncPostgresSaver;
        # prepare_threshold=0 keeps it compatible with PgBouncer.
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    try:
        await pool.open(wait=True, timeout=10)
        saver = AsyncPostgresSaver(pool)
        await saver.setup()  # idempotent: creates/migrates checkpoint tables
    except BaseException:
        await pool.close()
        raise
    return CheckpointerHandle(saver=saver, kind="postgres", durable=True, close=pool.close)


async def _open_sqlite() -> CheckpointerHandle:
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    path = Path(settings.WORKFLOW_CHECKPOINT_SQLITE_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(str(path))
    try:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
    except BaseException:
        await conn.close()
        raise
    return CheckpointerHandle(saver=saver, kind="sqlite", durable=True, close=conn.close)


def memory_checkpointer() -> CheckpointerHandle:
    return CheckpointerHandle(saver=MemorySaver(), kind="memory", durable=False)


async def open_checkpointer(mode: str | None = None) -> CheckpointerHandle:
    """Open the configured checkpointer.

    In ``auto`` mode a durable store that can't be opened falls back to the
    in-memory saver (logged as an error) so the API still boots; an explicit
    ``postgres`` / ``sqlite`` mode fails fast instead.
    """
    requested = (mode or settings.WORKFLOW_CHECKPOINTER or "auto").lower()
    kind = resolve_mode(requested)
    openers = {"postgres": _open_postgres, "sqlite": _open_sqlite}
    if kind == "memory":
        handle = memory_checkpointer()
    else:
        try:
            handle = await openers[kind]()
        except Exception as exc:
            if requested != "auto":
                raise
            logger.error("workflow_checkpointer_fallback", wanted=kind, error=str(exc))
            handle = memory_checkpointer()
    logger.info("workflow_checkpointer_ready", kind=handle.kind, durable=handle.durable)
    return handle
