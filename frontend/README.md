# Agentic Paper Trader — Frontend

Operator console for the autonomous LLM paper-trading agent. Built with
**Next.js 15** (App Router, TypeScript), **React 19**, **Tailwind CSS v4** and
**Recharts**.

Pages: sign-in (login, register, forgot and reset password), the Dashboard
(equity chart, holdings, purchase and sale history, recent decisions), Market
(price and indicator charts), Approvals (pending trades with a policy preview),
Positions (open positions, open orders, a manual paper-order ticket), the Audit
Trail (each cycle's snapshot, reasoning, policy results, approval and broker
outcome) and Settings (Alpaca and AI provider keys, agent configuration,
strategy, replay, Trigger Now, the autonomous schedule and the kill switch).
Every page except sign-in needs the backend: start it first (see
[`RUNNING.md`](../RUNNING.md)).

## Prerequisites

- **Node.js 20 or newer** (developed on Node 22). Check with `node -v`.
- **npm 10+** (bundled with Node). Check with `npm -v`.

> Windows note: run the commands below from PowerShell, Git Bash, or the VS Code
> terminal. All commands are the same across platforms.

## 1. Install dependencies

From this `frontend/` directory:

```bash
npm install
```

## 2. Run the app locally (development)

```bash
npm run dev
```

Then open **http://localhost:3000**. The dev server hot-reloads on file changes.

To use a different port:

```bash
npm run dev -- -p 3001
```

The backend's CORS allow-list contains only `http://localhost:3000` by default, so
on another port (or on `127.0.0.1`) every API call fails with "Failed to fetch"
until you add that origin to `CORS_ALLOWED_ORIGINS` in `backend/.env`.

## 3. Production build & run

Build an optimized production bundle and serve it:

```bash
npm run build
npm run start          # serves the build on http://localhost:3000
```

## 4. Lint

```bash
npm run lint
```

## 5. Test

Unit and component tests run on Vitest:

```bash
npm test               # run once
npm run test:watch     # watch mode
npm run test:coverage  # with coverage (what CI runs)
```

## Environment configuration

The API client reads the backend base URL from `NEXT_PUBLIC_API_BASE_URL`
(defaults to `http://localhost:8000`). To override it, copy the example file:

```bash
cp .env.example .env.local   # then edit NEXT_PUBLIC_API_BASE_URL
```

`.env.local` is git-ignored; `.env.example` is committed as the template.

## Available scripts

| Command              | Description                                   |
| -------------------- | --------------------------------------------- |
| `npm run dev`        | Start the development server (hot reload).    |
| `npm run build`      | Create an optimized production build.         |
| `npm run start`      | Serve the production build (run build first). |
| `npm run lint`       | Run ESLint (Next.js config).                  |
| `npm run typecheck`  | Type-check with `tsc --noEmit`.               |
| `npm test`           | Run the unit test suite (Vitest).             |
| `npm run test:watch` | Run tests in watch mode.                       |
| `npm run test:coverage` | Run the tests with coverage.               |

## Project structure

```
frontend/
├─ src/
│  ├─ app/
│  │  ├─ layout.tsx            # Root layout
│  │  ├─ globals.css           # Tailwind v4 + design-system theme tokens (@theme)
│  │  ├─ (app)/                # Signed-in pages: sidebar + header shell, auth guard
│  │  │  ├─ page.tsx           # Dashboard
│  │  │  ├─ market/            # Price & indicator charts
│  │  │  ├─ approvals/         # Pending trades (REQUIRED mode)
│  │  │  ├─ positions/         # Positions, open orders, manual order ticket
│  │  │  ├─ audit/             # Audit trail (cycle timeline)
│  │  │  └─ settings/          # Keys, agent config, strategy, schedule, kill switch
│  │  └─ (auth)/               # login, register, forgot-password, reset-password
│  ├─ components/
│  │  ├─ header.tsx, sidebar.tsx, auth-guard.tsx, icons.tsx
│  │  ├─ dashboard/ market/ approvals/ positions/ audit/ settings/ auth/
│  │  │                        # One "use client" view per page, plus its cards
│  │  ├─ observability/        # LLM health pill, scheduler activity
│  │  └─ ui/                   # Shared badges, stat cards, tables, refresh toggle
│  └─ lib/                     # React-free logic and typed API wrappers
│     ├─ api/                  # Fetch client: Bearer injection, global 401 handling
│     ├─ auth/                 # Token store (localStorage) and auth calls
│     ├─ accounts/ agent/ approvals/ broker/ market-data/ meta/ portfolio/
│     │                        # <feature>-api.ts wrappers and view helpers
│     ├─ hooks/                # Polling hook
│     ├─ nav.ts                # Navigation entries
│     └─ format.ts             # Number, money and date formatting
├─ .env.example
├─ next.config.ts
├─ package.json
├─ tsconfig.json
└─ vitest.config.ts
```

## API client (Story 0.1.2, #16)

`src/lib/api` provides a centralized fetch client with auth interceptors:

- **Request interceptor** — automatically attaches `Authorization: Bearer <token>`
  when a token is present (unless `skipAuth` is set).
- **Response interceptor** — global 401 handling: clears the stored token and
  notifies a registered handler (or emits a `window` `auth:unauthorized` event).
  A 401 from a `skipAuth` request (e.g. a failed login) is treated as a
  credentials error, so it does **not** clear the session or fire the handler.

```ts
import { api, login, logout } from "@/lib/api";

await login({ email, password });                // POSTs /auth/login, stores the JWT
const config = await api.get("/agent/config");   // Bearer token attached
logout();                                        // clears the token
```

Pages don't call `api` directly: each feature has a typed wrapper in
`src/lib/<feature>/*-api.ts` (for example `lib/agent/agent-config-api.ts`). A 401
on any signed-in page clears the token and sends the user to `/login`.

## Notes

- `node_modules/`, `.next/`, and `.env*` (except `.env.example`) are git-ignored
  via the repository root `.gitignore`.
