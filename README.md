# Agentic Paper Trader

An autonomous software engineering framework connecting Large Language Models (LLMs) to financial paper trading sandbox APIs via validated JSON decisions, deterministic risk policies, and full audit logging.

> **Running it locally?** See [RUNNING.md](RUNNING.md) for a tested, full-stack quickstart (frontend + backend + PostgreSQL).

## The Problem
| The Human Retail Problem | The AI Problem |
|---|---|
| Many retail day-traders lose money due to emotional trading and lack of systematic risk management. | LLMs are generative and probabilistic: they hallucinate numbers, miscalculate portfolio math, and suffer catastrophic errors if allowed to trade unchecked. |
| Real-time market data is overwhelming; retail investors lack the tools to track indicators, news, and positions simultaneously. | No existing consumer tool bridges natural-language reasoning with zero-trust safety checks. |

## The Vision
**Democratized, autonomous and transparent wealth intelligence.**

- **Long-term vision:** a fully self-driving, personal hedge-fund engine for everyday individuals.
- **Multimodal:** an autonomous agent that reads earnings-call transcripts and live price action simultaneously.
- **Explainable AI:** every transaction is fully transparent, giving everyday people institutional-grade risk discipline.

## Architecture: Three Layers

**Layer 1 — Context (code only).** Real 5-minute IEX price bars from Alpaca, plus
pre-calculated indicators (14-period RSI, 20- and 50-period SMA, MACD, 14-period ATR,
relative volume and a trend regime), and the live paper account: cash, positions, open
orders and the market clock.

**Layer 2 — Probabilistic reasoning (the agent).** The LLM (local Ollama, or Claude or
OpenAI with schema-forced output) weighs that context against the selected strategy and
returns one JSON decision: `{symbol, action: BUY|SELL|HOLD, quantity, reasoning}`. Code
validates it; one repair re-prompt, then the cycle fails as `LLM_OUTPUT_INVALID`.

**Layer 3 — Deterministic execution and safety boundary.** Before any order, code re-reads
the live account and runs eleven hardcoded risk policies (P-001…P-012: paper account only,
kill switch, market hours, data freshness, watchlist, per-symbol allocation ≤ 10% of equity,
cash reserve, no shorting, no duplicate open order, daily loss limit, daily order cap). Any
failure denies the trade. Only allowed trades reach the broker gateway, which submits them to
the Alpaca **paper** API.

## Core Features
- Deterministic technical analysis: indicators computed in Python/Pandas, never by the model.
- Structured decisions: the model returns one typed JSON proposal (BUY, SELL or HOLD); there is
  no native tool calling.
- Safety and risk guardrails: hardcoded policies, approval modes (OBSERVE_ONLY, REQUIRED with
  human approval, AUTO) and an admin kill switch.
- Full observability: a PostgreSQL audit trail of every cycle (snapshot, prompt, reasoning,
  policy results, approval, broker outcome) and a Next.js dashboard.

## Versioning and testing

Strategy versions identify immutable system prompts. Each agent config selects a registered ID
(`S-001`…`S-007`, or `DYNAMIC`, which picks one per cycle from data quality, regime and relative
volume; chosen in Settings); the ORM rejects unknown IDs when a config is created or updated, and
the cycle runner resolves that ID before invoking the LLM. To change strategy behavior, add a new
entry (for example, `S-008`) in `backend/app/agent/prompt.py` and explicitly move agents to it.
Do not edit an existing version's prompt in place: completed cycles retain the prompt and
snapshot used to produce their decisions.

Each cycle's saved `snapshot_json` includes the selected strategy version and the current
deterministic risk-policy version (`POLICY_VERSION`). These are distinct: changing the prompt
does not change risk rules. The policy version is a ruleset stamp; whether the policies actually
ran is recorded per cycle (`policy_decision` and `policy_result_json`): AUTO runs them once before
submitting, REQUIRED runs a preview and then the binding check on approval, and HOLD and
OBSERVE_ONLY cycles run none.
Snapshots also record model-input observability: context and system-prompt character counts,
approximate input tokens, symbols and bars used, and account-data status. These measurements
support context-window tuning without adding bookkeeping fields to the model prompt.
`AgentConfig.version` is not the strategy version and is not currently used for optimistic
concurrency.

Run focused tests from the repository root:

```powershell
backend\.venv\Scripts\python.exe -m pytest backend\tests\test_agent_orchestrator.py backend\tests\test_policies.py -q
```

The orchestrator tests verify prompt lookup, rejection of unknown strategy IDs, propagation of
the chosen prompt to the LLM, and persistence of strategy/policy version metadata. The policy
tests exercise deterministic safety rules independently of the LLM. Orchestrator integration
tests use the isolated PostgreSQL test database configured by `TEST_DATABASE_URL` (or derived
from `DATABASE_URL` with a `_test` suffix); never point it at production. Schema changes are
managed with Alembic (`backend/migrations/`); run `alembic upgrade head` from `backend/` to
apply them (Docker/Compose and Render do this automatically via `backend/entrypoint.sh`).

## Scheduler architecture and testing

There are two ways to schedule cycles:

- **Global interval:** `SCHEDULER_ENABLED=true` starts a global job at
  `SCHEDULER_INTERVAL_MINUTES` (default: 15). Each tick processes enabled agents that do not
  have an individual schedule.
- **Per-agent interval:** the `POST /agent/scheduler/start` endpoint (OPERATOR or ADMIN) accepts
  `{"agent_id":"<uuid>","interval_minutes":5}`. It creates/updates a recurring schedule for
  that user's enabled agent. The first run is after the requested interval, not immediately.
  Schedules are stored in PostgreSQL and restored at app startup. Stop one with
  `POST /agent/scheduler/{schedule_id}/stop`.

Both jobs check the kill switch and Alpaca market clock before running a cycle. Poll the
authenticated `GET /agent/scheduler/status` endpoint to see active schedules, next run times,
the latest shared tick summary, and recent scheduled cycles. Tick summaries are shared through
Redis; cycle, approval, and broker-order records remain in PostgreSQL.
Use authenticated `GET /agent/scheduler/logs` to inspect up to 50 recent interval results
(including `SKIPPED` results such as `market_closed`); pass `schedule_id` to filter to one
schedule or `limit` to choose 1–100 entries. Redis retains the last 100 tick results per
scheduler/schedule for up to 30 days.

The global kill switch is available at `GET /agent/kill-switch` and `PUT /agent/kill-switch`
with `{"enabled":true,"reason":"..."}` (a reason is required to turn it on) or
`{"enabled":false}`. Both endpoints require the `ADMIN` role. Every change is logged with its
reason; `GET /agent/kill-switch/events` lists the history.
Its API-managed state is stored in PostgreSQL and applies to all scheduled cycles and trade
policy checks. The execution gateway and direct `POST /api/v1/broker/orders` endpoint both
enforce the switch immediately before order submission.
`KILL_SWITCH_ENABLED=true` in the environment remains a force-on override for everyone and
cannot be disabled through the API. Scheduler tick history is stored in Redis, while cycle and
trade history remains in PostgreSQL.

Scheduled cycles respect the agent's approval mode:

- `OBSERVE_ONLY` saves proposals without trading.
- `REQUIRED` saves BUY/SELL proposals as pending approvals; no order is submitted until
  a user approves. Approving re-checks current account, market, and deterministic risk
  policies before any paper order is submitted.
- `AUTO` runs current account, market, and deterministic risk-policy checks and submits
  an order to Alpaca paper only if policies allow it.

Manual cycles follow the same approval-mode rules.
Before a new cycle starts, any cycle left in `RECONCILING` is checked against Alpaca using its
persisted client order ID. The agent stays blocked if the broker outcome is still unknown.

Approval endpoints for pending proposals:

- `GET /agent/approvals/pending` lists pending proposals.
- `POST /agent/approvals/{approval_id}/approve` records approval and re-checks current
  policies before attempting execution; `POST /agent/approvals/{approval_id}/reject` rejects it.

Automatic submission is restricted to a connected paper account and the official Alpaca
paper API endpoint; a policy failure blocks submission. `GET /agent/cycles/{cycle_id}` and
the scheduler status response show cycle state and any broker order/fill state. `.env`
Alpaca keys are used for scheduler market-hours checks; order execution uses the user's
connected, encrypted paper-account credentials.

Run one-off cycles immediately with `POST /agent/cycles/run`; that is separate from starting
a recurring schedule. With the default `SCHEDULER_EXECUTOR=celery`, scheduled ticks are
dispatched through Celery to workers using Redis; when running multiple API instances,
Redis-based interval deduplication prevents each instance from enqueueing the same scheduled
tick. With `SCHEDULER_EXECUTOR=inline` (used in production, which has no paid worker) the API
process runs each tick itself. Cycle, approval, and broker-order outcomes remain
persisted in PostgreSQL.

Run the scheduler tests from the repository root:

```powershell
backend\.venv\Scripts\python.exe -m pytest backend\tests\test_scheduler.py -q
```

These are isolated unit tests: database sessions, market clock responses, and cycle execution
are mocked. They verify enabled-agent selection, scheduled trigger values, closed-market and
kill-switch skips, agent-level failure isolation, interval creation, and start/stop/status API
behavior. Paper-order policy tests mock Alpaca and verify that denied proposals do not submit.
They do not make live broker calls. To smoke-test, start a per-agent schedule from `/docs`,
poll `/agent/scheduler/status`, then inspect the cycle and approval endpoints. Ensure database
access and valid Alpaca market-data credentials are configured. Keep the interval at least
1 minute; one backend worker/instance is required.

## Tech Stack
- Language: Python 3.11+ (backend), TypeScript (frontend)
- API: FastAPI, Pydantic v2
- Broker integration: Alpaca Paper Trading API through an async httpx client (account,
  positions, orders, clock); alpaca-py for historical bars
- Market data / math: Pandas
- LLM / agent reasoning: a provider factory with local Ollama (default `llama3.1`), Anthropic
  Claude or OpenAI (`LLM_PROVIDER`); users can also connect their own Claude or OpenAI key
- Scheduling: APScheduler in the API, with a Celery worker and Redis, or inline
- Database: PostgreSQL 16, async SQLAlchemy 2, Alembic migrations
- Frontend: Next.js 15 (App Router), React 19, Tailwind CSS v4, Recharts
- Testing: pytest on real PostgreSQL (including an illegal-order suite that asserts zero broker
  submits), Vitest
- DevOps: Docker & Docker Compose
- CI/CD: GitHub Actions (CI on every pull request to `main`; Vercel and Render deploy `main`)

## Deployment

| Part | Platform | URL |
|---|---|---|
| Backend (FastAPI) | Render | https://agentic-paper-trader.onrender.com |
| Frontend (Next.js) | Vercel | https://agentic-paper-trader.vercel.app |
| Database (Postgres) | Supabase | n/a |

- API docs: [/docs](https://agentic-paper-trader.onrender.com/docs)
- Health check: [/health/db](https://agentic-paper-trader.onrender.com/health/db)

> The backend runs on Render's free tier, so the first request after inactivity can take ~50 seconds to wake up.

### Backend on Render
- Runtime: Docker
- Root directory: `backend`
- Health check path: `/health`

Environment variables (set in Render → Environment; **never commit values**): see the
[Deployment & Operations runbook](docs/deployment.md) for the full inventory (names only),
the post-deploy smoke check, the merge window, the kill switch and rollback.

### Frontend on Vercel
- Root directory: `frontend`
- Env var: `NEXT_PUBLIC_API_BASE_URL=https://agentic-paper-trader.onrender.com`
