import { describe, expect, it } from "vitest";
import type { AlpacaPosition } from "@/lib/broker/broker-api";
import { buildAllocation, buildHoldings, totalUnrealized } from "./holdings";

function position(symbol: string, marketValue: string, pl = "0"): AlpacaPosition {
  return {
    symbol,
    qty: "10",
    side: "long",
    market_value: marketValue,
    cost_basis: marketValue,
    unrealized_pl: pl,
    unrealized_plpc: "0.01",
    current_price: "100",
    avg_entry_price: "99",
  };
}

describe("buildHoldings", () => {
  it("sorts by market value and computes each share of equity", () => {
    const rows = buildHoldings([position("AAPL", "1000"), position("NVDA", "4000")], "10000");
    expect(rows.map((r) => r.symbol)).toEqual(["NVDA", "AAPL"]);
    expect(rows[0].allocation).toBeCloseTo(0.4);
    expect(rows[1]).toMatchObject({ qty: 10, avgCost: 99, lastPrice: 100, unrealizedPct: 0.01 });
  });

  it("has no allocation without a usable equity", () => {
    expect(buildHoldings([position("AAPL", "1000")], null)[0].allocation).toBeNull();
  });
});

describe("buildAllocation", () => {
  it("lists the holdings largest first, then cash", () => {
    const rows = buildAllocation(
      [position("AAPL", "1000"), position("NVDA", "4000")],
      "5000",
      "10000",
    );
    expect(rows.map((r) => [r.label, r.share, r.kind])).toEqual([
      ["NVDA", 0.4, "position"],
      ["AAPL", 0.1, "position"],
      ["Cash", 0.5, "cash"],
    ]);
  });

  it("is all cash for a new account and empty without equity", () => {
    expect(buildAllocation([], "100000", "100000")).toEqual([
      { label: "Cash", value: 100000, share: 1, kind: "cash" },
    ]);
    expect(buildAllocation([], "0", "0")).toEqual([]);
  });
});

describe("totalUnrealized", () => {
  it("adds every position's unrealized P&L", () => {
    expect(totalUnrealized([position("A", "1", "12.5"), position("B", "1", "-2.5")])).toBe(10);
    expect(totalUnrealized([])).toBe(0);
  });
});
