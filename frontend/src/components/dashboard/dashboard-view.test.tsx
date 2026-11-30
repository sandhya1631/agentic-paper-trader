// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, within } from "@testing-library/react";

import { ApiError } from "@/lib/api/errors";

vi.mock("@/lib/broker/broker-api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/broker/broker-api")>();
  return {
    ...actual,
    getAccount: vi.fn(),
    getPositions: vi.fn(),
    getPortfolioHistory: vi.fn(),
    getOrderHistory: vi.fn(),
  };
});
vi.mock("@/lib/agent/cycles-api", () => ({ listCycles: vi.fn() }));
vi.mock("@/lib/agent/scheduler-api", () => ({ getSchedulerStatus: vi.fn() }));

import {
  getAccount,
  getOrderHistory,
  getPortfolioHistory,
  getPositions,
  type OrderHistoryItem,
} from "@/lib/broker/broker-api";
import { listCycles } from "@/lib/agent/cycles-api";
import { getSchedulerStatus } from "@/lib/agent/scheduler-api";
import { DashboardView } from "./dashboard-view";

const mockAccount = vi.mocked(getAccount);
const mockPositions = vi.mocked(getPositions);
const mockCycles = vi.mocked(listCycles);
const mockScheduler = vi.mocked(getSchedulerStatus);
const mockHistory = vi.mocked(getPortfolioHistory);
const mockOrders = vi.mocked(getOrderHistory);

function emptyHistory(range: "1D" | "1W" | "1M" | "3M" | "1Y" = "1M") {
  return { range, timeframe: "1D", base_value: null, points: [] };
}

function filledOrder(overrides: Partial<OrderHistoryItem> = {}): OrderHistoryItem {
  return {
    id: "o1",
    client_order_id: "c1",
    symbol: "AAPL",
    qty: "10",
    notional: null,
    filled_qty: "10",
    average_fill_price: "100",
    side: "buy",
    type: "market",
    time_in_force: "day",
    status: "filled",
    submitted_at: "2026-11-20T15:00:00Z",
    filled_at: "2026-11-20T15:00:01Z",
    source: "EXTERNAL",
    cycle_id: null,
    ...overrides,
  };
}

function account(overrides: Record<string, unknown> = {}) {
  return {
    id: "acct-1",
    status: "ACTIVE",
    currency: "USD",
    cash: "25000",
    portfolio_value: "100000",
    buying_power: "50000",
    equity: "100000",
    long_market_value: "0",
    short_market_value: "0",
    initial_margin: "0",
    maintenance_margin: "0",
    daytrading_buying_power: "0",
    regt_buying_power: "0",
    last_equity: "99000",
    is_paper: true,
    ...overrides,
  };
}

beforeEach(() => {
  mockAccount.mockReset();
  mockPositions.mockReset();
  mockCycles.mockReset();
  mockScheduler.mockReset();
  mockHistory.mockReset();
  mockOrders.mockReset();
  mockHistory.mockImplementation(async (range) => emptyHistory(range));
  mockOrders.mockResolvedValue([]);
  mockPositions.mockResolvedValue([]);
  mockCycles.mockResolvedValue({ items: [], total: 0, limit: 5, offset: 0, next_offset: null });
  mockScheduler.mockResolvedValue({
    enabled: false,
    running: true,
    interval_minutes: 15,
    next_run_time: null,
    last_tick: null,
    schedules: [],
    recent_cycles: [],
  });
});

afterEach(() => cleanup());

describe("DashboardView", () => {
  it("renders live account cards and derived daily P/L", async () => {
    mockAccount.mockResolvedValue(account());

    render(<DashboardView />);

    expect(await screen.findByText("$100,000.00")).toBeTruthy(); // portfolio value (hero)
    expect(screen.getByText("$25,000.00")).toBeTruthy(); // cash
    expect(screen.getByText("$50,000.00")).toBeTruthy(); // buying power
    expect(screen.getByText("+$1,000.00")).toBeTruthy(); // daily P/L = equity - last_equity
    expect(screen.getByText("+1.01%")).toBeTruthy(); // 1000 / 99000
  });

  it("shows the connect-account notice when no account is connected", async () => {
    mockAccount.mockRejectedValue(
      new ApiError(503, "Service Unavailable", { detail: "No Alpaca account connected" }, "http://x"),
    );

    render(<DashboardView />);

    expect(await screen.findByText(/no alpaca paper account connected/i)).toBeTruthy();
  });

  it("surfaces a real account error distinctly (not the connect notice)", async () => {
    mockAccount.mockRejectedValue(new ApiError(500, "Server Error", { detail: "boom" }, "http://x"));

    render(<DashboardView />);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("boom");
  });

  it("lists recent cycles and reflects an active schedule", async () => {
    mockAccount.mockResolvedValue(account());
    mockCycles.mockResolvedValue({
      items: [
        {
          id: "c1",
          agent_id: "a1",
          trigger: "MANUAL",
          status: "HOLD",
          started_at: "2026-11-02T01:00:00Z",
          completed_at: "2026-11-02T01:00:05Z",
          failure_code: null,
          failure_message: null,
          snapshot_json: null,
          prompt_version: "S-001",
          prompt_revision: "1.0.0",
          prompt_text: null,
          llm_raw_response: null,
          proposal_json: { symbol: "AAPL", action: "HOLD", quantity: 0, reasoning: "x" },
          policy_decision: "NOT_EVALUATED",
          policy_result_json: null,
          correlation_id: null,
          approval: null,
        },
      ],
      total: 1,
      limit: 5,
      offset: 0,
      next_offset: null,
    });
    mockScheduler.mockResolvedValue({
      enabled: true,
      running: true,
      interval_minutes: 15,
      next_run_time: "2026-11-02T02:00:00Z",
      last_tick: null,
      schedules: [
        { id: "s1", agent_id: "a1", interval_minutes: 15, enabled: true, next_run_time: "2026-11-02T02:00:00Z" },
      ],
      recent_cycles: [],
    });

    render(<DashboardView />);

    expect(await screen.findByText(/HOLD AAPL/)).toBeTruthy();
    expect(screen.getByText("Scheduled")).toBeTruthy();
  });
});

describe("DashboardView broker sections (#226)", () => {
  it("shows the empty states of a new account", async () => {
    mockAccount.mockResolvedValue(account({ cash: "100000" }));

    render(<DashboardView />);

    expect(await screen.findByText("No portfolio history for this range yet.")).toBeTruthy();
    expect(screen.getByText("No open positions. The account is all cash.")).toBeTruthy();
    expect(screen.getByText("No closed positions yet.")).toBeTruthy();
    expect(screen.getByText("No orders yet.")).toBeTruthy();
    const allocation = screen.getByRole("list", { name: "Allocation of equity" });
    expect(within(allocation).getByText("Cash")).toBeTruthy(); // all cash
    expect(within(allocation).getByText("100.0%")).toBeTruthy();
  });

  it("summarizes the selected range and switches ranges", async () => {
    mockAccount.mockResolvedValue(account());
    mockHistory.mockImplementation(async (range) => ({
      range,
      timeframe: "1D",
      base_value: "99000",
      points: [
        { timestamp: "2026-11-02T21:00:00Z", equity: "99500", profit_loss: null, profit_loss_pct: null },
        { timestamp: "2026-11-03T21:00:00Z", equity: "101000", profit_loss: null, profit_loss_pct: null },
        { timestamp: "2026-11-04T21:00:00Z", equity: "100000", profit_loss: null, profit_loss_pct: null },
      ],
    }));

    render(<DashboardView />);

    // Change over the month: 100000 - 99000 (base value).
    expect(await screen.findByText(/past month/)).toBeTruthy();
    expect(screen.getByText(/High \$101,000\.00 · Low \$99,500\.00/)).toBeTruthy();
    expect(mockHistory).toHaveBeenCalledWith("1M");

    await act(async () => {
      screen.getByRole("button", { name: "1W" }).click();
    });

    expect(mockHistory).toHaveBeenLastCalledWith("1W");
    expect(await screen.findByText(/past week/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "1W" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("lists the trade history with sources and derives the trade statistics", async () => {
    mockAccount.mockResolvedValue(account());
    mockOrders.mockResolvedValue([
      filledOrder({
        id: "o2",
        side: "sell",
        average_fill_price: "110",
        filled_at: "2026-11-21T15:00:01Z",
        source: "AGENT",
        cycle_id: "11111111-2222-3333-4444-555555555555",
      }),
      filledOrder({ id: "o1", source: "MANUAL" }),
      filledOrder({
        id: "o0",
        status: "canceled",
        filled_qty: "0",
        average_fill_price: null,
        source: "EXTERNAL",
      }),
    ]);

    render(<DashboardView />);

    const link = await screen.findByRole("link", { name: "Agent cycle" });
    expect(link.getAttribute("href")).toBe("/audit?cycle=11111111-2222-3333-4444-555555555555");
    expect(screen.getByText("Manual ticket")).toBeTruthy();
    expect(screen.getByText("External")).toBeTruthy();
    expect(screen.getByText("Canceled")).toBeTruthy();
    // One round trip: bought 10 @ 100, sold 10 @ 110 -> +$100 realized, a 100% win rate.
    expect(screen.getAllByText("+$100.00").length).toBeGreaterThan(0);
    expect(screen.getByText("100%")).toBeTruthy();
    expect(screen.getByText("1 of 1 closed position")).toBeTruthy();
    expect(screen.getByText("+$100.00 AAPL")).toBeTruthy(); // best trade
  });

  it("shows holdings with their P&L and share of equity", async () => {
    mockAccount.mockResolvedValue(account());
    mockPositions.mockResolvedValue([
      {
        symbol: "NVDA",
        qty: "10",
        side: "long",
        market_value: "20000",
        cost_basis: "19000",
        unrealized_pl: "1000",
        unrealized_plpc: "0.0526",
        current_price: "2000",
        avg_entry_price: "1900",
      },
    ]);

    render(<DashboardView />);

    const allocation = await screen.findByRole("list", { name: "Allocation of equity" });
    expect(within(allocation).getByText("NVDA")).toBeTruthy();
    expect(within(allocation).getByText("20.0%")).toBeTruthy(); // 20000 / 100000
    const row = screen.getByRole("row", { name: /NVDA/ });
    expect(within(row).getByText(/\+\$1,000\.00/)).toBeTruthy(); // unrealized P&L
    expect(within(row).getByText("$1,900.00")).toBeTruthy(); // average cost
    expect(within(row).getByText("(+5.26%)")).toBeTruthy();
  });

  it("keeps the account on screen when only the order history fails", async () => {
    mockAccount.mockResolvedValue(account());
    mockOrders.mockRejectedValue(new ApiError(502, "Bad Gateway", { detail: "Alpaca API error" }, "http://x"));

    render(<DashboardView />);

    expect(await screen.findByText("$100,000.00")).toBeTruthy();
    expect(screen.getByText(/Alpaca API error/)).toBeTruthy();
    expect(screen.getAllByText("Order history is unavailable right now.").length).toBe(1);
  });
});

type Account = Awaited<ReturnType<typeof getAccount>>;

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/** Fire the 15 s auto-refresh. */
async function advancePoll() {
  await act(async () => {
    vi.advanceTimersByTime(15_000);
  });
}

describe("DashboardView live refresh in place (#164)", () => {
  beforeEach(() => {
    // Only the poll interval and the clock are faked; RTL's findBy* keeps real timeouts.
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    vi.setSystemTime(new Date(2026, 10, 9, 14, 41, 5));
    mockAccount.mockResolvedValue(account() as Account);
  });
  afterEach(() => vi.useRealTimers());

  it("shows the placeholder only on the first load", async () => {
    const first = deferred<Account>();
    mockAccount.mockReturnValueOnce(first.promise);
    render(<DashboardView />);
    expect(screen.getByText("Loading dashboard...")).toBeTruthy();

    await act(async () => first.resolve(account() as Account));
    expect(await screen.findByText("$100,000.00")).toBeTruthy();
    expect(screen.queryByText("Loading dashboard...")).toBeNull();
  });

  it("keeps the content on screen while a refresh is pending, then updates in place", async () => {
    render(<DashboardView />);
    expect(await screen.findByText("$100,000.00")).toBeTruthy();

    const refresh = deferred<Account>();
    mockAccount.mockReturnValueOnce(refresh.promise);
    await advancePoll();

    expect(mockAccount).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/Loading dashboard/)).toBeNull();
    expect(screen.getByText("$100,000.00")).toBeTruthy();
    expect(screen.getByText("Recent decisions")).toBeTruthy();

    await act(async () =>
      refresh.resolve(account({ portfolio_value: "101500", cash: "26000" }) as Account),
    );
    expect(await screen.findByText("$101,500.00")).toBeTruthy();
    expect(screen.getByText("$26,000.00")).toBeTruthy();
    expect(screen.queryByText("$25,000.00")).toBeNull();
  });

  it("skips poll ticks while a slow refresh is in flight, then shows its values", async () => {
    render(<DashboardView />);
    await screen.findByText("$100,000.00");

    const slow = deferred<Account>();
    mockAccount.mockReturnValueOnce(slow.promise);
    await advancePoll(); // t = 15 s: the refresh starts
    expect(mockAccount).toHaveBeenCalledTimes(2);

    await act(async () => {
      vi.advanceTimersByTime(20_000); // t = 35 s: the 30 s tick finds it still in flight
    });
    expect(mockAccount).toHaveBeenCalledTimes(2);
    expect(mockCycles).toHaveBeenCalledTimes(2);

    await act(async () => slow.resolve(account({ portfolio_value: "101500" }) as Account));
    expect(await screen.findByText("$101,500.00")).toBeTruthy();

    // Polling resumes once the slow refresh has landed.
    await act(async () => {
      vi.advanceTimersByTime(10_000); // t = 45 s
    });
    expect(mockAccount).toHaveBeenCalledTimes(3);
  });

  it("supersedes a refresh that never settles once it passes the age limit", async () => {
    render(<DashboardView />);
    await screen.findByText("$100,000.00");

    mockAccount.mockReturnValueOnce(new Promise(() => {})); // never settles
    await advancePoll(); // t = 15 s: the stuck refresh starts
    expect(mockAccount).toHaveBeenCalledTimes(2);

    await advancePoll(); // t = 30 s: 15 s old, skipped
    await advancePoll(); // t = 45 s: 30 s old, skipped
    expect(mockAccount).toHaveBeenCalledTimes(2);

    mockAccount.mockResolvedValueOnce(account({ portfolio_value: "101500" }) as Account);
    await advancePoll(); // t = 60 s: 45 s old, superseded by a new refresh
    expect(mockAccount).toHaveBeenCalledTimes(3);
    expect(await screen.findByText("$101,500.00")).toBeTruthy();
  });

  it("keeps the last good data with a non-blocking note when a refresh fails", async () => {
    render(<DashboardView />);
    await screen.findByText("$100,000.00");

    vi.setSystemTime(new Date(2026, 10, 9, 14, 45, 0));
    mockAccount.mockRejectedValueOnce(new ApiError(500, "Server Error", { detail: "boom" }, "http://x"));
    mockCycles.mockRejectedValueOnce(new ApiError(500, "Server Error", null, "http://x"));
    await advancePoll();

    const note = await screen.findByText(/couldn't refresh/i);
    expect(note.textContent).toMatch(/showing data from 2:41:05/);
    expect(screen.getByText("$100,000.00")).toBeTruthy();
    expect(screen.getByText("+$1,000.00")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull(); // not the account error block
    // The cycle list keeps its last good (empty) answer instead of "unavailable".
    expect(screen.getByText(/no agent cycles yet/i)).toBeTruthy();

    mockAccount.mockResolvedValueOnce(account({ portfolio_value: "101500" }) as Account);
    await advancePoll();
    expect(await screen.findByText("$101,500.00")).toBeTruthy();
    expect(screen.queryByText(/couldn't refresh/i)).toBeNull();
  });

  it("switches to the connect notice if the account is disconnected", async () => {
    render(<DashboardView />);
    await screen.findByText("$100,000.00");

    mockAccount.mockRejectedValueOnce(
      new ApiError(503, "Service Unavailable", { detail: "No Alpaca account connected" }, "http://x"),
    );
    await advancePoll();

    expect(await screen.findByText(/no alpaca paper account connected/i)).toBeTruthy();
    expect(screen.queryByText("$100,000.00")).toBeNull();
  });
});
