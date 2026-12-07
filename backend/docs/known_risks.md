# Known Risks

| # | Risk | Impact | Mitigation / Status |
|---|---|---|---|
| 1 | ~~**`issue_number` race** under concurrent newsletter generation (unique-constraint collisions)~~ | Failed generations when run in parallel | **Fixed**: `_resolve_newsletter` retries allocation on `IntegrityError` (up to 5×) so concurrent generations no longer collide. Documented in `performance_report.md` |
| ~~2~~ | ~~**LangGraph checkpointer is in-process** (`MemorySaver`)~~ | **Fixed:** the LangGraph Postgres checkpointer (`AsyncPostgresSaver`) is the default (`WORKFLOW_CHECKPOINTER=auto`). Paused runs stay reviewable after restarts; runs cut off mid-pipeline show as `interrupted` and resume via `POST /api/workflows/{id}/resume`. Publishing is idempotent per channel. **Remaining:** background runs execute in the API process that started them, so with several API replicas send workflow *start/resume* calls to one replica — another replica would report a live run as `interrupted`. | — |
| 3 | **APScheduler runs per-process** | Duplicate weekly runs if multiple replicas enable the scheduler | Run a single scheduler leader (`ENABLE_SCHEDULER=true` on one instance only) |
| 4 | ~~**Publish/subscriber endpoints unauthenticated**~~ | Unauthorized publish/subscribe calls | **Fixed**: `publish_router`, `publications_router`, and the subscribers router now require `require_reviewer`. Enforced when `REVIEW_AUTH_TOKEN` is set (permissive otherwise for local/dev) |
| ~~5~~ | ~~**Retry queue is persisted but not auto-drained**~~ | **Fixed:** a scheduled drainer (`publish_retry_drain` job, every `PUBLISH_RETRY_DRAIN_INTERVAL_SECONDS`) retries due entries with exponential backoff, claims each entry atomically (safe with overlapping drains or replicas; claims expire if a drain crashes), and gives up after `PUBLISH_RETRY_QUEUE_MAX_ATTEMPTS`. Only one open entry per publication record. Manual: Dashboard **Retry now** / `POST /api/publications/retry-queue/drain`. Metrics: `ainl_publish_retry_queue_open`, `ainl_publish_retry_outcomes`. | — |
| 6 | **Email is prepare-only** | No actual delivery | Interface ready (`email_preparer`); wire an ESP/SMTP provider |
| 7 | **mypy advisory, not blocking** | Type regressions could slip in | Stub langgraph/sqlalchemy friction, then make blocking |
| 8 | **External APIs simulated by default** (`ENABLE_REAL_PUBLISHING=false`, `ENABLE_AI_IMAGES=false`) | No real external calls until enabled | Enable per-environment with keys; real paths are mock-tested |
| 9 | **RPO up to 24h** with nightly dumps only | Data loss window | Enable WAL archiving/PITR or a managed DB for ≤1h RPO |
| 10 | **No automated DB partitioning** | Table bloat at multi-year scale | Documented partitioning plan in `database_optimization.md`; implement before 10M+ rows |
