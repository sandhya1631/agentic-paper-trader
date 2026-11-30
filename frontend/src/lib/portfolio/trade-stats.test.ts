import { describe, expect, it } from "vitest";
import type { OrderHistoryItem } from "@/lib/broker/broker-api";
import { computeTradeStats, executionsFromOrders, filledValue } from "./trade-stats";

let seq = 0;

function order(
  side: "buy" | "sell",
  symbol: string,
  qty: number,
  price: number | null,
  time: string,
  overrides: Partial<OrderHistoryItem> = {},
): OrderHistoryItem {
  seq += 1;
  return {
    id: `o-${seq}`,
    client_order_id: `c-${seq}`,
    symbol,
    qty: String(qty),
    notional: null,
    filled_qty: String(qty),
    average_fill_price: price === null ? null : String(price),
    side,
    type: "market",
    time_in_force: "day",
    status: "filled",
    submitted_at: time,
    filled_at: time,
    source: "AGENT",
    cycle_id: null,
    ...overrides,
  };
}

describe("executionsFromOrders", () => {
  it("keeps only orders that executed shares, oldest first", () => {
    const orders = [
      order("sell", "AAPL", 5, 110, "2026-11-20T16:00:00Z"),
      order("buy", "AAPL", 5, 100, "2026-11-20T15:00:00Z"),
      order("buy", "AAPL", 3, null, "2026-11-20T15:30:00Z", {
        filled_qty: "0",
        status: "canceled",
      }),
      order("buy", "MSFT", 2, null, "2026-11-20T15:40:00Z", { status: "rejected" }),
    ];

    const executions = executionsFromOrders(orders);

    expect(executions.map((e) => [e.side, e.qty, e.price])).toEqual([
      ["buy", 5, 100],
      ["sell", 5, 110],
    ]);
  });

  it("counts the filled part of a cancelled order", () => {
    const partial = order("buy", "AAPL", 10, 50, "2026-11-20T15:00:00Z", {
      filled_qty: "4",
      status: "canceled",
    });

    expect(executionsFromOrders([partial])[0].qty).toBe(4);
  });

  it("uses the submission time when Alpaca gives no fill time", () => {
    const o = order("buy", "AAPL", 1, 10, "2026-11-20T15:00:00Z", { filled_at: null });
    expect(executionsFromOrders([o])[0].time).toBe("2026-11-20T15:00:00Z");
  });
});

describe("computeTradeStats", () => {
  it("is empty for a new account", () => {
    const stats = computeTradeStats([]);
    expect(stats).toMatchObject({
      filledOrders: 0,
      realizedPnl: 0,
      closedPositions: [],
      winRate: null,
      best: null,
      worst: null,
      unmatchedSellQty: 0,
    });
  });

  it("realizes P&L against the average cost and closes the position at zero", () => {
    const stats = computeTradeStats([
      order("buy", "AAPL", 10, 100, "2026-11-17T15:00:00Z"),
      order("buy", "AAPL", 10, 110, "2026-11-18T15:00:00Z"), // average cost 105
      order("sell", "AAPL", 20, 120, "2026-11-19T15:00:00Z"),
    ]);

    expect(stats.realizedPnl).toBeCloseTo(300); // 20 x (120 - 105)
    expect(stats.closedPositions).toHaveLength(1);
    expect(stats.closedPositions[0]).toMatchObject({
      symbol: "AAPL",
      openedAt: "2026-11-17T15:00:00Z",
      closedAt: "2026-11-19T15:00:00Z",
      quantity: 20,
    });
    expect(stats.closedPositions[0].avgCost).toBeCloseTo(105);
    expect(stats.closedPositions[0].avgExit).toBeCloseTo(120);
    expect(stats.closedPositions[0].realizedPnlPct).toBeCloseTo(300 / 2100);
  });

  it("counts a partial sale as realized without closing the position", () => {
    const stats = computeTradeStats([
      order("buy", "NVDA", 10, 100, "2026-11-17T15:00:00Z"),
      order("sell", "NVDA", 4, 90, "2026-11-18T15:00:00Z"),
    ]);

    expect(stats.realizedPnl).toBeCloseTo(-40);
    expect(stats.closedPositions).toEqual([]);
    expect(stats.winRate).toBeNull();
  });

  it("starts a new closed position each time a symbol goes back to zero", () => {
    const stats = computeTradeStats([
      order("buy", "SPY", 1, 500, "2026-11-10T15:00:00Z"),
      order("sell", "SPY", 1, 510, "2026-11-11T15:00:00Z"), // +10
      order("buy", "SPY", 2, 520, "2026-11-12T15:00:00Z"),
      order("sell", "SPY", 2, 515, "2026-11-13T15:00:00Z"), // -10
    ]);

    expect(stats.closedPositions.map((c) => c.realizedPnl)).toEqual([-10, 10]); // newest first
    expect(stats.closedPositions[0].avgCost).toBe(520); // the new position's own cost
  });

  it("computes the win rate and the best and worst closed positions", () => {
    const stats = computeTradeStats([
      order("buy", "AAPL", 1, 100, "2026-11-10T15:00:00Z"),
      order("sell", "AAPL", 1, 150, "2026-11-11T15:00:00Z"), // +50
      order("buy", "MSFT", 1, 100, "2026-11-10T15:00:00Z"),
      order("sell", "MSFT", 1, 80, "2026-11-12T15:00:00Z"), // -20
      order("buy", "XOM", 1, 100, "2026-11-10T15:00:00Z"),
      order("sell", "XOM", 1, 105, "2026-11-13T15:00:00Z"), // +5
    ]);

    expect(stats.winRate).toBeCloseTo(2 / 3);
    expect(stats.wins).toBe(2);
    expect(stats.best?.symbol).toBe("AAPL");
    expect(stats.worst?.symbol).toBe("MSFT");
    expect(stats.filledOrders).toBe(6);
    expect([stats.buys, stats.sells]).toEqual([3, 3]);
  });

  it("leaves out shares sold without a matching purchase", () => {
    const stats = computeTradeStats([
      order("buy", "AAPL", 2, 100, "2026-11-10T15:00:00Z"),
      order("sell", "AAPL", 5, 110, "2026-11-11T15:00:00Z"),
    ]);

    expect(stats.realizedPnl).toBeCloseTo(20); // only the 2 shares it bought
    expect(stats.unmatchedSellQty).toBe(3);
    expect(stats.closedPositions).toHaveLength(1);
  });

  it("orders executions by fill time, not by list order", () => {
    // Alpaca lists newest first; the sale must come after the purchase.
    const stats = computeTradeStats([
      order("sell", "AAPL", 1, 120, "2026-11-11T15:00:00Z"),
      order("buy", "AAPL", 1, 100, "2026-11-10T15:00:00Z"),
    ]);

    expect(stats.realizedPnl).toBeCloseTo(20);
    expect(stats.unmatchedSellQty).toBe(0);
  });
});

describe("filledValue", () => {
  it("is the executed shares times the average fill price", () => {
    expect(filledValue({ filled_qty: "3", average_fill_price: "10.5" })).toBeCloseTo(31.5);
  });

  it("is null when nothing executed", () => {
    expect(filledValue({ filled_qty: "0", average_fill_price: null })).toBeNull();
  });
});
