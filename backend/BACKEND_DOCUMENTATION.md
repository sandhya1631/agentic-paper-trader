# Agentic Paper Trader Backend

## 1. Scope and current implementation

This document describes the backend that currently exists in `backend/app`. It
does not describe the Next.js frontend, future roadmap items, or database
features that are only represented by response schemas.

The backend is a FastAPI application using:

- PostgreSQL through async SQLAlchemy 2.0 and `asyncpg`.
- Alpaca's paper-trading and market-data APIs.
- Ollama, OpenAI or Anthropic (Claude) for the language-model decision proposal.
- APScheduler for in-process schedule timing.
- Celery and Redis for scheduled-cycle execution.
- Fernet encryption for user Alpaca credentials.
- Pydantic models for API, LLM, and risk-boundary validation.

The central design is:

> The LLM proposes a trade; deterministic Python code decides whether the
> proposal is allowed to reach the Alpaca paper broker.

The main application entry point is [main.py](app/main.py). The core decision
engine is [orchestrator.py](app/agent/orchestrator.py), and the deterministic
policy boundary is [policies.py](app/risk/policies.py).

---

## 2. Backend architecture

### 2.1 Layer diagram

```text
HTTP request or scheduler tick
              |
              v
       FastAPI routers
   auth / accounts / agent / broker
              |
              v
      Agent cycle orchestrator
              |
       +------+------+
       |             |
       v             v
 Market data     LLM provider
 bars + TA   Ollama/OpenAI/Claude
       |             |
       +------+------+
              v
    DecisionProposal validation
              |
              v
 Approval mode: HOLD / OBSERVE / REQUIRED / AUTO
              |
              v
 Fresh account + market + clock state
              |
              v
       Deterministic policies
              |
       +------+------+
       |             |
       v             v
   DENY          ALLOW + policy token
                         |
                         v
                Broker gateway
                         |
                         v
             Alpaca paper order + DB row
```

### 2.2 Runtime services

1. FastAPI starts and creates missing SQLAlchemy tables.
2. Startup adds compatibility columns if an older database is being used:
   `agent_cycles.prompt_version`, `agent_cycles.prompt_revision`,
   `users.scheduler_enabled`, `agent_configs.llm_timeout_seconds`,
   `agent_configs.llm_keep_alive_minutes`, and
   `agent_configs.custom_strategy_id`.
3. Enabled persisted schedules are loaded into APScheduler.
4. APScheduler only enqueues Celery work. Celery workers run the asynchronous
   cycle functions.
5. Redis stores Celery messages/results and scheduler tick history.
6. PostgreSQL stores users, encrypted account records, agent configuration,
   cycle history, approvals, schedules, runtime kill-switch state, and local
   broker-order state.

### 2.3 Docker Compose runtime

The current [docker-compose.yml](../docker-compose.yml) runs these backend
supporting services:

| Service | Role | Persistent volume |
|---|---|---|
| `postgres` | PostgreSQL database for application records | `postgres_data` mounted at `/var/lib/postgresql/data` |
| `redis` | Celery broker/result backend, scheduler history, and dispatch locks | `redis_data` mounted at `/data`; Redis AOF is enabled |
| Ollama | Local LLM server when `LLM_PROVIDER=ollama` | Either a host installation at `localhost:11434`/`host.docker.internal:11434`, or an optional separate Ollama container |
| `backend` | FastAPI API and APScheduler process | No application-data volume; durable state is written to PostgreSQL/Redis |
| `celery-worker` | Executes scheduled Celery tasks | No application-data volume; uses the same PostgreSQL, Redis, Ollama, and credential settings |

The backend and Celery worker use the Compose service name `redis` for Redis
and `host.docker.internal` for host-installed Ollama. From a host development environment, the equivalent
defaults are typically `localhost:6379` and `localhost:11434`.

---

## 3. Configuration and startup behavior

Configuration is defined in [config.py](app/core/config.py).

Important settings:

| Setting | Current purpose/default |
|---|---|
| `APP_ENV` | Defaults to `development`; controls development-only Alpaca credential fallback. |
| `DATABASE_URL` | Async PostgreSQL URL. |
| `JWT_SECRET`, `JWT_ALGORITHM`, `JWT_ISSUER`, `JWT_EXPIRATION_MINUTES` | JWT authentication settings. |
| `ALPACA_API_KEY`, `ALPACA_API_SECRET` | Server-level credentials used by market-data and scheduler clock checks. |
| `ALPACA_PAPER_BASE_URL` | Must be `https://paper-api.alpaca.markets` with optional `/v2`. |
| `LLM_PROVIDER` | `ollama`, `openai` or `anthropic`; defaults to `ollama`. |
| `LLM_SERVER_KEY_FALLBACK` | Defaults to true: a user with no AI key of their own (#191) uses the server's LLM configuration. False: their cycles and replays fail with `LLM_UNAVAILABLE` (503) until they connect a key. |
| `OLLAMA_BASE_URL`, `OLLAMA_MODEL` | Local LLM connection; defaults to `http://localhost:11434` and `llama3.1`. |
| `OLLAMA_TEMPERATURE` | Ollama generation temperature; defaults to `0.1` for low-variance decisions. |
| `OLLAMA_NUM_CTX` | Ollama context-window size; defaults to 4096 tokens. |
| `OLLAMA_JSON_FORMAT` | Requests Ollama JSON output mode; defaults to true. |
| `OLLAMA_TIMEOUT_SECONDS` | Server default for each `/api/chat` request's timeout; defaults to 180 (allowed 30–900). An agent can override it in Settings → Agent configuration (#203). Applies to Ollama only: the OpenAI and Claude SDKs keep their own timeouts and retries. |
| `OLLAMA_KEEP_ALIVE_MINUTES` | Server default for how long Ollama keeps the model loaded after a call, sent as `keep_alive` on every `/api/chat`; defaults to 10 (allowed -1 = keep loaded, 0 = unload after each call, up to 240). Ollama's own default when unset is 5 minutes, which unloads the model between sweeps on a slow CPU host. Per-agent override in Settings (#203). |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | OpenAI connection; `OPENAI_MODEL` (default `gpt-4o-mini`) must support strict structured output (`json_schema`) and `temperature`. |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` | Anthropic (Claude) connection; model defaults to `claude-opus-5-5`. |
| `CREDENTIAL_ENCRYPTION_KEY` | Required Fernet key for user Alpaca credentials. |
| `SCHEDULER_ENABLED` | Enables the global APScheduler job; defaults to false. |
| `SCHEDULER_INTERVAL_MINUTES` | Global schedule interval; defaults to 15. |
| `SCHEDULER_EXECUTOR` | `celery` (default): ticks run on a Celery worker via Redis. `inline`: ticks run inside the API process, with Redis optional (production on Render's free tier, #184). |
| `REDIS_URL` | Celery and scheduler Redis connection. Required for `celery`; optional for `inline` (empty = no Redis, tick history kept in memory). |
| `KILL_SWITCH_ENABLED` | Environment force-on kill switch; defaults to false. |
| `MAX_ORDERS_PER_DAY` | Runtime value for policy P-012; defaults to 10 and must be at least 1. |
| `DEFAULT_BAR_LIMIT` | Default number of market bars per symbol; defaults to 50. |
| `DEFAULT_TIMEFRAME_MINUTES` | Default market-bar interval; defaults to 5 minutes. |
| `MAX_MARKET_DATA_AGE_MINUTES` | Maximum age for a bar set to be considered fresh; defaults to 15 minutes. |
| `MAX_RETRY_ATTEMPTS` | Maximum market-data request attempts; defaults to 3. |
| `RETRY_BACKOFF_SECONDS` | Initial rate-limit retry delay; defaults to 1 second and doubles per retry. |

`ensure_alpaca_paper_url()` in
[paper_guard.py](app/core/paper_guard.py) rejects live Alpaca URLs, HTTP,
credentials embedded in URLs, look-alike hosts, and unsupported paths. This
check happens while settings are loaded and again while an Alpaca client is
constructed.

`lifespan()` in [main.py](app/main.py):

1. Runs `ensure_policy_token_scrubbed` (an idempotent data scrub, #175 — not a
   schema change, so it still runs every boot; see section 4.9).
2. Recovers cycles orphaned by a previous process (`recover_orphaned_cycles`,
   #185; see section 9.1). It logs errors and never blocks startup.
3. Creates APScheduler.
4. Loads enabled `AgentSchedule` rows for enabled users and agents.
5. Starts the scheduler.
6. Shuts the scheduler down when the application stops.

**Schema changes are Alembic's job, not the app's (#122).** `alembic upgrade
head` runs *before* this process starts — `backend/entrypoint.sh` in Docker/
Render, or by hand for local dev outside Docker — not inside `lifespan()`.
What changes day to day: instead of the app silently creating/patching tables
on every boot, everyone (and every environment) runs one explicit command,
`alembic upgrade head`, once before the backend starts — the same way you
already run `pip install`. In Docker/Compose and on Render this is just a step
the entrypoint runs for you automatically; nothing new to install, and it's
the same Postgres database as before, just a tracked, versioned way of
creating and updating its tables instead of an ad-hoc one. See
[migrations/](migrations/) and section 4.14.

Fixed domain values that should not be environment-tunable are centralized in
[constants.py](app/core/constants.py). This includes the official Alpaca
endpoints and data feed, default watchlist and its size cap, active-cycle statuses, strategy and
prompt versions, policy version, supported LLM providers, Alpaca provider name,
and bcrypt's 72-byte password limit. Runtime-tunable values such as market-data
limits, retry behavior, and daily order cap remain in `Settings`.

---

## 4. Database: what is currently stored

The ORM models are in [models.py](app/db/models.py). All UUID primary keys are
generated in Python. Timestamped models use UTC timestamps.

### 4.1 `users`

Stores application users:

- `id`
- `email` (unique)
- `password_hash` (bcrypt hash; plaintext is never stored)
- `role` (`VIEWER`, `OPERATOR`, `ADMIN`, or `AUDITOR`)
- `is_active`
- `scheduler_enabled`
- `created_at`, `updated_at`

The current authentication dependency checks that the JWT subject is a real
user and rejects users whose `is_active` flag is false. Existing JWTs therefore
stop working as soon as the account is deactivated.

### 4.2 `trading_accounts`

Stores one Alpaca account per user/provider:

- `id`
- `user_id`
- `provider` (currently `ALPACA`)
- `encrypted_api_key`
- `encrypted_api_secret`
- `is_paper`
- `is_connected`
- `last_verified_at`
- `created_at`, `updated_at`

The database contains Fernet ciphertext, not the API key or secret. The
`TradingAccountRead` response intentionally excludes both encrypted columns.
`is_paper = true` is enforced by a database check constraint. A unique
`(user_id, provider)` constraint prevents duplicate connected rows.

### 4.2.1 `llm_credentials` (#191)

A user's own OpenAI or Claude key: `id`, `user_id` (unique: one row per user),
`provider` (`openai` | `anthropic`), `encrypted_api_key` (Fernet, same
`CREDENTIAL_ENCRYPTION_KEY`), `is_connected`, `last_verified_at`, `created_at`,
`updated_at`. Reconnecting replaces the provider and key; revoking clears the
ciphertext and keeps the row. The baseline migration creates the table (4.14).

### 4.2.2 `custom_strategies`

Stores user-owned natural-language trading strategies:

- `id`
- `user_id`
- `name`
- `instructions`
- `version`
- `is_active`
- `created_at`, `updated_at`

Creating a strategy starts at version `1`. Editing it updates the same record
and increments its version. Only the owning user can list, edit, or assign the
strategy. The strategy instructions are never used as the complete system
prompt; the orchestrator wraps them with platform rules before sending them to
the LLM.

### 4.3 `policy_sets`

Stores policy-set metadata:

- `id`
- `version` (unique)
- `limits_json`
- `is_active`
- `created_at`, `updated_at`

### 4.4 `agent_configs`

Stores how an agent is configured:

- `id`
- `account_id`
- `policy_set_id`
- `name`
- `watchlist` as JSON
- `strategy_version` (`S-001` by default; `S-002`–`S-007` are opt-in alternative prompts,
  `DYNAMIC` auto-selects one per cycle, and `CUSTOM` uses the assigned custom strategy)
- `custom_strategy_id` (nullable foreign key to `custom_strategies`)
- `cadence_minutes` (display-only; database constraint currently requires 15)
- `target_allocation`
- `max_symbol_allocation`
- `cash_reserve`
- `daily_loss_limit`
- `approval_mode` (`OBSERVE_ONLY`, `REQUIRED`, or `AUTO`)
- `enabled`
- `model_provider`, `model_name`: unused (#191). Nothing reads them and provisioning
  writes placeholders; each cycle's `snapshot_json.observability` records the provider,
  model and key source it actually used.
- `llm_timeout_seconds`, `llm_keep_alive_minutes` (#203): nullable per-agent overrides
  of the Ollama request timeout and model keep-alive. NULL = follow the server
  defaults `OLLAMA_TIMEOUT_SECONDS` / `OLLAMA_KEEP_ALIVE_MINUTES`, so changing the env
  default reaches every agent that never overrode it. Added to old databases by
  the baseline migration (4.14), which retired the `ensure_*` patch this used to be.
- `version`
- `created_at`, `updated_at`

Constraints currently require the target allocation to be positive and no
larger than the maximum allocation, and the maximum symbol allocation to be at
most 10%. The `strategy_version` validator calls `get_system_prompt()` so an
unknown strategy version is rejected.

The owner reads this row with `GET /agent/config`. An `OPERATOR` or `ADMIN` can
change only `watchlist`, `approval_mode`, `llm_timeout_seconds` (30–900) and
`llm_keep_alive_minutes` (-1–240) with `PATCH /agent/config` (#141, #203). `GET`
returns the **effective** timeout and keep-alive (the override, else the server
default) plus the server defaults (`llm_timeout_default_seconds`,
`llm_keep_alive_default_minutes`); the bounds are in `GET /meta/constants`. A
changed value is audited as `AGENT_CONFIG_UPDATED` from the effective old value;
`null` is rejected; setting a value equal to the server default stores NULL again, so
the agent follows later changes to the default. Every
Ollama call of that agent's cycles (first try and self-repair, manual and
scheduled, Celery or inline) uses them through `orchestrator._agent_llm_client`;
replay has no agent and uses the server defaults.
Symbols are trimmed, upper-cased and de-duplicated in order, then pattern-checked,
and the de-duplicated list must hold 1 to `MAX_WATCHLIST_SIZE` (20) symbols (so a
repeated symbol never counts twice toward the cap); the cap is exposed as
`max_watchlist_size` by `GET /meta/constants`, next to `default_watchlist`
(`DEFAULT_WATCHLIST`, the list a new agent starts with, which the Market page
shows until the user has an agent, #165). Every other field, including
`cadence_minutes` and the allocation/risk limits, is rejected with `422`. Each
change increments `version` and writes one `audit_events` row in the same commit.
Each cycle re-reads the row, so the next manual or scheduled cycle uses the new
watchlist and approval mode. P-005 still enforces the watchlist at policy time.

`GET` and `PATCH /agent/config` both return the normalized watchlist
(`normalize_watchlist` in `app/agent/watchlist.py`: trimmed, upper-cased,
de-duplicated in order, blanks dropped), the same list the cycles and P-005 use
(#179). A row stored un-normalized by an earlier SQL edit, e.g.
`["aapl", "AAPL", "nvda"]`, reads back as `["AAPL", "NVDA"]`, so the Settings card
doesn't load with unsaved changes. The stored row isn't rewritten on read; it
changes only when a `PATCH` saves a new watchlist.

`cadence_minutes` has no runtime effect: no scheduler or policy reads it. The
real run interval is the per-agent `agent_schedules.interval_minutes` (1 to 1440,
set by `POST /agent/scheduler/start`, the Settings "Autonomous schedule" card) or
`SCHEDULER_INTERVAL_MINUTES` for the global job. It is therefore returned for
display only and is not editable; the `ck_agent_mvp_cadence` constraint stays.

### 4.5 `agent_cycles`

This is the backend's main decision-history record. There is no separate
`decisions` table in the current MVP; `proposal_json` on this table is the
decision record.

Stored fields:

- `id`
- `agent_id`
- `trigger` (`MANUAL` or `SCHEDULED`)
- `status`
- `started_at`, `completed_at`
- `status_changed_at` (#211): when `status` last changed. Set on insert and by an
  ORM `set` listener on `AgentCycle.status` (`_stamp_status_change` in
  [models.py](app/db/models.py)), so every code path that changes the status
  stamps it. Added to existing databases by the baseline Alembic migration (#122)
  (rows saved before then stay NULL). Orphan recovery reads it (section 9.1).
- `failure_code`, `failure_message`
- `snapshot_json`: sanitized market/account/position/order context plus
  execution metadata
- `prompt_version`
- `prompt_revision`
- `prompt_text`: exact rendered strategy prompt used
- `llm_raw_response`: exact response returned by the LLM, including an invalid
  first response if a repair attempt was needed
- `proposal_json`: validated `BUY`, `SELL`, or `HOLD` proposal
- `correlation_id`

The backend does **not** store the raw OHLCV bars in a dedicated table. The
cycle stores the latest 12-bar compact evidence summary, technical indicators,
and sanitized portfolio context in `snapshot_json`.

### 4.6 `agent_schedules`

Stores per-user/per-agent recurring schedules:

- `id`
- `user_id`
- `agent_id`
- `interval_minutes`
- `enabled`
- `created_at`, `updated_at`

The `(user_id, agent_id)` pair is unique. The actual APScheduler job is
in-memory; this table is the durable source used to restore jobs at startup.

### 4.7 `system_runtime_controls`

Stores database-managed global runtime controls:

- `key` (currently the singleton key `"global"`)
- `kill_switch_enabled`
- `updated_by`
- `created_at`, `updated_at`

### 4.8 `cycle_approvals`

Stores human approval state for proposals when `approval_mode=REQUIRED`:

- `id`
- `cycle_id` (unique, one approval per cycle)
- `status`
- `proposal_hash`
- `requested_at`, `expires_at`, `acted_at`
- `actor_id`
- `comment`
- `policy_version`
- `policy_result_json`

The proposal hash protects against approving a proposal that has changed since
the approval was created. Approval requests expire after 24 hours.

### 4.9 `broker_orders`

Stores the local copy of each submitted or intended paper order:

- `id`
- `decision_id` (foreign key to `agent_cycles.id`)
- `client_order_id` (unique idempotency key)
- `broker_order_id` (Alpaca order id, once known)
- `status`
- `symbol`
- `side`
- `requested_quantity`
- `filled_quantity`
- `average_fill_price`
- `submitted_at`
- `rejection_reason`
- `created_at`, `updated_at`

The record is inserted as `PENDING_SUBMISSION` before the Alpaca POST. This
allows the reconciliation path to determine whether a timeout happened before
or after Alpaca accepted the order.

### 4.10 `audit_events`

A generic, append-only audit trail; the persisted form of the `AuditEventRead`
schema (#141):

- `id`
- `occurred_at`
- `actor_type` (`USER`, `SYSTEM`, or `SCHEDULER`, stored as text)
- `actor_id` (foreign key to `users.id`, set to null if the user is deleted)
- `event_type` (see [Audit event types](#audit-event-types))
- `entity_type` (for example `agent_config` or `manual_order`)
- `entity_id`
- `correlation_id`
- `details` as JSON

Rows are written by `record_audit_event()` in [audit.py](app/audit.py), which
only stages the row; the caller commits it together with the change, so a
committed change always has its audit row. The first producer is
`PATCH /agent/config`, which writes one `AGENT_CONFIG_UPDATED` event per real
change with `details = {"changes": {field: {"from": ..., "to": ...}}}` and none
for a no-op request. `POST /api/v1/broker/orders` (the manual override ticket
and Close button) writes one `MANUAL_ORDER_*` event per authorized attempt
(#162). There is no read endpoint yet. The baseline migration creates this
table (4.14). Kill-switch changes keep their own `kill_switch_events` table.

#### Audit event types

Event-type names live in `app/core/constants.py` (except
`AGENT_CONFIG_UPDATED`, which is written inline by the agent router).

| `event_type` | Written by | `entity_type` / `entity_id` | `details` |
|---|---|---|---|
| `AGENT_CONFIG_UPDATED` | `PATCH /agent/config`, once per real change | `agent_config` / the agent id | `{"changes": {field: {"from": ..., "to": ...}}}` |
| `AGENT_SCHEDULE_UPDATED` | `POST /agent/scheduler/start` when it creates the schedule or changes `interval_minutes` / `enabled`; none for a start that changes nothing (#216) | `agent_schedule` / the schedule id | `{"agent_id": ..., "changes": {field: {"from": ..., "to": ...}}}`; `from` is null for a new schedule |
| `MANUAL_ORDER_SUBMITTED` | `POST /api/v1/broker/orders` when Alpaca accepts the order (201) | `manual_order` / null | order fields (below), `outcome: "SUBMITTED"`, `broker_order_id`, `broker_status` |
| `MANUAL_ORDER_BLOCKED` | `POST /api/v1/broker/orders` refused by the kill switch (423) | `manual_order` / null | order fields, `outcome: "BLOCKED"`, `reason` |
| `MANUAL_ORDER_FAILED` | `POST /api/v1/broker/orders` when the Alpaca call raises (502) | `manual_order` / null | order fields, `outcome: "FAILED"`, `broker_error` (the Alpaca key and secret are redacted if echoed) |
| `LLM_KEY_CONNECTED` / `LLM_KEY_DISCONNECTED` | `POST` / `DELETE /accounts/llm` (#191) | `llm_credential` / the row id | `{"provider": ...}`, never key material |

The manual-order fields are `symbol`, `side`, `quantity`, `order_type`,
`time_in_force`, `limit_price` (null for market orders) and `client_order_id`.
`actor_type` is `USER` and `actor_id` is the caller. Each manual-order row is
committed before the response, so blocked and failed attempts are kept even
though the request returns an error. A 403 (role below OPERATOR), a 401 and a
credential failure in `get_alpaca_client` happen before the handler and write
no row. The order itself lives at Alpaca, so if the audit commit fails the
error is logged and the response is unchanged (a placed order is still
reported as placed). Rows never contain credentials or tokens.

### 4.11 Data stored outside PostgreSQL

Redis stores:

- Celery broker messages and task results.
- Up to 100 scheduler tick summaries per global/schedule key.
- Scheduler tick history with a 30-day expiry.
- Short-lived interval deduplication keys used to prevent duplicate enqueueing
  across multiple API instances.

In the current Compose deployment, Redis runs with AOF enabled and its `/data`
directory is mounted to the `redis_data` Docker volume. Redis data therefore
survives container recreation, although Celery results, scheduler history, and
deduplication keys still have application-level expiry.

### 4.12 Storage ownership map

The following table shows where each important piece of data actually lives.
“Source of truth” means the system that owns the current value; “local copy”
means the backend stores a related record for history, safety, or
reconciliation.

| Data or state | Storage/system | Persistence | What is stored there | Source of truth or purpose |
|---|---|---|---|---|
| User identity and role | PostgreSQL `users` | Durable | Email, bcrypt hash, role, active flag, scheduler flag | Backend source of truth |
| User Alpaca credentials | PostgreSQL `trading_accounts` | Durable | Fernet-encrypted API key and secret plus connection metadata | Backend vault copy; plaintext exists only during an immediate broker call |
| Agent configuration | PostgreSQL `agent_configs` | Durable | Watchlist, strategy, risk thresholds, model, approval mode, enabled flag | Backend source of truth; watchlist and approval mode editable via `PATCH /agent/config` |
| Configuration and manual-order audit trail | PostgreSQL `audit_events` | Durable, append-only | Actor, event type, entity, before/after changes or manual-order outcome | Backend audit record; config changes in the same commit, manual orders committed right after the Alpaca call |
| Policy-set metadata | PostgreSQL `policy_sets` | Durable | Policy version, JSON limits, active flag | Stored configuration; current evaluator uses Python policy definitions |
| Agent cycle history | PostgreSQL `agent_cycles` | Durable | Status, trigger, timestamps, context snapshot, prompt, raw LLM response, proposal, errors | Backend decision/audit history |
| Market context used by a cycle | PostgreSQL `agent_cycles.snapshot_json` | Durable snapshot | Latest prices, indicators, account summary, positions, open-order summary, execution metadata | Historical snapshot only; not a raw market-data archive |
| Raw OHLCV bars | Alpaca Market Data API | External/managed by Alpaca | Five-minute bars requested by the backend | Alpaca is the source of truth; backend does not persist raw bars |
| Technical indicators | Runtime memory, then `agent_cycles.snapshot_json` | Temporary plus durable snapshot | RSI-14, SMA-20, SMA-50 and latest price | Calculated by backend from fetched bars; snapshot preserves what the cycle saw |
| Current account cash/equity | Alpaca Trading API | External/managed by Alpaca | Account balances and buying power | Alpaca is the source of truth; backend reads it fresh before execution |
| Current positions | Alpaca Trading API | External/managed by Alpaca | Open positions and quantities | Alpaca is the source of truth; backend does not maintain a portfolio ledger |
| Current broker order status | Alpaca Trading API | External/managed by Alpaca | Broker order id, status, fills, submitted time | Alpaca is the execution source of truth |
| Local order submission state | PostgreSQL `broker_orders` | Durable | Deterministic cycle-based client id, broker id, requested/fill quantities, local status, rejection reason | Local idempotency/reconciliation record linked to a cycle |
| Human approval state | PostgreSQL `cycle_approvals` | Durable | Pending/approved/rejected/expired state, proposal hash, actor, comment, expiry | Backend source of truth for approval workflow |
| Per-agent schedules | PostgreSQL `agent_schedules` | Durable | Owner, agent, interval, enabled flag | Durable schedule definition used to restore jobs |
| Running APScheduler jobs | API process memory | Temporary | Job objects, next-run times, in-process scheduler state | Runtime execution state; reconstructed from PostgreSQL after restart |
| Global kill switch | PostgreSQL `system_runtime_controls` | Durable | Database-managed enabled flag and last updater | Backend control state, overridden by environment force-on setting |
| Environment force-on settings | Process environment / `.env` | Configuration | Secrets, URLs, feature flags, kill-switch override | Deployment configuration; not application database data |
| Celery task messages | Redis via Celery broker | Temporary/expiry-based | Queued task name, arguments, retry/runtime metadata | Transport, not business-data storage |
| Celery task results | Redis via Celery result backend | Temporary, `result_expires=3600` | Serialized scheduler task return values and task status | Worker-result transport; PostgreSQL remains the business record |
| Scheduler tick history | Redis + `redis_data` volume in Compose | Up to 100 entries/key, 30-day expiry | Tick status, counts, reason, timestamps | Shared operational monitoring state |
| Scheduler dispatch locks | Redis | Short-lived, about two interval lengths | `SET NX` slot keys preventing duplicate enqueueing | Distributed coordination lock, not history |
| Scheduler fallback history | API process memory | Temporary | Recent tick summaries if Redis cannot be read/written | Best-effort fallback; lost on process restart |
| LLM prompt and response | LLM provider during request; PostgreSQL after cycle | Provider runtime plus durable cycle record | Prompt sent to Ollama/OpenAI/Anthropic and returned text | Provider performs generation; PostgreSQL preserves the cycle evidence |
| Downloaded Ollama models | Ollama container filesystem | Durable in Compose | Pulled model files | `ollama_data` Docker volume; not PostgreSQL or Redis |
| Logs and exceptions | Application process logging destination | Deployment-dependent | Operational messages and stack traces | Observability only; not a structured business-data store |

### 4.13 Storage boundaries in one request

For a scheduled trade, the storage sequence is:

```text
1. PostgreSQL:
   Read User, AgentConfig, TradingAccount, AgentSchedule, and kill-switch state.

2. Redis:
   Acquire the scheduler interval-deduplication key.
   Celery transports the scheduled task through Redis.

3. Alpaca:
   Read market bars, market clock, account balances, positions, and orders.

4. Process memory:
   Calculate indicators, build sanitized context, and hold the LLM request.

5. LLM provider:
   Generate the proposed BUY, SELL, or HOLD response.

6. PostgreSQL:
   Save AgentCycle context, prompt, raw response, proposal, and status.
   If approval is required, save CycleApproval.

7. Alpaca:
   If all policies pass, submit the paper order and let Alpaca own execution/fills.

8. PostgreSQL:
   Save BrokerOrder before submission and update it with the broker id/status.

9. Redis:
   Save the scheduler tick result and expire it according to Redis retention.
```

Celery is therefore not a separate database in this project. It is the task
execution framework; its broker and result backend are configured to use Redis.
Likewise, Alpaca is not a local database: it is the external authoritative
system for market data, paper-account balances, positions, and broker orders.

### 4.13 `password_reset_tokens`

Stores one-time password reset tokens (Issue #166):

- `id`
- `user_id` (`ON DELETE CASCADE`)
- `token_hash` (SHA-256 of the raw token; the raw token itself is never stored)
- `created_at`, `expires_at`, `used_at`

Only the hash is persisted, so reading this table alone cannot be used to reset
a password - the caller must know the raw token, which is handed to them once
(logged server-side in place of a real email, see 5.1) and never written to the
database. A token is single-use (`used_at`) and expires after
`PASSWORD_RESET_TOKEN_EXPIRY_MINUTES` (30). Requesting a new token invalidates
any earlier unused one for that user.

### 4.14 Migrations (Alembic, #122)

[migrations/](migrations/) holds the schema's version history, managed by
Alembic. `migrations/env.py` reads the connection URL from `Settings.
database_url` (not a URL hardcoded in `alembic.ini`), and registers every ORM
model on `Base.metadata` by importing `app.db.models`, so `alembic revision
--autogenerate` diffs against the same models the app uses.

There is one migration so far,
`migrations/versions/20c674679624_baseline.py`. It replaces both
`Base.metadata.create_all` and the ad-hoc `ensure_*` column/type patches that
used to live in `app/db/schema.py` (now retired — `ensure_policy_token_scrubbed`
is the only one left there, since it's a data scrub, not a schema change, and
still runs every boot; see 4.9/9.2). The baseline migration handles both cases
a database can be in:

- **Empty database:** creates every table, matching `Base.metadata` exactly
  (the normal autogenerated `CREATE TABLE`/`CREATE INDEX` path).
- **Pre-existing database** (built by the old `create_all` + `ensure_*` path —
  detected by checking whether the `users` table already exists): first adds
  back exactly what those retired patches used to add (`ADD COLUMN IF NOT
  EXISTS`, `ALTER TYPE ... ADD VALUE IF NOT EXISTS`), then — same as the
  empty-database path — creates any table this database doesn't have yet
  (e.g. one added after that database's last boot, such as
  `llm_credentials` by #213), so it's a no-op if a database is already
  current and brings an older one fully up to date otherwise.

**Running migrations:**

- Locally (outside Docker): `cd backend && alembic upgrade head` before
  starting the API, same as `pip install`.
- Docker/Compose and Render: `backend/entrypoint.sh` runs it automatically,
  before `uvicorn` (or the Celery worker) starts; a failed migration exits
  non-zero and the container never starts serving traffic.
- CI: a dedicated step runs `alembic upgrade head` then `alembic check`
  against the service Postgres before the test suite, so a broken migration
  or a model change merged without one fails the build (see
  `.github/workflows/ci.yml`). The test suite itself is unaffected — it still
  builds its own database with `Base.metadata.create_all` directly (faster,
  and independent of migration state); `tests/test_migrations.py` is what
  actually exercises `alembic upgrade head` (and `alembic check`), against
  disposable databases of its own, proving the from-empty and
  pre-existing-database paths produce an identical schema, and that a
  pre-existing database missing a whole table comes out complete too.

To add a schema change: edit the model in `app/db/models.py`, then run
`alembic revision --autogenerate -m "..."` from `backend/`, inspect the
generated file, and commit it alongside the model change.

---

## 5. Data and decision flow

### 5.1 Authentication flow

1. `POST /auth/register` validates email/password.
2. Password length is checked against bcrypt's 72-byte limit.
3. The password is bcrypt-hashed and stored in `users.password_hash`.
4. `POST /auth/login` or `POST /auth/token` verifies the hash.
5. `issue_token()` creates a signed JWT containing `sub`, `exp`, and `iss`.
6. Protected endpoints call `get_current_user()`.
7. The dependency validates the JWT, converts `sub` to UUID, and loads the
   corresponding user.

**Password reset (Issue #166):**

1. `POST /auth/forgot-password` looks up the email. The response is the same
   generic message whether or not an account exists, so this endpoint cannot
   be used to enumerate registered emails.
2. If a user is found, a random token is generated, hashed, and stored in
   `password_reset_tokens` with a 30-minute expiry; any earlier unused token
   for that user is invalidated in the same step.
3. The raw (unhashed) token is logged server-side (`log_password_reset_link`)
   instead of emailed - real email delivery is out of scope for #166.
4. `POST /auth/reset-password` hashes the submitted token, looks it up, and
   rejects it (400) if missing, already used, or expired.
5. On success the token is marked used and `users.password_hash` is updated;
   the old password stops working immediately.

### 5.2 Credential flow

1. `POST /accounts/alpaca` accepts the user's key and secret.
2. Each value is encrypted independently with Fernet.
3. Ciphertext is inserted or updated in `trading_accounts`.
4. Status endpoints return provider/paper/connected metadata only.
5. Broker execution decrypts credentials only immediately before constructing
   an `AlpacaClient`.
6. Credentials are not sent to the frontend, the LLM, or logs by design.

AI provider keys (#191) follow the same pattern through `/accounts/llm`
(`app/accounts/llm_keys.py`):

1. `POST /accounts/llm {provider, api_key}` (any signed-in user; `provider` is one of
   `LLM_KEY_PROVIDERS`, `openai` or `anthropic`, which `GET /meta/constants` serves as
   `llm_key_providers` for the Settings card) builds a client for the key and runs the provider's free model check (`health_check`, the same
   call as `GET /llm/health?probe=true`). A rejected key is a 422 naming only the
   provider, the error type and the HTTP status; nothing is stored. The route's
   request-validation 422s also omit the submitted body (`main.py`).
2. A verified key is encrypted into `llm_credentials`, with a
   `LLM_KEY_CONNECTED` audit row. `GET /accounts/llm` always answers 200 with
   `{connected, provider, last_verified_at, effective_source, effective_provider,
   effective_model}`; `DELETE` revokes (`LLM_KEY_DISCONNECTED`).
3. Each cycle resolves its client from the agent **owner's** key
   (`resolve_agent_llm`), with the server's model for that provider
   (`OPENAI_MODEL` / `ANTHROPIC_MODEL`, which must support schema-forced JSON);
   replay uses the caller's key. The client is built per cycle and never cached.
   With no key the server's cached client is used, unless
   `LLM_SERVER_KEY_FALLBACK=false`, which fails the cycle with `LLM_UNAVAILABLE`
   before any LLM call (a manual cycle also skips its market-data and broker
   reads; a sweep has already done them once). A key revoked or replaced during
   a sweep applies from the next symbol. A rejected user key also ends
   `LLM_UNAVAILABLE` and never falls back to the server key.

### 5.3 Market-data flow

1. `MarketDataCollector` asks Alpaca for up to `DEFAULT_BAR_LIMIT` bars
   (default 50) at `DEFAULT_TIMEFRAME_MINUTES`-minute intervals (default 5),
   using a 30-day lookback and the IEX feed. The bar limit, timeframe, retry
   count, and retry backoff are now environment-configurable through
   `Settings`.
2. Requests for the watchlist run concurrently.
3. HTTP 429 responses retry up to `MAX_RETRY_ATTEMPTS` attempts (default 3)
   with exponential backoff starting at `RETRY_BACKOFF_SECONDS` (default 1
   second).
4. Optional validation checks bar count, finite numeric values, positive
   prices, OHLC relationships, non-negative volume, and strictly increasing
   timestamps.
5. `calculate_indicators()` requires at least 50 closes and returns RSI-14,
   SMA-20, and SMA-50.
6. The context builder reports per-symbol data quality:
   `age_seconds`, `freshness_status` (`FRESH`, `STALE`, or `UNKNOWN`),
   `missing_close_count`, `duplicate_timestamp_count`, and `quality_status`
   (`VALID`, `DEGRADED`, or `NO_DATA`).
7. `MAX_MARKET_DATA_AGE_MINUTES` controls freshness, defaulting to 15 minutes.
   The orchestrator's current call uses `validate=False`; insufficient, stale,
   or degraded data is represented explicitly in the LLM context and the prompt
   directs the model to treat it as `HOLD`.

### 5.4 Context and LLM flow

`build_agent_context()` creates a sanitized dictionary containing:

- Strategy version and watchlist.
- Latest price, timestamp, RSI-14, SMA-20, SMA-50, bar count, and the latest
  12 compact OHLCV bars with close-to-close percentage changes per symbol.
- Per-symbol freshness and quality metadata, including bar age, missing-close
  count, duplicate-timestamp count, and quality status.
- Extended deterministic indicators when complete OHLCV data is available:
  ATR-14, MACD, MACD signal and histogram, SMA-20 slope, relative volume over
  20 bars, and a simple `UPTREND`, `DOWNTREND`, or `RANGE` regime label.
- Top-level `market_status` from the Alpaca market clock: `OPEN`, `CLOSED`, or
  `UNKNOWN` when the clock could not be read.
- Live account cash, equity, buying power, and daily P&L when available.
- Position symbol, quantity, market value, and unrealized P&L if supplied.
- Open-order id, symbol, side, quantity, and status if supplied.

It does not include credentials. The orchestrator loads live account, position,
and open-order state once per watchlist sweep through the encrypted credential
vault and Alpaca paper client. If that state cannot be loaded, the context
contains an explicit account `data_status` such as `UNAVAILABLE_BROKER` or
`UNAVAILABLE_NOT_CONNECTED`; it does not present synthetic balances as live
data.

The orchestrator adds strategy and policy versions, serializes the context as
JSON, and sends it with the versioned system prompt to the selected LLM client.
Before sending the payload, it checks the configured model window (`OLLAMA_NUM_CTX`
for Ollama; a safe default ceiling for OpenAI) and trims the least critical
market evidence when the request would exceed the limit. This keeps the
model-facing payload under the provider window while preserving decision-critical
fields like the target symbol, the latest bars, and the account status. The
persisted snapshot also contains an `observability` object with context and
system-prompt character counts, approximate input tokens, remaining context,
forward model-window capacity, symbol count, bars used, and account-data status,
plus the `llm_provider`, `llm_model` and `llm_key_source` (`USER` or `SERVER`, #191)
the cycle ran on; the model window follows that provider, not `LLM_PROVIDER`.
These fields are audit measurements and are not included in the model input.
Use `GET /agent/cycles/{cycle_id}/token-usage` to retrieve these measurements
without downloading the full cycle response. The endpoint is authenticated and
ownership-scoped. It returns estimated input tokens, model-window capacity,
remaining tokens, truncation status, character counts, symbol/bar counts, and
account-data status. It returns `409` when the cycle has not yet built model
context and `404` when the cycle does not belong to the caller.

The default prompt (`S-001`, revision `1.2.0`) describes a technical-momentum
strategy:

- BUY when RSI/price trend/cash conditions align.
- SELL when RSI is overbought or price breaks below SMA-20 and a position exists.
- HOLD when data is missing, stale, conflicting, flat, or uncertain.
- HOLD when account data is not `LIVE`; the prompt also receives market status
  so it can distinguish open, closed, and unknown market conditions.
- ATR, MACD, SMA slope, relative volume, and regime are supporting evidence;
  they do not override the primary RSI/price confluence or deterministic
  execution policies.

`S-002` is an opt-in shorter prompt designed for local Ollama models. It
emphasizes using only supplied JSON, requires live account data for BUY
decisions, and requests concise evidence-based JSON output. Strategy prompts
are immutable and each cycle stores the exact prompt version, revision, and
text used.

Authenticated users can call `GET /agent/strategies` to list registered strategy versions and the caller's
active custom strategies. Operators and administrators can select one for an
owned agent with `PUT /agent/{agent_id}/strategy` and a body such as
`{"strategy_version": "S-002"}`. Unknown versions return `422`, and updates
are rejected with `409` while the agent has one or more active cycles (#209). The
response is the same shape as `GET /agent/config`, `watchlist` included (#214). The selected
version is used by subsequent cycles; existing cycle records retain the
strategy version and prompt text that they used.

### Custom strategy flow

The custom strategy endpoints are:

- `GET /agent/custom-strategies` — list the current user's strategies.
- `POST /agent/custom-strategies` — create a strategy; requires `OPERATOR` or
  `ADMIN`.
- `PUT /agent/custom-strategies/{strategy_id}` — edit and increment its version;
  requires `OPERATOR` or `ADMIN`.
- `PUT /agent/{agent_id}/strategy` — assign a custom strategy to an agent.

Example creation body:

```json
{
  "name": "RSI Recovery Strategy",
  "instructions": "Buy when RSI-14 is below 30 and price is above SMA-50. Sell when RSI-14 is above 70 or price falls below SMA-20. Hold when data is missing, stale, or contradictory."
}
```

`GET /agent/strategies` represents a custom option with
`strategy_version` in the form `CUSTOM:<custom_strategy_id>`. Assign it with:

```json
{
  "strategy_version": "CUSTOM:<custom_strategy_id>",
  "custom_strategy_id": "<custom_strategy_id>"
}
```

The agent stores `strategy_version` as `CUSTOM` and stores the selected strategy
ID separately. At cycle time, the orchestrator creates a protected prompt
containing the user instructions plus these authoritative rules:

- only `BUY`, `SELL`, or `HOLD` are allowed;
- no leverage, short selling, or unsupported actions;
- symbols and quantities remain constrained by account and watchlist policy;
- missing, stale, contradictory, or uncertain evidence must produce `HOLD`;
- deterministic risk policies override the user instructions.

The rendered prompt is saved in `agent_cycles.prompt_text`, with a revision such
as `custom-1.0.0+v1`, so the decision remains auditable and reproducible.

### Swagger test sequence for custom strategies

1. Start the API and open `http://localhost:8000/docs`.
2. Register a user with `POST /auth/register`. Promote the user to
   `OPERATOR` in PostgreSQL if registration created a `VIEWER`.
3. Use `POST /auth/token` from Swagger's **Authorize** dialog, entering the
   email as `username` and the password as `password`.
4. Execute `POST /agent/cycles/run` once. This auto-creates the default agent.
   Then call `GET /agent/config` and copy the agent `id`.
5. Execute `POST /agent/custom-strategies` with the creation body above and
   copy its `id`.
6. Execute `PUT /agent/{agent_id}/strategy` with the custom assignment body.
7. Verify `GET /agent/config` returns `strategy_version: "CUSTOM"` and the
   matching `custom_strategy_id`.
8. Execute `POST /agent/cycles/run?agent_id=<agent_id>`.
9. Inspect the result with `GET /agent/cycles/{cycle_id}`. It should contain
   `prompt_version: "CUSTOM"`, a custom prompt revision, and the rendered
   protected `prompt_text`.

The special `DYNAMIC` selection lets the agent choose between seven registered
strategies at the start of each cycle:

- `S-001`: RSI and moving-average technical confluence.
- `S-002`: concise safety-focused strategy for constrained Ollama contexts.
- `S-003`: conservative trend following for confirmed uptrends.
- `S-004`: breakout confirmation using unusual relative volume.
- `S-005`: mean reversion for valid range-bound markets.
- `S-006`: momentum continuation requiring multiple agreeing signals.
- `S-007`: capital preservation with a strong HOLD default.

Dynamic mode prefers `S-002` when evidence is missing/degraded or the full
prompt would consume more than 70% of the configured context window. Otherwise
it uses regime, relative volume, and data quality to choose among the other
strategies. The cycle snapshot
contains `strategy_selection.mode`, `selected_strategy`, and `reason`, and the
cycle record stores the actual selected prompt version for auditability.

The prompt is guidance only. The Pydantic proposal validator and deterministic
policies are authoritative.

`POST /agent/cycles/{cycle_id}/cancel` cancels an owned `MANUAL` cycle while it
is `PENDING`, `COLLECTING`, `REASONING`, or `VALIDATING`. The cycle becomes a
terminal `CANCELLED` record with failure code `MANUAL_CYCLE_CANCELLED`.
Cancellation is cooperative: it cannot interrupt an already-running provider
network request, but the orchestrator reloads the cycle before validation and
execution and will not create an approval or submit an order after cancellation.
Scheduled cycles and cycles already `EXECUTING`, `RECONCILING`, or
`PENDING_APPROVAL` must use their existing scheduler, reconciliation, or
approval controls instead. A cycle of either trigger that was cut off by a
process restart is closed out automatically (section 9.1).

### 5.5 Curated strategy knowledge

The orchestrator retrieves at most three short, local entries from
`app/agent/knowledge.py` and adds them to the model context under `knowledge`.
Entries cover data-quality risk, capital preservation, trend following,
mean-reversion, and breakout confirmation. Retrieval is deterministic from the
selected strategy, market regime, and relative volume; it does not scrape the
internet or call an external knowledge service. Knowledge is advisory only and
cannot override prompt HOLD mandates, schema validation, policy checks, or
broker safeguards. If the context-window guard needs more space, knowledge is
removed before decision-critical market and account fields are reduced.

### 5.6 Proposal validation

The LLM may return only a `DecisionProposal`:

```json
{
  "symbol": "AAPL",
  "action": "BUY",
  "quantity": 10,
  "reasoning": "..."
}
```

Rules:

- Symbol must be a well-formed ticker (normalized to upper case). Watchlist membership
  is not checked here; policy P-005 enforces it at execution time.
- Action must be `BUY`, `SELL`, or `HOLD`.
- BUY/SELL quantity must be positive.
- HOLD quantity defaults to zero.
- Reasoning is required.

If JSON/schema validation fails, the orchestrator makes exactly one self-repair
LLM request. If that also fails, it does **not** create a guessed or safe HOLD
proposal. Instead it:

1. Marks the cycle `FAILED`.
2. Sets `failure_code` to `LLM_OUTPUT_INVALID`.
3. Saves the validation error in `failure_message`.
4. Saves the context, prompt metadata, and both the original and repair
   responses in the cycle record.
5. Leaves `proposal_json` empty.
6. Never creates an approval and never reaches policy evaluation or the broker.

---

## 6. Complete agent-cycle sequence

`run_agent_cycle()` in [orchestrator.py](app/agent/orchestrator.py) is the
main sequence.

### Step 1: Load and gate the agent

- Take the agent's cycle lock (`agent_cycle_lock`): a Postgres advisory try-lock
  held on a dedicated connection for the whole run. If another cycle or sweep for
  this agent already holds it, raise `CycleOverlapError` immediately.
- Load `AgentConfig`.
- Expire old pending approvals for this agent.
- Search for a cycle in any active status, in-flight ones first, then `RECONCILING`.
- If it is in flight (`PENDING`...`EXECUTING`), it belongs to a dead process (the
  caller holds the agent lock): close out all of the agent's orphans (section 9.1),
  then search again.
- While the active cycle is `RECONCILING`, reconcile its broker order; if that
  resolves it, search again.
- If an active cycle remains, raise `CycleOverlapError`.

This prevents a new trigger from starting while the agent has a cycle in progress,
including across processes: a manual run (API) and a scheduled sweep (Celery
worker) for the same agent can never interleave (#156). Scheduled ticks use
`run_watchlist_cycles()`, which holds the lock for the whole sweep, runs one cycle
per de-duplicated watchlist symbol (`target_symbol`) and checks the status gate only
on the first symbol, so the sweep's own per-symbol cycles may be active together.

### Step 2: Create the cycle

Insert an `AgentCycle` with:

- `PENDING` status.
- Trigger (`MANUAL` or `SCHEDULED`).
- Strategy version/revision.
- Start time.
- Correlation id.

### Step 3: Collect market context

Set status to `COLLECTING`, fetch watchlist bars, calculate indicators where
there are at least 50 closes, read the Alpaca market clock, and build the
sanitized context. The watchlist is first normalized (`normalize_watchlist`:
trimmed, upper-cased, de-duplicated, blanks dropped), the same way for a manual
cycle and a sweep, so each distinct symbol is collected exactly once. The number
of bars is controlled by `DEFAULT_BAR_LIMIT` and the latest 12 bars are included
as compact model evidence. The watchlist sweep fetches market bars and live
portfolio state once, then reuses both across its per-symbol cycles. A
market-clock failure does not invalidate otherwise live portfolio data; it
records `market_status=UNKNOWN`.

A collector construction or bar-fetch problem is logged and leaves the cycle
with empty/missing market data, allowing the strategy's HOLD mandate to apply.
Portfolio-state failures are recorded in account `data_status`; strategies
requiring live account evidence should HOLD rather than infer balances.

### Step 4: Ask the LLM

Set status to `REASONING` and send the context plus versioned system prompt to
the provider-neutral client. That client was resolved when the cycle started
collecting (#191): the agent owner's own OpenAI/Claude key if connected, else the
server's configuration (see 5.2). Ollama requests use the configured
temperature and context window and request JSON mode by default.

If the LLM can't serve the request, the client raises `LLMUnavailableError` (#160):
a missing key or SDK or an unknown provider when the client is built, or a provider
failure (auth, rate limit, network, timeout, non-2xx) from either generate call. The
message names only the provider, the error type and an HTTP status, never a key, URL
or provider body. The cycle ends `FAILED` with `failure_code = LLM_UNAVAILABLE` and
that message; `POST /agent/cycles/run` and `POST /agent/replay` answer **503**
`"LLM unavailable: ..."` (an unknown agent stays 404, an active cycle 409), and
`GET /llm/health?probe=true` answers 503 with `reachable: false`. In a sweep each
symbol records `LLM_UNAVAILABLE`; the tick fails only if every symbol fails.

### Step 5: Validate the proposal

Set status to `VALIDATING`. Validate the first response, perform exactly one
repair retry if needed. If both responses fail validation, end the cycle as
`FAILED` with `LLM_OUTPUT_INVALID`; do not create a proposal or send an order.

### Step 6: Persist decision evidence

Save:

- `snapshot_json`
- `prompt_version`
- `prompt_revision`
- `prompt_text`
- `llm_raw_response`
- `proposal_json`

### Step 7: Apply approval mode

| Condition | Cycle result | Broker call |
|---|---|---|
| Proposal is `HOLD` | `HOLD`, execution status `NO_TRADE_PROPOSED` | No |
| `OBSERVE_ONLY` | `COMPLETED`, execution status `OBSERVE_ONLY` | No |
| `REQUIRED` with BUY/SELL | `PENDING_APPROVAL`, approval row expires in 24 hours | No |
| `AUTO` with BUY/SELL | `EXECUTING`, then policy/broker result | Maybe |

### Step 8: Execute or wait

For AUTO, `evaluate_and_submit_cycle_trade()` refreshes the account, latest
market snapshot, positions, all orders, market clock, daily P&L, and kill-switch
state before policy evaluation. The proposal is never executed solely because
the LLM produced it.

For REQUIRED, approval endpoints perform the same fresh evaluation at approval
time. The account and market can therefore change between proposal time and
execution time.

### 6.1 Offline replay evaluation

`app/agent/replay.py` provides an offline `evaluate_replay()` harness. It uses
the same context builder, versioned strategy prompt, and proposal validator as
live cycles, but never opens a database session, calls the broker, creates an
approval, or submits an order.

Each `ReplaySample` contains historical bars, optional portfolio state, and an
optional next price. The resulting `ReplayMetrics` reports:

- valid and invalid model outputs;
- BUY, SELL, and HOLD counts;
- average estimated input tokens;
- average model latency;
- simple one-step strategy return;
- matching buy-and-hold return.

Run the replay harness with fixed samples for each strategy version to compare
`S-001` and `S-002` on identical evidence. These metrics are evaluation
signals, not a production backtest: the current one-step return model does not
include fills, spread, slippage, commissions, position sizing, or multi-period
portfolio state.

The same evaluator is available to OPERATOR/ADMIN users through
`POST /agent/replay` (#188: registration is open and each sample is a paid LLM
call, so a VIEWER gets `403`). The request body contains `strategy_version`
and between 1 and 100 `samples`. Each sample supplies one or more symbols,
historical `bars_per_symbol`, optional account/position/order context, and
optional `next_prices` for the one-step return comparison. Each symbol may
contain at most 1,000 bars. The endpoint returns `ReplayMetrics` and uses the
configured LLM provider; it does not persist data, create cycles, access the
broker, or submit orders. Unknown strategy versions return `422`, while
malformed sample data is rejected by request validation.

`scripts/replay_compare.py` (#188) builds those samples from real history
instead of a caller-supplied fixture: it fetches recent 5-minute IEX bars from
Alpaca for a candidate watchlist, slides a 50-bar walk-forward window across
them (one bar held back per sample as the no-look-ahead outcome, capped at
`--max-samples`), and runs the same fixed sample set through every registered
strategy plus `DYNAMIC` (picking a strategy per sample via the orchestrator's
own selection rule) to print one comparison table. It uses the deployment's
configured `LLM_PROVIDER` (Ollama, OpenAI, or Anthropic) via `create_llm_
client`, the same client a live cycle would use. It is a manual, local script
with its own Alpaca and LLM calls — not part of the test suite or CI.

Example:

```json
{
  "strategy_version": "S-002",
  "samples": [
    {
      "symbols": ["AAPL"],
      "bars_per_symbol": {
        "AAPL": [
          {
            "timestamp": "2026-11-09T14:00:00+00:00",
            "open": 100,
            "high": 101,
            "low": 99,
            "close": 100.5,
            "volume": 1000
          }
        ]
      },
      "account_info": {
        "cash": "10000",
        "equity": "10000",
        "buying_power": "10000"
      },
      "next_prices": {"AAPL": 101}
    }
  ]
}
```

---

## 7. How the decision changes over time

The decision changes in two separate ways:

### 7.1 LLM proposal changes

The LLM starts with current context and returns BUY, SELL, or HOLD. A malformed
response changes to:

1. A repaired LLM response, if the one allowed repair succeeds.
2. A terminal `FAILED` cycle with `LLM_OUTPUT_INVALID` if repair fails.

There is no fallback HOLD for invalid model output. This prevents the system
from treating an untrusted or incomplete response as an intentional decision.
On the failure path, `proposal_json` remains empty, no approval is created, and
the broker is never reached. A valid proposal is saved to `proposal_json` only
after schema validation succeeds.

### 7.2 Deterministic execution decision changes

For a BUY or SELL proposal, the final result can change as follows:

```text
BUY/SELL proposal
      |
      +-- HOLD? --------------------> HOLD / no trade
      |
      +-- OBSERVE_ONLY? ------------> COMPLETED / recorded only
      |
      +-- REQUIRED? ----------------> PENDING_APPROVAL
      |                                  |
      |                                  +--> human reject -> REJECTED
      |                                  +--> expiry -> REJECTED
      |                                  +--> human approve
      |
      +-- AUTO or approved
                 |
                 v
       Refresh live account/market state
                 |
                 v
          Run every policy
                 |
       +---------+----------+
       |                    |
       v                    v
   Any FAIL             All pass
   DENY                  ALLOW
   no broker call        signed policy token
       |                    |
       v                    v
   REJECTED           submit paper order
                            |
                 +----------+----------+
                 |                     |
                 v                     v
            known result          uncertain result
            COMPLETED/REJECTED    RECONCILING
```

The proposal quantity may be rejected by policy. In the current policy engine
there is no active resize policy; an allowed decision keeps the original
quantity.

---

## 8. Deterministic policy engine

`PolicyContext` in [policies.py](app/risk/policies.py) combines the proposal
with live broker state. `evaluate_policies()` always runs every policy so the
result contains complete evidence instead of stopping at the first failure.

| ID | Rule | Current behavior |
|---|---|---|
| P-001 | Paper-only broker | Requires `is_paper=True`. |
| P-002 | Kill switch | Fails if global/environment kill switch is enabled. |
| P-003 | Market open | Requires Alpaca clock to report open. |
| P-004 | Fresh data | Requires data age at most 600 seconds. |
| P-005 | Symbol allowlist | Requires symbol in the agent's normalized watchlist (`normalize_watchlist` in `app/agent/watchlist.py`, #179), so a stored `aapl` allows `AAPL`. Normalizing never widens the list: any other symbol is denied, and an empty list denies every symbol. |
| P-007 | Maximum allocation | BUY projected exposure in that symbol must be at most configured max, default 10% of equity. Per symbol by design (#156), so the caps can add up across a watchlist. |
| P-008 | Available cash | BUY cost must fit cash minus configured reserve. The aggregate backstop: total deployment stays at about (1 − reserve) of equity; unfilled orders are not counted. |
| P-009 | Sell ownership | SELL quantity cannot exceed owned long position. |
| P-010 | Open-order conflict | Rejects a symbol that already has an open order. Reads every order Alpaca lists as open (`status=open`, paged past 500), not a recent-orders window (#177). |
| P-011 | Daily loss | Rejects when daily P&L is at or below the configured loss limit. |
| P-012 | Daily order count | Rejects when today's submitted-order count reaches `MAX_ORDERS_PER_DAY` (default 10). Counts every order submitted since midnight US/Eastern (queried with `after`, paged), any status. |

All policy failures produce `DENY`, no policy token, and no broker call. If all
policies pass, the result is `ALLOW`, includes the original quantity, and
contains an HMAC policy token: HMAC-SHA256, keyed by `JWT_SECRET`, over
`POLICY_VERSION|symbol|action|quantity|evaluated_at` (`sign_policy_token()`). The
`ApprovedOrder` carries the token and its `evaluated_at`, and the gateway verifies
both before it does anything else (section 9, #123).

---

## 9. Order submission and reconciliation

The only cycle-to-broker path is `submit_approved_order()` in
[gateway.py](app/broker/gateway.py).

1. It requires an `ApprovedOrder` object.
2. It requires a non-empty policy token, then verifies it (#123):
   `policy_token_is_valid()` recomputes the HMAC from this order's symbol, side,
   quantity and `evaluated_at` and compares it in constant time, and refuses a
   token older than `POLICY_TOKEN_MAX_AGE_SECONDS` (60) or dated more than
   `POLICY_TOKEN_CLOCK_SKEW_SECONDS` (5) in the future. A forged, mismatched or
   stale token raises `PolicyTokenInvalidError` (a subclass of
   `ApprovedOrderRequiredError`) before the kill-switch read, before any
   `broker_orders` row is written and before any broker call. The callers treat
   it like any other execution error: the cycle goes `RECONCILING`, and the gate
   then finds no broker row and fails it `ORDER_SUBMISSION_NOT_STARTED`.
3. It checks the global kill switch immediately before submission.
4. It searches by `client_order_id`. For agent-cycle orders, this id is
   deterministically derived from the cycle UUID, so retries of the same cycle
   reuse the same idempotency key.
5. If a local row exists, it asks Alpaca for that client id before resubmitting.
6. If no local row exists, it inserts `PENDING_SUBMISSION` and commits first.
7. It creates the Alpaca order payload.
8. It POSTs to the paper endpoint.
9. It maps Alpaca status/fill data into `BrokerOrder`.

If the HTTP request is rejected, the local order becomes `REJECTED`. If the
process fails around submission, the cycle becomes `RECONCILING`. On a later
cycle attempt, `reconcile_uncertain_cycle()`:

- Finds the local broker row.
- Looks it up at Alpaca by `client_order_id`.
- Adopts the broker status if found.
- Re-submits only if Alpaca has no record and the local row is still pending.
- Marks the cycle completed/rejected/failed once the outcome is known.

This protects against duplicate orders after a timeout or process crash.

### 8.1 Fill reconciliation (#215)

`submit_approved_order` only records the order's state as of the submission
response, which is usually still `new`/`accepted` for a market order — nothing
refreshed that row afterwards, so `broker_orders` (and the `orders` list in
`GET /agent/scheduler/status`) could show `SUBMITTED` forever even after
Alpaca filled the order.

**Chosen trigger:** `reconcile_open_orders_for_agent()` in
[reconcile.py](app/broker/reconcile.py) has two call sites, both in the
scheduled tick path — no separate job or endpoint is needed:

- `run_scheduled_cycles()` runs it for every enabled, operator-owned agent
  *before* its kill-switch and market-closed checks, so fills keep getting
  picked up even while trading is paused or the market is closed.
- `_run_watchlist_cycles()` runs it again, per agent, at the start of that
  agent's watchlist sweep, before any per-symbol cycle.

Manual single-symbol runs (`POST /agent/cycles/run`) go through
`run_agent_cycle()`, which doesn't call either of these, so they don't
reconcile.

- It queries this agent's `BrokerOrder` rows still in `SUBMITTED`, `ACCEPTED`
  or `PARTIALLY_FILLED` (`UNFINISHED_BROKER_ORDER_STATUSES`, `core/constants.py`).
  If there are none, it returns immediately — no Alpaca call at all.
- Otherwise it builds one `AlpacaClient` with the order owner's own decrypted
  Alpaca keys and calls `reconcile_order()` per row, which now also updates
  `average_fill_price` (previously only `status`/`filled_quantity`).
- It never resubmits an order, and it runs whether or not the kill switch is
  on (reading isn't trading).
- A failed refresh (decryption error, Alpaca unreachable, one bad row) is
  logged and the row is left unchanged; it never fails the sweep or the tick.
- The status map (`_ALPACA_STATUS_MAP`) now also covers `pending_new`,
  `pending_cancel`, `done_for_day` and `replaced`, which previously fell
  through to the catch-all `RECONCILING`.

### 9.1 Recovery of orphaned cycles (#185)

A process that dies mid-cycle (a Render redeploy, a free-tier restart, a crash)
leaves its cycle in an in-flight status, which would block the agent forever.
Every writer of an in-flight status (`PENDING`, `COLLECTING`, `REASONING`,
`VALIDATING`, `EXECUTING`) holds the agent's cycle lock while the cycle is in it:
the orchestrator under `run_agent_cycle`/`run_watchlist_cycles`, and an approval's
execution (section 10). So an in-flight cycle whose agent lock is free is orphaned.

`_recover_orphaned_agent_cycles()` in [orchestrator.py](app/agent/orchestrator.py)
closes such cycles out:

| Old status | New status | `failure_code` | Notes |
|---|---|---|---|
| `PENDING`, `COLLECTING`, `REASONING`, `VALIDATING` | `FAILED` | `INTERRUPTED` | Sets `completed_at`. Nothing was submitted from these states. |
| `EXECUTING` | `RECONCILING` | `INTERRUPTED` | Only once it has been `EXECUTING` for `EXECUTING_RECOVERY_MIN_AGE_SECONDS` (600; #211). An order may exist (`client_order_id` = cycle id), so it is never resubmitted. Snapshot `execution_status` becomes `RECONCILIATION_REQUIRED`; the gate then reconciles it against Alpaca, which overwrites `failure_code` with the outcome. |

`PENDING_APPROVAL` (lazy expiry), `RECONCILING` (broker reconcile) and terminal
statuses, `CANCELLED` among them, are never touched. Each recovery is logged at
WARNING with the cycle id, agent id, old status and new status.

It runs in two places:

1. **API startup** (`recover_orphaned_cycles`, before the scheduler starts): for
   each agent with an in-flight cycle it takes the agent lock without waiting, on a
   dedicated connection. If another live process holds it (an old instance during a
   deploy, a Celery worker mid-sweep), that agent is skipped and logged.
2. **The active-cycle gate** (step 1 of section 6), whose caller already holds the
   lock. A stuck agent heals on its next tick or manual run, without a restart.

Recovery reads the cycles `FOR UPDATE SKIP LOCKED`: a row another transaction holds
(a live run between a phase check and its commit, or a cancel in progress) is treated
as live and skipped, and a cancel after recovery gets 409. If a run fails after its
cycle was closed elsewhere (cancelled, or recovered because the run lost its lock),
its error handler keeps that record instead of overwriting it. Recovery is idempotent. The gate orders in-flight cycles first,
so a parked `PENDING_APPROVAL` row never hides an orphan.

**A run that lost its lock connection.** `agent_cycle_lock` tolerates its dedicated
connection dropping mid-run (the run carries on, logged), and then another process
can take the lock and recover the run's cycle. Two guards stop the old run from acting
beside the new one: every phase check (`_cycle_closed_elsewhere`) aborts the run if
anyone else changed the cycle's status (cancel or recovery), and a watchlist sweep
stops when one of its cycles comes back `INTERRUPTED`. Once a run has lost its lock
connection, any gate run by another process before the old run's next phase check can
recover its cycle; before `EXECUTING` the old run then stops without acting. An
`EXECUTING` cycle has no further phase check (the policy re-check and the broker
submit, about ten Alpaca requests with 10 s timeouts), so since #211 recovery leaves an
`EXECUTING` cycle alone until its `status_changed_at` is
`EXECUTING_RECOVERY_MIN_AGE_SECONDS` (600 s) old; until then it keeps blocking the
agent (the gate raises `CycleOverlapError`, a manual run gets 409), and the skip is
logged at WARNING (it explains a 409 "agent busy"). A row with no `status_changed_at` (saved before #211) counts as old.
Other in-flight statuses are recovered at any age. After a crash mid-`EXECUTING`, the
agent therefore stays blocked for up to 10 minutes before the gate reconciles it.

Cycle `failure_code` values:

| Code | Status | Meaning |
|---|---|---|
| `INTERRUPTED` | `FAILED` or `RECONCILING` | The process stopped mid-cycle; closed out by recovery. |
| `MANUAL_CYCLE_CANCELLED` | `CANCELLED` | The owner cancelled a manual cycle. |
| `LLM_OUTPUT_INVALID` | `FAILED` | The proposal failed validation twice. |
| `UNEXPECTED_ERROR` | `FAILED` | Any other error inside the cycle (message recorded). |
| `POLICY_DENIED` | `REJECTED` | A risk policy failed at execution. |
| `BROKER_REJECTED` | `REJECTED` | Alpaca rejected the order. |
| `KILL_SWITCH_ENABLED` | `REJECTED` | The gateway's kill-switch re-check blocked it. |
| `APPROVAL_EXPIRED` | `REJECTED` | The approval passed its expiry. |
| `ORDER_EXECUTION_UNCERTAIN` | `RECONCILING` | Submission failed in an unknown state. |
| `ORDER_SUBMISSION_NOT_STARTED` | `FAILED` | Reconcile found no local broker order (also the snapshot's `execution_status`). |
| `ORDER_NOT_FOUND` | `FAILED` | Reconcile found no order at Alpaca (not resubmitted). |
| `BROKER_ORDER_NOT_EXECUTED` | `REJECTED` | Reconcile found it rejected or cancelled at Alpaca. |

---

## 10. Approval flow

When a required-approval cycle creates a BUY/SELL proposal:

1. SHA-256 of sorted `proposal_json` is saved in `cycle_approvals`.
2. Status is `PENDING`.
3. Expiry is 24 hours after creation.
4. `GET /agent/approvals/pending` lists it.
5. Approve:
   - Locks and loads the approval owned by the user.
   - Rejects an already-acted-on approval.
   - Expires it if its time has passed.
   - Recomputes and constant-time-compares the proposal hash.
   - Takes the agent's cycle lock without waiting (#185). If a cycle or sweep for
     the agent holds it, returns 409 ("The agent is busy running a cycle...") and
     changes nothing: the approval stays `PENDING` and can be retried when the cycle
     or sweep finishes. Holding the lock means orphan recovery never mistakes a live
     approval's `EXECUTING` cycle for an abandoned one, and an approval never submits
     beside the agent's own cycles. Trade-off: an approval waits for a running sweep
     to finish (on CPU-only Ollama a long watchlist sweep can take tens of minutes).
   - Records actor, timestamp, and comment.
   - Re-runs live policy evaluation and execution.
6. Reject:
   - Records actor, timestamp, and comment.
   - Marks the approval and cycle rejected.
7. Expiry:
   - Marks approval `EXPIRED`.
   - Marks the cycle `REJECTED` with `APPROVAL_EXPIRED`.

---

## 11. Scheduler and Celery flow

There are two schedule forms:

### Global schedule

With `SCHEDULER_ENABLED=true`, APScheduler runs a global interval job. Each
tick:

1. Checks the kill switch.
2. Finds enabled agents for users whose scheduler is enabled.
3. Excludes agents that have their own enabled `AgentSchedule`.
4. Skips (and logs) agents whose owner is no longer `OPERATOR` or `ADMIN`;
   if none remain, the tick is `SKIPPED` with reason `owner_not_operator`.
5. Checks the Alpaca market clock.
6. Runs each eligible agent cycle.
7. Counts successful, failed, and overlapping agents.
8. Stores a tick summary in Redis and in process memory fallback.

### Per-agent schedule

`POST /agent/scheduler/start` (`OPERATOR` or `ADMIN`) stores or updates
`AgentSchedule`, enables the user scheduler, and registers a job. The first run
occurs after the interval; it is not immediate. A start that creates the schedule
or changes its interval or `enabled` writes one `AGENT_SCHEDULE_UPDATED` audit
event in the same commit (#216). Stop only pauses the user's scheduler, so resuming
with the same interval writes no such event; pause and resume are USER-scope
`kill_switch_events` rows.

`POST /agent/scheduler/{schedule_id}/stop` disables scheduling for the user and
removes that user's in-memory jobs. In-flight cycles are not forcibly stopped.
Any owner, `VIEWER` included, may stop: pausing only reduces risk.

### Celery boundary

APScheduler calls `dispatch_agent_schedule()` or
`dispatch_scheduled_cycles()`. `_dispatch_once()` uses a Redis `SET NX` key
for the current interval slot, preventing multiple API instances from queuing
the same job. Celery workers call:

- `run_agent_schedule_task(schedule_id)`
- `run_scheduled_cycles_task()`

Each task creates an async execution context and disposes the SQLAlchemy
engine afterward.

### Swagger scheduler test sequence

The scheduler is not a single-process feature. A successful Swagger test
requires the API process, PostgreSQL, Redis, a Celery worker, Alpaca
credentials, and an available LLM provider.

#### Option A: Docker Compose

From the repository root, create or update the root `.env` with at least:

```dotenv
POSTGRES_USER=
POSTGRES_PASSWORD=
POSTGRES_DB=agentic_paper_trader
DATABASE_URL=
JWT_SECRET=replace-with-a-long-random-secret
CREDENTIAL_ENCRYPTION_KEY=replace-with-a-valid-fernet-key
ALPACA_API_KEY=your-paper-key
ALPACA_API_SECRET=your-paper-secret
LLM_PROVIDER=ollama
OLLAMA_MODEL=llama3.1
SCHEDULER_ENABLED=false
```

Then start the services:

```powershell
docker compose up -d --build
docker compose ps
```

The `backend`, `celery-worker`, `postgres`, and `redis` services should be
running/healthy. Ensure the local Ollama server is running and has the
configured model. Open `http://localhost:8000/docs`.

#### Option B: Run API locally

Start infrastructure first:

```powershell
docker compose up -d postgres redis
```

Run the API from the `backend` directory with the backend interpreter:

```powershell
backend\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

Run a Celery worker in a second terminal:

```powershell
backend\.venv\Scripts\celery.exe -A app.celery_app:celery_app worker --loglevel=info --pool=solo
```

For this local mode, use `REDIS_URL=redis://localhost:6379/0`,
`OLLAMA_BASE_URL=http://localhost:11434`, and a local PostgreSQL URL. Do not
use the Compose hostname `redis` or `postgres` from a host process.

When the API and worker run inside Compose, the Compose default is
`OLLAMA_BASE_URL=http://host.docker.internal:11434`, which reaches Ollama
running on the Windows host. Confirm that the local Ollama server is running
and that `ollama list` includes the configured model.

#### Swagger request order

1. `GET /health` — confirms the API process is alive.
2. `GET /health/db` — confirms PostgreSQL.
3. `POST /auth/register` — create a user, then promote it to `OPERATOR` or
   `ADMIN` in SQL (new users are `VIEWER`, which gets `403` on steps 7 and 9).
4. `POST /auth/login` — copy `access_token`.
5. Click **Authorize** in Swagger and enter `Bearer <access_token>`.
6. `POST /accounts/alpaca` — connect valid Alpaca paper credentials, unless
   using the development-only server credential fallback.
7. `POST /agent/cycles/run` — creates or uses the default agent. This is a
   useful non-scheduled smoke test for database, Alpaca, and LLM connectivity.
8. Use the returned `agent_id` from the cycle response.
9. `POST /agent/scheduler/start` with:

   ```json
   {
     "agent_id": "<agent-id>",
     "interval_minutes": 1
   }
   ```

10. Wait at least one minute. The first scheduled run occurs after the
    interval; starting the schedule does not immediately execute a cycle.
11. `GET /agent/scheduler/status` — inspect `running`, `next_run_time`,
    `schedules`, and `recent_cycles`.
12. `GET /agent/scheduler/logs?schedule_id=<schedule-id>` — inspect tick
    results. `COMPLETED` means the worker ran the tick; `SKIPPED` includes
    reasons such as `market_closed`, `kill_switch_enabled`,
    `no_enabled_agents`, or `owner_not_operator`.
13. If the cycle produces a BUY/SELL proposal under `REQUIRED` approval mode,
    call `GET /agent/approvals/pending`, then approve or reject it.
14. Stop the schedule with
    `POST /agent/scheduler/{schedule_id}/stop`.

The schedule-start endpoint only registers the APScheduler job. APScheduler
then uses Redis to acquire an interval deduplication key and enqueue a Celery
task. The Celery worker executes `run_agent_schedule_task`, which loads the
schedule again from PostgreSQL before running `run_scheduled_cycles`. Therefore
all three layers must be available: scheduler process, Redis, and worker.

#### Interpreting common failures

| Symptom | Meaning | Fix |
|---|---|---|
| `503 Scheduler service is not running` from schedule start | API lifespan did not start APScheduler or the API is shutting down | Restart API and inspect startup logs. |
| `Timeout connecting to server` from `redis.connection` | Redis is not reachable at the configured `REDIS_URL` | Start Redis, check port 6379, and ensure host mode uses `localhost` while Compose uses `redis`. |
| Schedule response is `201`, but no cycle appears | APScheduler registered the job, but Redis dispatch or Celery worker execution failed | Check Redis first, then confirm `celery-worker`/Celery worker is running. |
| `scheduler/logs` is empty | No Celery tick has completed; Redis history is written only when a worker finishes a tick | Check the API dispatch log and worker log. |
| Tick is `SKIPPED / market_closed` | Alpaca clock reports the US market is closed | Test during market hours or inspect the reason; this is intentional fail-closed behavior. |
| Tick is `FAILED / market_clock_check_failed` | Server-level `ALPACA_API_KEY` or `ALPACA_API_SECRET` is missing/invalid, or Alpaca clock is unreachable | Configure valid paper keys in the API/worker environment. |
| Cycle is absent but tick is `COMPLETED` | There were no enabled agents eligible for that tick, or the per-agent schedule was excluded from the global tick | Confirm the agent and user scheduler are enabled and inspect `recent_cycles`. |
| Cycle is `FAILED / LLM_OUTPUT_INVALID` | Both the original and one repair LLM response failed schema validation | Inspect the cycle's `llm_raw_response`; no order is submitted. |

The pasted failure with `Job "dispatch_agent_schedule"` and
`redis.exceptions.TimeoutError: Timeout connecting to server` occurs at step 10,
before Celery enqueueing and before any agent cycle starts. The schedule row
may already exist in PostgreSQL, but no scheduled cycle can run until the API
can reach Redis.

---

## 12. API endpoint inventory

### Health and application

- `GET /` redirects to Swagger.
- `GET /health` is a no-database liveness check.
- `GET /health/db` executes `SELECT 1`.

### Authentication

- `POST /auth/register`
- `POST /auth/login`
- `POST /auth/token` (Swagger OAuth2 form)
- `GET /auth/me`

### Account vault

- `POST /accounts/alpaca`
- `GET /accounts/alpaca`
- `DELETE /accounts/alpaca`
- `POST /accounts/llm`, `GET /accounts/llm`, `DELETE /accounts/llm` (the user's own
  OpenAI/Claude key, #191)

### Market data and LLM

- `GET /market-data/bars`
- `GET /llm/health`
- `GET /llm/health?probe=true`

### Direct broker integration

Mounted under `/api/v1`:

- `GET /api/v1/broker/account`
- `GET /api/v1/broker/positions`
- `GET /api/v1/broker/snapshot/{symbol}`
- `POST /api/v1/broker/orders`
- `GET /api/v1/broker/orders`
- `GET /api/v1/broker/portfolio/history?range=1D|1W|1M|3M|1Y` (#226)
- `GET /api/v1/broker/orders/history` (#226)

The two #226 routes feed the Dashboard and only read from Alpaca; they use the
same credentials as the routes above (`get_alpaca_client`: the user's vault
keys, or the development fallback) and any login (VIEWER included):

- **Portfolio history** returns Alpaca's `GET /v2/account/portfolio/history`
  for one range (`PORTFOLIO_HISTORY_RANGES`: 1D = 5-minute points, 1W = hourly,
  1M/3M/1Y = daily; Alpaca writes one year as `1A`), with P&L not reset per day.
  Points without an equity value, and the zero-equity days before the account
  was funded, are dropped. Any other `range` is 422 with no Alpaca call.
- **Order history** returns every order of the account (`fetch_all_orders`,
  `status=all`, all pages, newest first), each with a `source`: `AGENT` when a
  `broker_orders` row of one of **this user's** cycles has its
  `client_order_id` (then `cycle_id` names the cycle), `MANUAL` when this user's
  `MANUAL_ORDER_SUBMITTED` audit event names its Alpaca id, else `EXTERNAL`
  (placed outside this app). Fills, prices and statuses are Alpaca's own, so
  they don't depend on `broker_orders` being reconciled (#215).

Alpaca errors are 502 with the key and secret redacted.

The direct order endpoint checks the kill switch, but it does not create the
`BrokerOrder` cycle-linked record used by the agent gateway. Each authorized
attempt is recorded in `audit_events` as `MANUAL_ORDER_SUBMITTED`,
`MANUAL_ORDER_BLOCKED` or `MANUAL_ORDER_FAILED` (see
[Audit event types](#audit-event-types)).

### Agent operations

- `GET /agent/kill-switch`
- `PUT /agent/kill-switch`
- `GET /agent/config` (optional `?agent_id=`; `404` when the caller has no agent, never auto-provisions; a named `agent_id` the caller doesn't own is `404 "Agent not found"`; returns the normalized watchlist)
- `PATCH /agent/config` (optional `?agent_id=`; `watchlist` and/or `approval_mode` only; returns the normalized watchlist)
- `POST /agent/cycles/run`
- `GET /agent/cycles/{cycle_id}`
- `GET /agent/approvals/pending`
- `POST /agent/approvals/{approval_id}/approve`
- `POST /agent/approvals/{approval_id}/reject`
- `POST /agent/scheduler/start`
- `POST /agent/scheduler/{schedule_id}/stop`
- `GET /agent/scheduler/status`
- `GET /agent/scheduler/logs`

All protected routes use the current-user dependency. Kill-switch mutation and
read endpoints require the `ADMIN` role. Direct broker order submission, manual
cycle runs (`POST /agent/cycles/run`), schedule starts
(`POST /agent/scheduler/start`), cycle approval/rejection, and agent-config
updates (`PATCH /agent/config`) require the `OPERATOR` or `ADMIN` role; the
role check runs before any agent provisioning, LLM or broker call. Stopping a
schedule stays open to its owner. Authenticated read endpoints, including
`GET /agent/config`, remain available to every active user. The agent-config
endpoints are owner-scoped: another user's agent returns `404`.

### Role-based access policy

| Role | Access |
|---|---|
| `VIEWER` | Read-only access to authenticated account, broker, market-data, agent-config, agent-cycle, approval, and scheduler status endpoints. |
| `AUDITOR` | Same read-only access as `VIEWER`, intended for audit and review workflows. |
| `OPERATOR` | All authenticated read access plus direct paper-order submission, manual cycle runs, schedule starts, cycle approval/rejection, and agent watchlist/approval-mode updates. Scheduled ticks skip an owner who is no longer `OPERATOR`/`ADMIN`. |
| `ADMIN` | All `OPERATOR` access plus kill-switch read/update access. |

Role checks are implemented as reusable FastAPI dependencies in
`app/auth/dependencies.py`. A deactivated user receives `401 Unauthorized`
before any role or ownership check is evaluated.

---

## 13. Complete function definition catalog

The following is a plain-language inventory of every function definition in
the backend application, including private helpers, model validators, and
async context-manager methods. Function locations are relative to `backend`.

### Application, database, and configuration

| Function | File | Simple responsibility |
|---|---|---|
| `lifespan` | `app/main.py` | Scrubs stored policy tokens, restores schedules, starts and stops APScheduler. Schema is Alembic's job (4.14), run before this process starts. |
| `root` | `app/main.py` | Redirects `/` to Swagger docs. |
| `health` | `app/main.py` | Returns API liveness without using the database. |
| `health_db` | `app/main.py` | Confirms PostgreSQL connectivity with `SELECT 1`. |
| `get_db` | `app/db/session.py` | Yields one async SQLAlchemy session per request. |
| `ensure_policy_token_scrubbed` | `app/db/schema.py` | Removes any stored `policy_token` from cycle snapshots and policy results and from approvals (idempotent startup patch, #175). |
| `utcnow` | `app/db/models.py` | Returns a timezone-aware UTC datetime. |
| `User.__init__` | `app/db/models.py` | Accepts legacy `hashed_password` input and maps it to `password_hash`. |
| `User.hashed_password` getter/setter | `app/db/models.py` | Provides compatibility access to `password_hash`. |
| `AgentConfig.validate_strategy_version` | `app/db/models.py` | Rejects an unknown registered strategy version. |
| `Settings._paper_endpoint_only` | `app/core/config.py` | Validates that configured Alpaca URL is paper-only. |
| `get_settings` | `app/core/config.py` | Returns cached environment configuration. |
| `ensure_alpaca_paper_url` | `app/core/paper_guard.py` | Refuses any non-official Alpaca paper URL. |
| `record_audit_event` | `app/audit.py` | Stages one `audit_events` row; the caller commits it with the change. |

### Shared request, response, and decision schemas

| Function | File | Simple responsibility |
|---|---|---|
| `DecisionProposal.check_quantity_for_action` | `app/schemas.py` | Requires a positive quantity for BUY/SELL and permits zero for HOLD. |
| `PolicyDecision.decision_is_consistent` | `app/schemas.py` | Ensures ALLOW/DENY, failed policies, and policy-token presence agree. |
| `ApprovedOrder.price_matches_type` | `app/schemas.py` | Requires a limit price for LIMIT orders and forbids one for MARKET orders. |
| `AgentConfigUpdate._dedupe_watchlist` | `app/schemas.py` | De-duplicates the normalized watchlist, keeping order. |
| `AgentConfigUpdate._at_least_one_field_and_no_nulls` | `app/schemas.py` | Rejects an empty agent-config update and explicit nulls. |

### Authentication and account credentials

| Function | File | Simple responsibility |
|---|---|---|
| `_ensure_within_bcrypt_limit` | `app/auth/schemas.py` | Rejects passwords longer than 72 UTF-8 bytes. |
| `UserCreate.password_within_bcrypt_limit` | `app/auth/schemas.py` | Applies the password limit during registration validation. |
| `UserLogin.password_within_bcrypt_limit` | `app/auth/schemas.py` | Applies the same limit during login validation. |
| `hash_password` | `app/auth/security.py` | Creates a bcrypt password hash. |
| `verify_password` | `app/auth/security.py` | Checks a plaintext password against a bcrypt hash. |
| `issue_token` | `app/auth/security.py` | Signs a JWT with user id, issuer, and expiry. |
| `validate_token` | `app/auth/security.py` | Decodes and verifies a JWT. |
| `refresh_token` | `app/auth/security.py` | Validates an existing JWT and issues a new one. |
| `get_current_user` | `app/auth/dependencies.py` | Extracts a bearer token, validates it, and loads the user. |
| `register` | `app/auth/router.py` | Creates a user after duplicate-email checking. |
| `login` | `app/auth/router.py` | Authenticates JSON credentials and returns a JWT. |
| `login_for_access_token` | `app/auth/router.py` | Authenticates Swagger OAuth2 form credentials. |
| `me` | `app/auth/router.py` | Returns the authenticated user. |
| `_fernet` | `app/accounts/credential_vault.py` | Builds the Fernet cipher from configuration. |
| `encrypt_credential` | `app/accounts/credential_vault.py` | Encrypts one Alpaca secret. |
| `decrypt_credential` | `app/accounts/credential_vault.py` | Decrypts one stored Alpaca secret. |
| `get_alpaca_account` | `app/accounts/credential_vault.py` | Loads the user's encrypted Alpaca row. |
| `save_alpaca_credentials` | `app/accounts/credential_vault.py` | Encrypts and inserts or updates credentials. |
| `get_decrypted_alpaca_credentials` | `app/accounts/credential_vault.py` | Decrypts credentials for immediate broker use. |
| `delete_alpaca_credentials` | `app/accounts/credential_vault.py` | Deletes the user's stored credentials. |
| `connect_alpaca_account` | `app/accounts/router.py` | Protected endpoint that saves credentials. |
| `get_alpaca_account_status` | `app/accounts/router.py` | Returns connection metadata without secrets. |
| `disconnect_alpaca_account` | `app/accounts/router.py` | Protected endpoint that revokes credentials. |

### Agent context, prompts, validation, and orchestration

| Function | File | Simple responsibility |
|---|---|---|
| `build_agent_context` | `app/agent/context.py` | Builds the sanitized market/account context sent to the LLM. |
| `get_prompt_definition` | `app/agent/prompt.py` | Loads and renders a versioned strategy prompt. |
| `get_system_prompt` | `app/agent/prompt.py` | Returns only the rendered prompt text. |
| `decision_proposal_json_schema` | `app/agent/tool_validation.py` | Exports the Pydantic JSON schema for structured LLM output. |
| `validate_decision_proposal` | `app/agent/tool_validation.py` | Parses and validates raw LLM output as a proposal. |
| `normalize_watchlist` | `app/agent/watchlist.py` | Returns the canonical watchlist (trimmed, upper-cased, de-duplicated, blanks dropped) used by the cycles, `GET`/`PATCH /agent/config` and P-005. |
| `run_agent_cycle` | `app/agent/orchestrator.py` | Runs the complete collect, reason, validate, persist, approve/execute sequence. |
| `evaluate_and_submit_cycle_trade` | `app/agent/approval.py` | Refreshes live state, evaluates policies, and submits an allowed order. |
| `persistable_policy_result` | `app/agent/approval.py` | A policy decision as a JSON-safe dict without the signed `policy_token`; every stored or returned copy goes through it (#175). |
| `reconcile_uncertain_cycle` | `app/agent/approval.py` | Resolves a cycle whose broker result was uncertain. |
| `expire_pending_approvals` | `app/agent/approval.py` | Expires old approvals and rejects their cycles. |

### Agent HTTP routes and scheduling

| Function | File | Simple responsibility |
|---|---|---|
| `get_kill_switch` | `app/agent/router.py` | Returns effective kill-switch state for an admin. |
| `update_kill_switch` | `app/agent/router.py` | Changes database kill-switch state for an admin. |
| `_get_owned_agent` | `app/agent/router.py` | Loads the caller's agent (oldest first, optionally by id and locked); shared by config and manual-cycle routes. |
| `_agent_config_detail` | `app/agent/router.py` | Builds the `/agent/config` response with the normalized watchlist. |
| `get_agent_config` | `app/agent/router.py` | Returns the caller's agent config (normalized watchlist), or `404` when there is none. |
| `update_agent_config` | `app/agent/router.py` | Applies watchlist/approval-mode changes and audits them in one commit. |
| `trigger_manual_cycle` | `app/agent/router.py` | Finds or provisions a default agent and runs a manual cycle. |
| `get_cycle_status` | `app/agent/router.py` | Loads an owned cycle and its approval. |
| `_job_id` | `app/agent/router.py` | Creates the APScheduler job id for a schedule. |
| `_schedule_read` | `app/agent/router.py` | Converts schedule and scheduler job state to an API response. |
| `_load_owned_approval` | `app/agent/router.py` | Locks and loads an approval owned by the current user. |
| `list_pending_approvals` | `app/agent/router.py` | Lists the user's pending proposals. |
| `approve_cycle_trade` | `app/agent/router.py` | Hash-checks, records, re-evaluates, and executes an approval. |
| `reject_cycle_trade` | `app/agent/router.py` | Records a human rejection and closes the cycle. |
| `start_agent_schedule` | `app/agent/router.py` | Persists/enables a schedule and registers its job. |
| `stop_agent_schedule` | `app/agent/router.py` | Disables the user's scheduling and removes jobs. |
| `get_scheduler_status` | `app/agent/router.py` | Reports jobs, schedules, recent cycles, and recent orders. |
| `get_scheduler_logs` | `app/agent/router.py` | Returns recent Redis-backed tick summaries. |
| `_tick_history_key` | `app/agent/scheduler.py` | Builds the Redis key for tick history. |
| `_new_redis_client` | `app/agent/scheduler.py` | Creates a short-timeout Redis client. |
| `get_last_tick_status` | `app/agent/scheduler.py` | Reads the newest tick from Redis or memory fallback. |
| `get_tick_history` | `app/agent/scheduler.py` | Reads recent tick summaries, newest first. |
| `_store_tick_status` | `app/agent/scheduler.py` | Persists and trims tick history in Redis. |
| `_fetch_market_clock` | `app/agent/scheduler.py` | Uses server Alpaca credentials to read the market clock. |
| `run_scheduled_cycles` | `app/agent/scheduler.py` | Performs one global or filtered scheduled tick. |
| `finish` | `app/agent/scheduler.py` | Builds, stores, and logs a tick summary. |
| `run_agent_schedule` | `app/agent/scheduler.py` | Runs a tick for one persisted schedule if still enabled. |
| `add_agent_schedule_job` | `app/agent/scheduler.py` | Adds/replaces an APScheduler interval job. |
| `_dispatch_once` | `app/agent/scheduler.py` | Uses Redis slot locking to deduplicate enqueueing. |
| `dispatch_agent_schedule` | `app/agent/scheduler.py` | Queues one per-agent Celery task. |
| `dispatch_scheduled_cycles` | `app/agent/scheduler.py` | Queues one global Celery task. |
| `create_scheduler` | `app/agent/scheduler.py` | Creates the APScheduler instance and optional global job. |
| `_run_async` | `app/agent/tasks.py` | Runs an async coroutine and disposes the DB engine. |
| `run_and_dispose` | `app/agent/tasks.py` | Inner cleanup wrapper used by `_run_async`. |
| `run_scheduled_cycles_task` | `app/agent/tasks.py` | Celery entry point for global scheduled cycles. |
| `run_agent_schedule_task` | `app/agent/tasks.py` | Celery entry point for one schedule. |

### LLM clients

| Function | File | Simple responsibility |
|---|---|---|
| `LLMClient.generate` | `app/llm/base.py` | Abstract provider-neutral text-generation contract. |
| `LLMClient.health_check` | `app/llm/base.py` | Abstract provider/model availability contract. |
| `create_llm_client` | `app/llm/factory.py` | Creates OpenAI, Ollama or Anthropic from settings (Anthropic imported lazily). |
| `configured_model` | `app/llm/factory.py` | Returns the configured provider's model id without reading keys. |
| `get_llm_client` | `app/llm/factory.py` | Returns a cached provider client. |
| `OllamaClient.__init__` | `app/llm/ollama_client.py` | Stores Ollama URL and model. |
| `OllamaClient.generate` | `app/llm/ollama_client.py` | Calls Ollama `/api/chat` without streaming. |
| `OllamaClient.health_check` | `app/llm/ollama_client.py` | Checks Ollama reachability and installed model. |
| `DECISION_JSON_SCHEMA` | `app/llm/decision_schema.py` | Provider-neutral decision schema used for structured output by the OpenAI and Anthropic clients (imports no SDK). |
| `OpenAIClient.__init__` | `app/llm/openai_client.py` | Requires an API key and stores it with the model; an SDK client is created per call. |
| `OpenAIClient.generate` | `app/llm/openai_client.py` | Calls chat completions with strict structured JSON output; a refusal's text is returned as the (invalid) answer, so it is recorded in the cycle's raw response. An API error raises a `RuntimeError` naming only its type and HTTP status; the type, status, error code/type/param and request id are logged server-side, while the provider's message and body are never logged or returned. |
| `OpenAIClient.health_check` | `app/llm/openai_client.py` | Lists OpenAI models and checks availability; on failure the detail names only the exception type. |
| `AnthropicClient.__init__` | `app/llm/anthropic_client.py` | Requires an API key and stores the model. |
| `AnthropicClient.generate` | `app/llm/anthropic_client.py` | Calls the Messages API with structured JSON output; returns the text blocks. An API error raises a `RuntimeError` naming only its type and HTTP status; the type, status and request id are logged server-side, while the provider's body is never logged or returned. |
| `AnthropicClient.health_check` | `app/llm/anthropic_client.py` | Retrieves the model and checks reachability/availability. |
| `llm_health` | `app/llm/router.py` | Echoes configuration or performs an active LLM probe. |

### Alpaca broker integration

| Function | File | Simple responsibility |
|---|---|---|
| `_optional_decimal` | `app/broker/alpaca.py` | Converts optional API numbers to Decimal. |
| `AlpacaClient.__init__` | `app/broker/alpaca.py` | Configures a paper-only async Alpaca client. |
| `AlpacaClient._get_client` | `app/broker/alpaca.py` | Lazily creates/reuses an HTTP client. |
| `AlpacaClient.close` | `app/broker/alpaca.py` | Closes an HTTP client owned by the wrapper. |
| `AlpacaClient.__aenter__` | `app/broker/alpaca.py` | Supports async context-manager entry. |
| `AlpacaClient.__aexit__` | `app/broker/alpaca.py` | Supports async context-manager cleanup. |
| `AlpacaClient.get_account` | `app/broker/alpaca.py` | Fetches account cash/equity/buying-power data. |
| `AlpacaClient.get_positions` | `app/broker/alpaca.py` | Fetches open positions. |
| `AlpacaClient.get_bars` | `app/broker/alpaca.py` | Fetches raw market bars from Alpaca data API. |
| `AlpacaClient.get_market_snapshot` | `app/broker/alpaca.py` | Gets bars and computes current indicators. |
| `AlpacaClient.submit_order` | `app/broker/alpaca.py` | Sends a paper order and maps the response. |
| `AlpacaClient.get_orders` | `app/broker/alpaca.py` | Fetches one page of paper orders (optional `after`/`until`/`direction`). Notional orders parse with `qty` null and `notional` set (#177). |
| `AlpacaClient.get_order_by_client_order_id` | `app/broker/alpaca.py` | Finds one Alpaca order by idempotency key. |
| `AlpacaClient.get_portfolio_history` | `app/broker/alpaca.py` | Reads the account's equity over one dashboard range (#226). |
| `fetch_all_orders` | `app/broker/alpaca.py` | Pages through every matching order (500 per request); raises `ValueError` (fail closed) if completeness can't be shown. |
| `get_order_by_client_id` | `app/broker/gateway.py` | Finds one local `BrokerOrder`. |
| `submit_approved_order` | `app/broker/gateway.py` | Verifies the policy token (#123), enforces gateway checks, persists, submits, and maps order state. |
| `reconcile_order` | `app/broker/reconcile.py` | Updates a local order from Alpaca truth. |
| `get_alpaca_client` | `app/broker/router.py` | Resolves encrypted user credentials or dev-only fallback. |
| `get_account_summary` | `app/broker/router.py` | Returns Alpaca account data. |
| `get_open_positions` | `app/broker/router.py` | Returns Alpaca positions. |
| `get_market_snapshot` | `app/broker/router.py` | Returns price and technical indicators. |
| `place_paper_order` | `app/broker/router.py` | Directly submits a paper order after kill-switch check; audits every attempt. |
| `_audit_manual_order` | `app/broker/router.py` | Writes and commits one `MANUAL_ORDER_*` audit event. |
| `_without_credentials` | `app/broker/router.py` | Redacts the Alpaca key and secret from a broker error message. |
| `get_portfolio_history` | `app/broker/router.py` | `GET /broker/portfolio/history`: one range of equity history (#226). |
| `get_order_history` | `app/broker/router.py` | `GET /broker/orders/history`: every order with its source (#226). |
| `_agent_order_cycles` / `_manual_order_ids` | `app/broker/router.py` | Resolve an order's source from this user's `broker_orders` rows and manual-order audit events. |
| `get_orders_list` | `app/broker/router.py` | Returns Alpaca order history. |

### Market data and indicators

| Function | File | Simple responsibility |
|---|---|---|
| `_is_rate_limited` | `app/market_data/alpaca_client.py` | Detects Alpaca HTTP 429 errors. |
| `MarketDataCollector.__init__` | `app/market_data/alpaca_client.py` | Requires server Alpaca credentials and builds SDK client. |
| `MarketDataCollector.fetch_latest_bars` | `app/market_data/alpaca_client.py` | Concurrently fetches and optionally validates watchlist bars. |
| `MarketDataCollector.fetch_latest_bars._fetch_single_symbol` | `app/market_data/alpaca_client.py` | Fetches/parses one symbol's bars. |
| `MarketDataCollector._get_bars_with_retry` | `app/market_data/alpaca_client.py` | Retries rate-limited SDK requests. |
| `create_market_data_collector` | `app/market_data/alpaca_client.py` | Builds a collector from settings. |
| `calculate_indicators` | `app/market_data/indicators.py` | Validates prices and calculates RSI-14/SMA-20/SMA-50. |
| `get_bars` | `app/market_data/router.py` | Protected API endpoint for latest OHLCV bars. |
| `MarketDataValidationError.__init__` | `app/market_data/validation.py` | Stores symbol, reason code, and readable validation error. |
| `_parse_timestamp` | `app/market_data/validation.py` | Parses an OHLCV timestamp. |
| `validate_ohlcv_bars` | `app/market_data/validation.py` | Rejects malformed, unordered, or unsafe bars. |

### Risk, controls, and policy helpers

| Function | File | Simple responsibility |
|---|---|---|
| `AllocationResult` data flow | `app/risk/allocation.py` | Holds exposure calculation results. |
| `check_maximum_allocation` | `app/risk/allocation.py` | Checks projected symbol exposure against its cap. |
| `check_sufficient_cash` | `app/risk/cash_reserve.py` | Checks order cost after cash reserve. |
| `fetch_cash_and_equity_for` | `app/risk/cash_reserve.py` | Reads cash/equity from an Alpaca client. |
| `validate_cash_reserve` | `app/risk/cash_reserve.py` | Fetches cash and fails closed on errors. |
| `execute_with_cash_check` | `app/risk/cash_reserve.py` | Submits only after the cash check passes. |
| `trading_day` | `app/risk/daily_limits.py` | Converts a timestamp to the US/Eastern trading date. |
| `trading_day_start` | `app/risk/daily_limits.py` | Midnight US/Eastern at the start of that trading day. |
| `_parse_timestamp` | `app/risk/daily_limits.py` | Parses and validates an order timestamp. |
| `count_orders_today` | `app/risk/daily_limits.py` | Counts all submitted orders for the current trading day. |
| `daily_pnl_pct` | `app/risk/daily_limits.py` | Calculates current equity change from previous equity. |
| `execute_with_allocation_check` | `app/risk/execution.py` | Submits only after allocation validation. |
| `get_kill_switch_control` | `app/risk/kill_switch.py` | Loads the global DB control row. |
| `is_kill_switch_enabled` | `app/risk/kill_switch.py` | Combines environment and DB kill-switch state. |
| `set_kill_switch` | `app/risk/kill_switch.py` | Creates or updates the DB kill-switch row. |
| `_parse_dt` | `app/risk/market_hours.py` | Parses optional clock timestamps. |
| `parse_clock` | `app/risk/market_hours.py` | Converts Alpaca clock JSON to `MarketClock`. |
| `fetch_market_clock` | `app/risk/market_hours.py` | Calls Alpaca's `/v2/clock` endpoint. |
| `fetch_market_clock_for` | `app/risk/market_hours.py` | Reads the clock through an existing Alpaca client. |
| `check_market_open` | `app/risk/market_hours.py` | Allows execution only while the market is open. |
| `validate_market_hours` | `app/risk/market_hours.py` | Fetches clock data and fails closed on errors. |
| `execute_with_market_hours_check` | `app/risk/market_hours.py` | Submits only when market-hours validation passes. |
| `PolicyContext.action` | `app/risk/policies.py` | Returns the proposal action. |
| `PolicyContext.symbol` | `app/risk/policies.py` | Returns the proposal symbol as text. |
| `PolicyContext.order_value` | `app/risk/policies.py` | Calculates price multiplied by quantity. |
| `_eval` | `app/risk/policies.py` | Creates a PASS/FAIL policy evaluation with evidence. |
| `_na` | `app/risk/policies.py` | Creates a not-applicable evaluation. |
| `p001_paper_only` | `app/risk/policies.py` | Enforces paper-only execution. |
| `p002_kill_switch` | `app/risk/policies.py` | Enforces the global kill switch. |
| `p003_market_open` | `app/risk/policies.py` | Enforces open market hours. |
| `p004_fresh_data` | `app/risk/policies.py` | Enforces the ten-minute data-age limit. |
| `p005_allowlist` | `app/risk/policies.py` | Enforces the watchlist symbol allowlist. |
| `p007_max_allocation` | `app/risk/policies.py` | Enforces BUY symbol exposure limit. |
| `p008_available_cash` | `app/risk/policies.py` | Enforces cash reserve for BUYs. |
| `p009_sell_ownership` | `app/risk/policies.py` | Prevents selling more shares than owned. |
| `p010_open_order_conflict` | `app/risk/policies.py` | Prevents conflicting open orders. |
| `p011_daily_loss` | `app/risk/policies.py` | Enforces the daily loss threshold. |
| `p012_max_orders_per_day` | `app/risk/policies.py` | Enforces the daily order-count threshold. |
| `sign_policy_token` | `app/risk/policies.py` | HMAC-SHA256 over `version\|symbol\|action\|quantity\|evaluated_at`, keyed by `JWT_SECRET`. |
| `policy_token_is_valid` | `app/risk/policies.py` | Constant-time check that a token is genuine, for exactly this order, and not stale (#123). |
| `_policy_token` | `app/risk/policies.py` | Creates an HMAC proof for an allowed proposal (via `sign_policy_token`). |
| `evaluate_policies` | `app/risk/policies.py` | Runs all policies and returns ALLOW or DENY with evidence. |

---

## 14. Current limitations and behavior to remember

1. **Paper only:** The URL guard and account constraints are designed to make
   live-money Alpaca execution unavailable.
2. **No raw-bar database history:** Bars are fetched from Alpaca and summarized
   into cycle snapshots; they are not separately persisted.
3. **No dedicated decision table:** `AgentCycle.proposal_json` is the current
   decision record.
4. **Audit events are write-only so far:** `audit_events` records agent-config
   changes and manual override orders, but no endpoint or UI reads it yet; the
   audit page reads cycles.
5. **Direct broker orders differ from agent orders:** The direct broker endpoint
   checks the kill switch but does not create a cycle-linked `BrokerOrder`;
   it records each attempt in `audit_events` instead.
6. **Scheduler market-clock credentials:** Scheduler clock checks use server
   `ALPACA_*` settings, while user-triggered order execution uses the user's
   encrypted account credentials.
7. **Default-agent provisioning:** A manual cycle without an agent can
   provision a demo account row with placeholder ciphertext. Real execution
   still requires valid connected credentials that can be decrypted.
8. **Database migrations:** Startup table creation is used instead of Alembic.
9. **Policy token scope:** The gateway verifies the token's HMAC and age
   (#123). The token covers symbol, side, quantity and evaluation time, not the
   order type or limit price (agent orders are always `MARKET`/`DAY`). It is
   keyed by `JWT_SECRET`, so changing that secret also invalidates tokens in
   flight (they live at most 60 seconds). The manual order ticket
   (`POST /api/v1/broker/orders`) never had a token and is unchanged.
10. **Invalid LLM output:** After one repair attempt, invalid output ends the
    cycle as `FAILED` with `LLM_OUTPUT_INVALID`; it is not converted into HOLD.
11. **Inactive users:** The current JWT dependency confirms that a user exists,
    but does not currently enforce `is_active=False` as an authentication
    rejection.

---

## 15. Tests and validation

Backend tests live in [backend/tests](tests). Useful focused commands from the
repository root are:

```powershell
backend\.venv\Scripts\python.exe -m pytest backend\tests\test_agent_orchestrator.py backend\tests\test_policies.py -q
backend\.venv\Scripts\python.exe -m pytest backend\tests\test_scheduler.py -q
backend\.venv\Scripts\python.exe -m pytest backend\tests\test_broker_gateway.py backend\tests\test_broker_reconcile.py -q
```

The complete backend quality commands are:

```powershell
cd backend
ruff check app tests
mypy
pytest
```
