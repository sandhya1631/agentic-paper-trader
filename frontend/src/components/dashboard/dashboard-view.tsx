"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import {
  getAccount,
  getOrderHistory,
  getPortfolioHistory,
  getPositions,
  isAccountNotConnected,
  type AlpacaAccount,
  type AlpacaPosition,
  type OrderHistoryItem,
  type PortfolioHistory,
  type PortfolioRange,
} from "@/lib/broker/broker-api";
import { listCycles, type AgentCycle } from "@/lib/agent/cycles-api";
import { getSchedulerStatus, type SchedulerStatus } from "@/lib/agent/scheduler-api";
import { getErrorMessage } from "@/lib/api/error-message";
import {
  formatDateTime,
  formatMoney,
  formatPercent,
  formatSignedMoney,
  signTone,
  toNumber,
} from "@/lib/format";
import { totalUnrealized } from "@/lib/portfolio/holdings";
import { DEFAULT_RANGE } from "@/lib/portfolio/portfolio-history";
import { computeTradeStats } from "@/lib/portfolio/trade-stats";
import { HoldingsCard } from "./holdings-card";
import { PortfolioChartCard } from "./portfolio-chart";
import { ClosedPositionsCard, TradeHistoryCard, TradeStatsRow } from "./trade-history";
import { StatCard } from "@/components/ui/stat-card";
import { Badge } from "@/components/ui/badge";
import { ConnectAccountNotice } from "@/components/ui/connect-account-notice";
import { AutoRefreshToggle } from "@/components/ui/auto-refresh-toggle";
import { usePolling } from "@/lib/hooks/use-polling";
import { keepLastGood, shouldStartPoll, staleDataMessage } from "@/lib/live-refresh";

const REFRESH_SECONDS = 15;

interface DashboardState {
  /** True only until the first load completes; later refreshes update in place (#164). */
  loading: boolean;
  notConnected: boolean;
  accountError: string | null;
  account: AlpacaAccount | null;
  positions: AlpacaPosition[] | null;
  cycles: AgentCycle[] | null;
  scheduler: SchedulerStatus | null;
  /** Alpaca's equity history for the selected range (#226). */
  history: PortfolioHistory | null;
  historyError: string | null;
  /** Every Alpaca order with its source (#226); the trade stats derive from it. */
  orders: OrderHistoryItem[] | null;
  ordersError: string | null;
  /** When the data on screen was last fully refreshed (epoch ms). */
  updatedAt: number | null;
  /** The last refresh failed, so older data is still on screen. */
  stale: boolean;
}

const INITIAL: DashboardState = {
  loading: true,
  notConnected: false,
  accountError: null,
  account: null,
  positions: null,
  cycles: null,
  scheduler: null,
  history: null,
  historyError: null,
  orders: null,
  ordersError: null,
  updatedAt: null,
  stale: false,
};

export function DashboardView() {
  const [state, setState] = useState<DashboardState>(INITIAL);
  const [live, setLive] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [range, setRange] = useState<PortfolioRange>(DEFAULT_RANGE);
  const [switchingRange, setSwitchingRange] = useState(false);
  // Read by load() at request time, so a poll always asks for the range on screen.
  const rangeRef = useRef<PortfolioRange>(DEFAULT_RANGE);
  const latestLoad = useRef(0);
  // When the outstanding refresh started (null when none): a poll tick skips while it is
  // younger than the age limit, so a refresh slower than the interval still lands, and
  // supersedes it after that, so a request that never settles cannot stop the polling.
  const inFlightSince = useRef<number | null>(null);

  // Refreshes keep the page mounted and swap the values in place (#164).
  const load = useCallback(async () => {
    const request = ++latestLoad.current;
    inFlightSince.current = Date.now();
    setRefreshing(true);
    const requestedRange = rangeRef.current;
    const [account, positions, cycles, scheduler, history, orders] = await Promise.allSettled([
      getAccount(),
      getPositions(),
      listCycles({ limit: 5 }),
      getSchedulerStatus(),
      getPortfolioHistory(requestedRange),
      getOrderHistory(),
    ]);
    // Defensive: if a newer refresh was started meanwhile, its answer wins.
    if (request !== latestLoad.current) return;
    inFlightSince.current = null;
    setRefreshing(false);
    const now = Date.now();

    setState((prev) => {
      if (account.status === "rejected" && isAccountNotConnected(account.reason)) {
        return { ...INITIAL, loading: false, notConnected: true, updatedAt: now };
      }
      // A part that fails to refresh keeps its last good value instead of blanking.
      const cycleItems: PromiseSettledResult<AgentCycle[]> =
        cycles.status === "fulfilled" ? { status: "fulfilled", value: cycles.value.items } : cycles;
      const nextAccount = keepLastGood(account, prev.account);
      const nextPositions = keepLastGood(positions, prev.positions);
      const nextCycles = keepLastGood(cycleItems, prev.cycles);
      const nextScheduler = keepLastGood(scheduler, prev.scheduler);
      // A range switched meanwhile wins: an answer for the old range is dropped.
      const nextHistory =
        requestedRange === rangeRef.current
          ? keepLastGood(history, prev.history)
          : { value: prev.history, kept: false };
      const nextOrders = keepLastGood(orders, prev.orders);
      const stale = [
        nextAccount,
        nextPositions,
        nextCycles,
        nextScheduler,
        nextHistory,
        nextOrders,
      ].some((p) => p.kept);
      return {
        loading: false,
        notConnected: false,
        accountError:
          account.status === "rejected" && !nextAccount.kept
            ? getErrorMessage(account.reason, "Could not load account summary.")
            : null,
        account: nextAccount.value,
        positions: nextPositions.value,
        cycles: nextCycles.value,
        scheduler: nextScheduler.value,
        history: nextHistory.value,
        historyError:
          history.status === "rejected" && nextHistory.value === null
            ? getErrorMessage(history.reason, "Could not load the portfolio history.")
            : null,
        orders: nextOrders.value,
        ordersError:
          orders.status === "rejected" && nextOrders.value === null
            ? getErrorMessage(orders.reason, "Could not load the order history.")
            : null,
        updatedAt: stale ? prev.updatedAt : now,
        stale,
      };
    });
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  /** Switch the chart's range: only the history is fetched; the old chart stays, dimmed. */
  const changeRange = useCallback(async (next: PortfolioRange) => {
    if (next === rangeRef.current) return;
    rangeRef.current = next;
    setRange(next);
    setSwitchingRange(true);
    try {
      const history = await getPortfolioHistory(next);
      if (rangeRef.current === next) {
        setState((prev) => ({ ...prev, history, historyError: null }));
      }
    } catch (e) {
      if (rangeRef.current === next) {
        setState((prev) => ({
          ...prev,
          historyError: getErrorMessage(e, "Could not load the portfolio history."),
        }));
      }
    } finally {
      if (rangeRef.current === next) setSwitchingRange(false);
    }
  }, []);

  const tradeStats = useMemo(
    () => (state.orders ? computeTradeStats(state.orders) : null),
    [state.orders],
  );

  usePolling(
    () => {
      if (shouldStartPoll(inFlightSince.current, Date.now())) void load();
    },
    REFRESH_SECONDS * 1000,
    live,
  );

  if (state.loading) {
    return <p className="text-sm text-muted">Loading dashboard...</p>;
  }

  if (state.notConnected) {
    return (
      <div className="space-y-6">
        <DashboardHeader />
        <ConnectAccountNotice />
      </div>
    );
  }

  const acct = state.account;
  const equity = toNumber(acct?.equity);
  const lastEquity = toNumber(acct?.last_equity);
  const dailyPnl = equity !== null && lastEquity !== null ? equity - lastEquity : null;
  const dailyPct = dailyPnl !== null && lastEquity ? dailyPnl / lastEquity : null;
  // Total P&L = realized (from Alpaca's filled orders) + unrealized (open positions).
  const unrealized = state.positions ? totalUnrealized(state.positions) : null;
  const totalPnl =
    tradeStats !== null && unrealized !== null
      ? Math.round((tradeStats.realizedPnl + unrealized) * 100) / 100
      : null;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <DashboardHeader />
        <AutoRefreshToggle
          enabled={live}
          onChange={setLive}
          seconds={REFRESH_SECONDS}
          updating={refreshing}
        />
      </div>

      {state.stale && (
        <p role="status" className="text-xs text-negative">
          {staleDataMessage(state.updatedAt)}
        </p>
      )}

      {state.accountError ? (
        <div
          role="alert"
          className="rounded-lg border border-negative/30 bg-negative/10 px-4 py-3 text-sm text-negative"
        >
          {state.accountError}
        </div>
      ) : (
        <>
          <PortfolioChartCard
            equity={acct?.portfolio_value ?? acct?.equity}
            history={state.history}
            range={range}
            onRangeChange={(next) => void changeRange(next)}
            switching={switchingRange}
            error={state.historyError}
          />
          <section className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4" aria-label="Account summary">
            <StatCard
              label="Today's P&L"
              value={formatSignedMoney(dailyPnl)}
              hint={dailyPct !== null ? formatPercent(dailyPct) : undefined}
              tone={signTone(dailyPnl)}
            />
            <StatCard
              label="Total P&L"
              value={formatSignedMoney(totalPnl)}
              hint="Realized + unrealized"
              tone={signTone(totalPnl)}
            />
            <StatCard label="Cash" value={formatMoney(acct?.cash)} />
            <StatCard label="Buying power" value={formatMoney(acct?.buying_power)} />
          </section>
        </>
      )}

      <AgentStateBar scheduler={state.scheduler} positions={state.positions} />

      <HoldingsCard positions={state.positions} equity={acct?.equity} cash={acct?.cash} />

      <TradeStatsRow stats={tradeStats} />

      <ClosedPositionsCard stats={tradeStats} />

      <TradeHistoryCard orders={state.orders} error={state.ordersError} />

      <section className="rounded-xl border border-border bg-surface p-5">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold">Recent decisions</h3>
          <Link href="/audit" className="text-xs text-brand">
            View audit trail
          </Link>
        </div>
        {state.cycles === null ? (
          <p className="mt-4 text-sm text-muted">Cycle history is unavailable right now.</p>
        ) : state.cycles.length === 0 ? (
          <p className="mt-4 text-sm text-muted">No agent cycles yet. Trigger one from Settings.</p>
        ) : (
          <ul className="mt-4 divide-y divide-border">
            {state.cycles.map((cycle) => (
              <li key={cycle.id} className="flex items-center justify-between gap-3 py-2 text-sm">
                <span className="text-muted">{formatDateTime(cycle.started_at)}</span>
                <span className="flex items-center gap-2">
                  {cycle.proposal_json?.action ? (
                    <span className="font-medium">
                      {cycle.proposal_json.action} {cycle.proposal_json.symbol}
                    </span>
                  ) : null}
                  <Badge tone={cycle.status === "FAILED" ? "negative" : "neutral"}>
                    {cycle.status}
                  </Badge>
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

function DashboardHeader() {
  return (
    <section>
      <h2 className="text-lg font-semibold">Dashboard</h2>
      <p className="text-sm text-muted">
        Your Alpaca paper account: performance, holdings, trades and recent agent activity.
      </p>
    </section>
  );
}

function AgentStateBar({
  scheduler,
  positions,
}: {
  scheduler: SchedulerStatus | null;
  positions: AlpacaPosition[] | null;
}) {
  const running = scheduler?.running ?? false;
  const activeSchedules = scheduler?.schedules.filter((s) => s.enabled).length ?? 0;
  const nextRun = scheduler?.schedules.find((s) => s.enabled)?.next_run_time ?? null;

  return (
    <section className="flex flex-wrap items-center gap-3 rounded-xl border border-border bg-surface px-5 py-3 text-sm">
      <span className="flex items-center gap-2">
        <span className="font-medium">Agent</span>
        <Badge tone={running && activeSchedules > 0 ? "positive" : "neutral"}>
          {running && activeSchedules > 0 ? "Scheduled" : "Idle"}
        </Badge>
      </span>
      {activeSchedules > 0 ? (
        <span className="text-muted">Next run: {formatDateTime(nextRun)}</span>
      ) : (
        <span className="text-muted">No active schedule — start one in Settings.</span>
      )}
      <span className="text-muted">
        Open positions: {positions === null ? "—" : positions.length}
      </span>
    </section>
  );
}
