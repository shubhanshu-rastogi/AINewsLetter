# Agentic AI Newsletter Platform

An autonomous, agent-driven platform that researches, writes, fact-checks,
illustrates, and publishes a weekly newsletter — **"AI & Quality Engineering
Weekly"** — for QA leaders, test managers, engineering leaders, and IT
professionals.

A LangGraph workflow chains **12 specialized agents** end to end: it collects
sources, filters and categorizes them, fact-checks claims, writes the
newsletter (plus a LinkedIn post), generates cover/carousel visuals, runs an
editorial pass, **pauses for a human review**, processes your feedback, and
publishes to Beehiiv / LinkedIn / email.

A **React operator console** ([`frontend/`](frontend/)) drives the whole thing:
trigger runs, watch live stage progress, review & approve, browse history with a
shareable web page per issue, and manage API keys / models / feature flags from
the UI.

> 🖥️ Web UI: [`frontend/README.md`](frontend/README.md) ·
> 📊 As-built architecture & data-flow diagrams: [`backend/docs/agent_dataflow.md`](backend/docs/agent_dataflow.md)
> 📐 Original design doc: [`ARCHITECTURE.md`](ARCHITECTURE.md) ·
> 🛠️ Operations & production docs: [`backend/docs/PRODUCTION.md`](backend/docs/PRODUCTION.md)

---

## ⭐ The most important thing to know first

**The whole platform runs end-to-end with _zero_ API keys.**

Every external integration is behind an `ENABLE_*` flag that is **off by
default**. With the flags off, the platform uses deterministic, offline
behavior:

| Capability | Flag off (default) | Flag on |
|---|---|---|
| Classification / fact-check / writing / feedback | Rule-based heuristics | Real LLM calls (Anthropic/OpenAI) |
| Cover & carousel images | Programmatically rendered with Pillow | AI image model (OpenAI) |
| Publishing (Beehiiv / LinkedIn / email) | Simulated (logged, no network) | Real API calls |
| Notion review mirror | Skipped | Synced to a Notion database |

So you can clone, start Postgres, and run a complete newsletter generation in
minutes **without signing up for anything**. Add API keys only when you want a
specific capability to be "real". The "[Configuration & API keys](#-configuration--api-keys)"
section below tells you exactly which key unlocks which flag.

---

## How it works — the pipeline

The newsletter is produced by a LangGraph state machine. Each node is an agent;
the workflow **interrupts after Human Review** and waits for your decision before
it continues.

```mermaid
flowchart TD
    START([weekly schedule / API trigger]) --> SC[source collection]
    SC --> RF[relevance filter]
    RF --> CAT[categorization]
    CAT --> FC[fact-check]
    FC --> NW[newsletter writer]
    NW --> LI[linkedin writer]
    LI --> VIS[visual generation]
    VIS --> ED[editorial review]
    ED -->|editorial_passed| HR[/human review — PAUSE/]
    ED -->|QA failed| DR[draft regeneration]
    HR --> AR{approval router}
    AR -->|approved| PUB[publisher]
    AR -->|feedback_required| FB[feedback processor]
    AR -->|rejected| DONE([completion])
    FB --> DR
    DR --> ED
    PUB --> DONE
```

```
START → Source Collection → Relevance Filter → Categorization → Fact-Check
  → Newsletter Writer → LinkedIn Writer → Visual Generation → Editorial Review
  → ⏸ HUMAN REVIEW → Publisher → Completion
```

- **Approve** at human review → the workflow resumes and publishes.
- **Request changes** → feedback is processed and the draft is regenerated and
  re-reviewed before publishing.
- **Reject** → the run ends without publishing.
- Any node failure routes to an error handler that ends the run.

> 📊 Full **as-built** agent + data-flow diagrams (source code-accurate):
> [`backend/docs/agent_dataflow.md`](backend/docs/agent_dataflow.md).

---

## Tech stack

**Backend:** Python 3.12 · FastAPI · LangGraph · SQLAlchemy 2.0 (async) ·
asyncpg · Alembic · PostgreSQL · Pydantic v2 / pydantic-settings · structlog
(JSON + secret masking) · cryptography (encrypted config) · Redis (optional,
with in-memory fallback) · APScheduler · Prometheus · Pillow · httpx ·
feedparser · BeautifulSoup4 · Docker / Compose.

**Frontend:** React 18 · Vite · TypeScript · React Router (no other runtime deps).

Optional, only when you enable real features: Anthropic SDK · OpenAI SDK ·
Beehiiv API · LinkedIn API · Notion API.

---

## Project layout

```
.
├── backend/      # FastAPI + LangGraph agents + DB (see backend/README.md)
├── frontend/     # React + Vite operator console (see frontend/README.md)
├── ARCHITECTURE.md          # original design doc (design-time)
└── README.md     # you are here
```

---

## Prerequisites

- **Docker + Docker Compose** (recommended path — gives you Postgres too), **or**
- **Python 3.12** and a reachable **PostgreSQL 14+** instance (local path).
- **Node.js 18+** if you want the web UI ([`frontend/`](frontend/)).
- No API keys are required to get started (see above).

---

## Quick start — Docker (recommended)

```bash
cd backend
cp .env.example .env          # defaults work out of the box
docker compose up --build
```

The `api` container waits for Postgres to be healthy, runs `alembic upgrade
head`, then starts Uvicorn. Once it's up:

| What | URL |
|---|---|
| Interactive API docs (Swagger) | http://localhost:8000/docs |
| OpenAPI schema | http://localhost:8000/openapi.json |
| Liveness probe | http://localhost:8000/health |
| Readiness probe | http://localhost:8000/health/ready |
| Prometheus metrics | http://localhost:8000/metrics |

Then **seed reference data** (categories, admin user, system settings) and the
**curated source list** in a second terminal:

```bash
docker compose exec api python -m scripts.seed          # categories, admin, settings
curl -X POST http://localhost:8000/api/sources/seed     # curated content sources
```

## Quick start — local Python

Requires Python 3.12 and a reachable PostgreSQL instance.

```bash
cd backend
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt        # use requirements.txt for runtime-only

cp .env.example .env
# edit .env: set POSTGRES_HOST=localhost (and DB creds if not the defaults)

alembic upgrade head                        # apply schema
python -m scripts.seed                      # categories, admin user, settings

uvicorn app.main:app --reload               # or: bash scripts/run_local.sh
```

Once it's running, seed the curated content sources:

```bash
curl -X POST http://localhost:8000/api/sources/seed
```

---

## Operator console (web UI)

A React + Vite dashboard in [`frontend/`](frontend/) is the easiest way to drive
the platform — no `curl` required. It lets you:

- **Trigger** a newsletter run with one click.
- **Watch live progress** — a progress bar + stage stepper update in real time
  as the run moves through each agent.
- **Review & decide** when a run pauses: approve & publish, request changes
  (feedback regenerates the draft), or reject.
- **Browse history** of every run and its outcome, with a one-click link to each
  issue's **shareable web page** (`GET /api/newsletters/{id}/html`) — works even
  in offline/simulated mode — plus **where it was published**: live
  **Beehiiv ↗ / LinkedIn ↗** links once real publishing is on (otherwise
  *simulated* / *prepared* chips).
- **Watch publishing retries** — a channel that failed for a temporary reason
  (timeout, rate limit, 5xx) is queued and retried automatically with backoff;
  the Dashboard's **Publishing retries** card shows what's queued, when it runs
  next, and offers **↻ Retry now**.
- **Survive restarts** — run state is checkpointed to PostgreSQL after every
  stage. A run waiting for review is still reviewable after a restart; a run cut
  off mid-pipeline shows as **Interrupted** with a **↻ Resume run** button.
- **Set API keys, models, and feature flags from the UI** (Settings) — secrets
  are encrypted at rest in the database, so you never touch `.env` to go live.

```bash
# backend (terminal 1)
cd backend && uvicorn app.main:app --reload

# frontend (terminal 2)
cd frontend && npm install && npm run dev   # http://localhost:5173
```

The dev server proxies API calls to the backend on `:8000`. If
`REVIEW_AUTH_TOKEN` is set, the UI prompts for it as a login. See
[`frontend/README.md`](frontend/README.md) for details.

### Trigger a run from the UI

1. Open **http://localhost:5173** (log in with the admin token if prompted).
2. *(first time only)* On the **Dashboard**, click **Seed sources** to load the
   curated source list.
3. Click **➕ Trigger new issue**. You're taken to the live **run detail** view.
4. Watch the **progress bar + stage stepper** advance through each agent.
5. When it pauses at **Human review**, review the draft, the **AI draft** card
   and the **Visuals** card (below), then choose **Approve & publish**, **Request
   changes** (type feedback → it regenerates), or **Reject**.
6. Find past runs under **History**, each with an **Open ↗** link to its web page
   and a **Published** column (Beehiiv ↗ / LinkedIn ↗ when real publishing is on).
7. If the backend restarted while a run was in progress, that run shows as
   **Interrupted** — open it and click **↻ Resume run** to continue from the last
   completed stage.

### AI writing — with an API key, a free/local model, or your own chat app

With **AI writes the newsletter** on (Settings), the configured model writes
every section — top stories, tools, testing, enterprise, research, benchmark,
trends, executive summary and takeaways — from the collected sources. Links,
sources and confidence always come from the collected articles; the model only
writes the prose and can't invent a URL. **Request changes** feedback is applied
by the model too. If the model fails (bad key, refusal, network), the run keeps
the template draft and logs `ai_writing_failed_using_template`.

| Option | Settings | Cost |
|---|---|---|
| Claude (Anthropic API) | provider `anthropic`, model `claude-opus-5-5` (best) / `claude-sonnet-5-5` / `claude-haiku-5-5` (cheapest), Anthropic key | pay per use |
| ChatGPT models (OpenAI API) | provider `openai`, an OpenAI model ID, OpenAI key | pay per use |
| Google Gemini (free tier) | provider `openai`, base URL `https://generativelanguage.googleapis.com/v1beta/openai/`, a Gemini model ID, Gemini key from Google AI Studio | free tier (rate-limited) |
| Local model (Ollama) | provider `openai`, base URL `http://localhost:11434/v1`, e.g. `llama3.1`, no key | free, runs on your Mac |
| **Your own ChatGPT / Claude / Gemini subscription** | none — on a run's review screen click **Use my ChatGPT / Claude / Gemini** → **Copy prompt** → paste into the chat → paste the reply back → **Apply reply** | $0 extra |

A ChatGPT / Claude / Gemini *subscription* doesn't include API access; manual
mode is the way to use it. On the review screen, **✨ Rewrite with AI** rewrites
the current draft with the configured model at any time (e.g. after adding a
key). Each rewrite or import saves a new draft version and re-renders the
carousel and cards.

> **Which stories make it in.** The fact-checker trusts sources by domain:
> official sites (openai.com, anthropic.com, Google, Microsoft, AWS, arXiv,
> InfoQ, …) are *high trust*; other blogs are *medium*. A single-source story
> from a medium-trust blog scores ~60 ("low confidence") and is left out; a
> high-trust one scores ~75 and goes in flagged "review required". Stories
> corroborated by several sources score higher.

### Images

Each issue gets a **cover** (1200×630), a 10-slide **LinkedIn carousel**
(1080×1080) and summary **cards**, shown in the run's **Visuals** card and served
at `/static/visuals/…`; the cover also heads the issue's web page.

- **Default:** drawn by code in the brand colours — free, offline.
- **AI cover:** turn on **AI cover image** (needs an OpenAI key; model
  `gpt-image-1` by default). It's generated at a size the model supports and
  cropped to 1200×630.
- **Your own cover:** **⬆ Upload cover** (PNG/JPEG/WebP, up to 15 MB) — e.g. an
  image you made in ChatGPT or Gemini. It's center-cropped to 1200×630; the
  previous cover is kept as a version.
- **↻ Carousel & cards** re-renders those from the current text and keeps the
  cover; **↻ New cover** replaces the cover with a freshly generated one.

## Using the platform — end-to-end walkthrough (API)

You can do everything the UI does directly over the **workflow API** (mounted at
`/api/workflows`, outside the `/api/v1` prefix). All examples use `curl`; you can
also use the interactive docs at `/docs`.

### 1. Start a newsletter run

```bash
curl -X POST http://localhost:8000/api/workflows/newsletter/start
```

This kicks off the pipeline **in the background** and returns `202 Accepted`
immediately so you can watch progress:

```json
{
  "workflow_run_id": "….",
  "newsletter_id": "….",
  "issue_number": 1,
  "run_state": "running",
  "paused": false
}
```

### 2. Watch progress / inspect the draft

Poll the status endpoint — it reports the live stage, a progress percentage, a
per-stage stepper, and (after publishing) a `publications` list with each
channel's status and public `url`. `run_state` moves
`running → awaiting_review → completed` (or `rejected` / `failed`), or
`interrupted` if the backend stopped mid-run (see below).

```bash
curl http://localhost:8000/api/workflows/{workflow_run_id}/status
curl http://localhost:8000/api/workflows                            # run history
curl http://localhost:8000/api/workflows/{workflow_run_id}/state    # full draft state
```

You can also read the produced artifacts directly:

```bash
curl http://localhost:8000/api/newsletters                       # list issues
curl http://localhost:8000/api/visuals/{newsletter_id}           # generated visuals
curl http://localhost:8000/api/facts/...                         # fact-check results
```

### 3. Submit your review (resume the workflow)

`approval_status` is one of `approved`, `rejected`, `feedback_required`.

```bash
# Approve → workflow resumes and publishes
curl -X POST http://localhost:8000/api/workflows/{workflow_run_id}/review \
  -H "Content-Type: application/json" \
  -d '{"approval_status": "approved", "feedback_items": []}'

# Request changes → feedback is processed, sections regenerated
curl -X POST http://localhost:8000/api/workflows/{workflow_run_id}/review \
  -H "Content-Type: application/json" \
  -d '{
        "approval_status": "feedback_required",
        "feedback_items": [
          {"feedback_type": "general", "feedback_text": "Tighten the intro and add a QA angle."}
        ]
      }'
```

### Resume an interrupted run

Run state is checkpointed after every stage (PostgreSQL by default — see
`WORKFLOW_CHECKPOINTER`). If the API process stops while a run is executing
(restart, deploy, crash), the run's status becomes `interrupted`. Resume it from
its last completed stage:

```bash
curl -X POST http://localhost:8000/api/workflows/{workflow_run_id}/resume   # 202; then poll /status
```

The interrupted stage re-runs from its start. Publishing is idempotent per
channel, so a resumed (or retried) run never posts to the same channel twice.
Runs paused at human review don't need resuming — just submit the review, even
after a restart. Resuming a run that's running / paused / finished returns `409`.

### 4. Publishing

When approved (and `ENABLE_REAL_PUBLISHING` is **off**), publishing is
**simulated** — records are written but no external calls happen. Turn it on and
set the provider keys/IDs to publish for real. With real publishing, the public
post URLs are captured and shown in **History** / run status: Beehiiv's
`web_url` for the post, and `https://www.linkedin.com/feed/update/<urn>/` for the
LinkedIn post. You can also drive publishing directly:

```bash
curl -X POST http://localhost:8000/api/publish/{newsletter_id}             # all channels
curl -X POST http://localhost:8000/api/publish/{newsletter_id}/beehiiv
curl -X POST http://localhost:8000/api/publish/{newsletter_id}/linkedin
curl -X POST http://localhost:8000/api/publish/{newsletter_id}/email       # prepare email package
curl http://localhost:8000/api/publications/{newsletter_id}/analytics
```

#### Automatic retries for failed channels

If a channel fails for a **temporary** reason (timeout, rate limit, 5xx), the
run still completes (`publish_status: "partial"`) and that channel is put on the
**retry queue**. The scheduler drains the queue every
`PUBLISH_RETRY_DRAIN_INTERVAL_SECONDS` (2 min), retrying each entry with
exponential backoff — 5 min, 10, 20, 40, … capped at 6 h — up to
`PUBLISH_RETRY_QUEUE_MAX_ATTEMPTS` (6) times. Then it gives up and marks the
channel `failed`. **Permanent** errors (bad credentials, unapproved issue) are not
retried. Channels already published are never re-posted, and two drains can't
retry the same entry (each entry is claimed atomically).

```bash
curl http://localhost:8000/api/publications/retry-queue?status=pending      # what's queued
curl -X POST http://localhost:8000/api/publications/retry-queue/drain       # retry now (ignores backoff)
```

> The drainer runs on the scheduler, so it needs `ENABLE_SCHEDULER=true` on one
> instance (the default). With the scheduler off, use **Retry now**, the drain
> endpoint, or `python scripts/recover.py`.

> **Auth note:** the `/api/publish`, `/api/publications`, and `/api/subscribers`
> routes are protected by a reviewer dependency. If you set `REVIEW_AUTH_TOKEN`,
> send `Authorization: Bearer <token>`; if it's unset (dev default), access is
> open.

### 5. Automated weekly runs

With `ENABLE_SCHEDULER=true` (default), APScheduler triggers runs on a weekly
cadence. **Run the scheduler on exactly one instance** if you scale to multiple
replicas, to avoid duplicate runs.

---

## 🔑 Configuration & API keys

All configuration is environment variables (or `.env`). The full annotated list
is in [`backend/.env.example`](backend/.env.example); the authoritative schema
is [`backend/app/core/config.py`](backend/app/core/config.py). Copy the example
and edit — **the defaults run fully offline with no keys.**

### Always-needed (have working defaults)

| Variable | Default | Notes |
|---|---|---|
| `APP_ENV` | `local` | `local` / `staging` / `production` |
| `POSTGRES_HOST` | `localhost` | use `db` under docker-compose |
| `POSTGRES_PORT` / `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | `5432` / `ainewsletter` / `postgres` / `postgres` | change the password for any real deployment |

### Optional API keys — each unlocks one feature flag

You only need a key if you flip the matching flag to `true`. Until then the
feature uses the deterministic offline path.

| Want this to be "real"? | Set flag → | …and provide these keys |
|---|---|---|
| AI writes the newsletter (+ applies review feedback) | `ENABLE_LLM_WRITER=true` | `ANTHROPIC_API_KEY`, or `OPENAI_API_KEY` / `OPENAI_BASE_URL` (Gemini, Ollama) — see *AI writing* above |
| AI-assisted categorization | `ENABLE_LLM_CLASSIFICATION=true` | same as above |
| AI cover image | `ENABLE_AI_IMAGES=true` | `OPENAI_API_KEY` (model `AI_IMAGE_MODEL`, default `gpt-image-1`) |
| Real Beehiiv publishing | `ENABLE_REAL_PUBLISHING=true` | `BEEHIIV_API_KEY` + `BEEHIIV_PUBLICATION_ID` |
| Real LinkedIn publishing | `ENABLE_REAL_PUBLISHING=true` | `LINKEDIN_CLIENT_ID` + `LINKEDIN_CLIENT_SECRET` + `LINKEDIN_AUTHOR_URN` |
| Notion review mirror | — | `NOTION_API_KEY` + `NOTION_REVIEW_DATABASE_ID` |

Which LLM is used is controlled by `LLM_PROVIDER` (`anthropic` | `openai`),
`LLM_MODEL` (default `claude-opus-5-5`) and, for OpenAI-compatible providers,
`OPENAI_BASE_URL`. `LLM_MAX_OUTPUT_TOKENS` (16000) bounds one writing call;
`LLM_SOURCE_CHARS_PER_ARTICLE` (4000) is how much of each source article the
model sees. (`ENABLE_LLM_FACTCHECK` / `ENABLE_LLM_FEEDBACK` exist in config but
are not wired to an LLM — fact-checking is rule-based, and feedback is applied
by the AI writer.)

### Security / access

| Variable | Purpose |
|---|---|
| `REVIEW_AUTH_TOKEN` | If set, protected review/publish/subscriber routes require `Authorization: Bearer <token>`. Unset = open (dev only). |
| `SECRET_KEY` | App secret. **Required** in staging/production (startup fails without it). |
| `CORS_ORIGINS` | Comma-separated allowlist. Wildcard `*` is **rejected** in production. |

### Useful knobs (sensible defaults)

| Variable | Default | What it does |
|---|---|---|
| `NEWSLETTER_NAME` | `AI & Quality Engineering Weekly` | Brand name used in output |
| `MIN_CONFIDENCE_FOR_PUBLISH` | `90.0` | Fact-check confidence gate before publish |
| `ENABLE_SCHEDULER` | `true` | Weekly automated runs (single leader only) |
| `RESPECT_ROBOTS_TXT` | `true` | Honor robots.txt during collection |
| `ENABLE_REDIS` / `REDIS_URL` | `false` / — | Use Redis instead of in-memory cache/rate-limit |
| `ENABLE_RATE_LIMIT` / `RATE_LIMIT_PER_MINUTE` | `true` / `120` | Per-client rate limiting |
| `ENABLE_METRICS` | `true` | Expose Prometheus `/metrics` |
| `ENABLE_TRACING` / `OTEL_EXPORTER_OTLP_ENDPOINT` | `false` / — | OpenTelemetry tracing |
| `VISUAL_STORAGE_ROOT` | `storage` | Where generated images are written |
| `ENABLE_PUBLISH_RETRY_DRAINER` | `true` | Scheduled retry of transiently failed publications (needs `ENABLE_SCHEDULER`) |
| `PUBLISH_RETRY_DRAIN_INTERVAL_SECONDS` | `120` | How often the retry queue is checked |
| `PUBLISH_RETRY_QUEUE_MAX_ATTEMPTS` | `6` | Queued attempts before a channel is given up on |
| `PUBLISH_RETRY_QUEUE_BASE_DELAY_SECONDS` / `..._MAX_DELAY_SECONDS` | `300` / `21600` | Backoff: base × 2ⁿ, capped (5 min → 6 h) |
| `WORKFLOW_CHECKPOINTER` | `auto` | Where run state is checkpointed: `auto` (PostgreSQL when the DB is Postgres, a SQLite file for SQLite dev, else memory), `postgres`, `sqlite`, or `memory` (runs don't survive restarts). In `auto`, if the store can't be opened the API logs `workflow_checkpointer_fallback` and uses memory; an explicit mode fails startup instead. |
| `WORKFLOW_CHECKPOINT_SQLITE_PATH` | `storage/workflow_checkpoints.sqlite` | Checkpoint file for the `sqlite` mode |
| `WORKFLOW_CHECKPOINT_POOL_SIZE` | `5` | Max PostgreSQL connections used by the checkpointer |

### What production additionally enforces

`get_settings()` **fails fast** at startup if, for `APP_ENV=staging|production`,
any of these are missing/insecure: `SECRET_KEY`, a non-default
`POSTGRES_PASSWORD`, a non-wildcard `CORS_ORIGINS`, `BEEHIIV_API_KEY` when real
publishing is on, and `REDIS_URL` when Redis is on.

> **Never commit secrets.** `.env` is git-ignored. In production, inject secrets
> via your platform's secret manager (see
> [`backend/docs/security.md`](backend/docs/security.md)).

---

## API reference (route groups)

| Mount | Purpose |
|---|---|
| `/api/auth` | `config` (public), `login`, `verify` — single admin-token auth |
| `/api/settings` 🔒 | Read/update UI-managed config (keys, models, flags) |
| `/api/workflows` 🔒 | List runs (+ publication links), start (background), status + live progress, submit review, resume an interrupted run |
| `/api/sources` | Curated source registry |
| `/api/articles` | Collected & scored articles |
| `/api/facts` | Fact-check results |
| `/api/newsletters` | Newsletter issues & drafts; `{id}/html` = shareable web page; 🔒 `{id}/ai-prompt`, `{id}/ai-draft` (paste a chat-app reply), `{id}/ai-rewrite` |
| `/api/visuals` | Cover / carousel generation & retrieval; 🔒 `{id}/cover/upload` (raw image body), `{id}/refresh` |
| `/static/visuals/…` | The generated / uploaded image files |
| `/api/reviews` | Human review sessions & feedback |
| `/api/publish` 🔒 | Publishing actions (Beehiiv / LinkedIn / email) |
| `/api/publications` 🔒 | Publication history & analytics; `retry-queue` (list) + `retry-queue/drain` (retry now) |
| `/api/subscribers` 🔒 | Subscriber management |
| `/api/v1/...` | Versioned core API |
| `/health`, `/health/live`, `/health/ready`, `/metrics` | Ops probes |

🔒 = requires `REVIEW_AUTH_TOKEN` bearer when configured. Browse everything live
at `/docs`.

---

## Operational scripts

All under `backend/scripts/`:

| Script | Purpose |
|---|---|
| `python -m scripts.seed` | Seed categories, admin user, system settings (idempotent) |
| `bash scripts/run_local.sh` | Run the API locally with autoreload |
| `bash scripts/create_migration.sh "msg"` | Autogenerate an Alembic migration |
| `bash scripts/backup_database.sh` / `restore_database.sh` | DB backup / restore |
| `python scripts/recover.py` | Recover paused workflows / retry all queued publications now |
| `python scripts/load_test.py` | Concurrency / load harness |

---

## Testing & quality

```bash
cd backend
pip install -r requirements-dev.txt
pytest                                   # full suite (runs offline, uses SQLite)
ruff check app tests scripts             # lint
ruff format app tests scripts            # format
```

The suite (~230 tests) runs **fully offline** — all `ENABLE_*` flags are forced
off in tests, so no network or API keys are touched. CI enforces a 90% coverage
gate. See [`backend/docs/cicd.md`](backend/docs/cicd.md).

---

## Documentation map

| Doc | Contents |
|---|---|
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | Full system design (design-time) |
| [`backend/docs/agent_dataflow.md`](backend/docs/agent_dataflow.md) | As-built agent pipeline & data-flow diagrams |
| [`backend/README.md`](backend/README.md) | Backend developer guide |
| [`frontend/README.md`](frontend/README.md) | Operator console (web UI) guide |
| [`backend/docs/PRODUCTION.md`](backend/docs/PRODUCTION.md) | Production index |
| [`backend/docs/deployment.md`](backend/docs/deployment.md) | Deploy / scale / rollback |
| [`backend/docs/security.md`](backend/docs/security.md) | Headers, CORS, auth, secrets |
| [`backend/docs/monitoring.md`](backend/docs/monitoring.md) | Logging, metrics, tracing |
| [`backend/docs/runbook.md`](backend/docs/runbook.md) | Day-2 operations |
| [`backend/docs/disaster_recovery.md`](backend/docs/disaster_recovery.md) | Backup / restore / RPO-RTO |
| [`backend/docs/known_risks.md`](backend/docs/known_risks.md) | Risk register |

---

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| API won't start, `ConfigurationError` | Missing required production setting (e.g. `SECRET_KEY`); check the message and your `APP_ENV`. |
| Can't connect to DB | `POSTGRES_HOST` should be `db` under docker-compose, `localhost` for bare metal; confirm Postgres is up. |
| `401 Unauthorized` on publish/subscribers | `REVIEW_AUTH_TOKEN` is set — send `Authorization: Bearer <token>`. |
| Publishing "succeeds" but nothing is sent | `ENABLE_REAL_PUBLISHING` is off (default) — publishing is simulated. |
| Images look generic/templated | `ENABLE_AI_IMAGES` is off — covers are drawn by code. Turn on **AI cover image** (OpenAI key) or **⬆ Upload cover** on the run page. |
| Draft still reads like a template with AI on | The model call failed and the run kept the template — look for `ai_writing_failed_using_template` in the backend log (wrong key/model, or the provider declined). Fix it in Settings, then **✨ Rewrite with AI** on the run page. |
| Newsletter has few or no stories | Only stories from trusted sources (or corroborated ones) pass fact-checking — see *Which stories make it in* above. |
| Workflow stuck at `human_review` | By design — submit a review to resume (step 3 above). |
| Run shows **Interrupted** | The API process stopped mid-run. Click **↻ Resume run** (or `POST /api/workflows/{id}/resume`). |
| Runs vanish / reset after a restart | The checkpointer fell back to memory — check the startup log for `workflow_checkpointer_fallback` (DB unreachable) and the `checkpointer` field in `/api/workflows/{id}/status`. |
| A channel shows **retrying** | A temporary failure; it's queued and retried automatically. Hover the chip for the next attempt and last error, or click **↻ Retry now** on the Dashboard. |
| A channel shows **gave up** | It kept failing (or hit a permanent error such as bad credentials). Fix the cause, then `POST /api/publications/{id}/retry`. |
| Retries never happen | `ENABLE_SCHEDULER` or `ENABLE_PUBLISH_RETRY_DRAINER` is off on every instance — use **Retry now** or enable the scheduler on one instance. |
| History shows "Beehiiv · simulated", no link | Real publishing is off, so there's no public post. Turn on `ENABLE_REAL_PUBLISHING` and set the keys. |
| Duplicate weekly runs | Scheduler is enabled on more than one replica — run it on a single leader. |
