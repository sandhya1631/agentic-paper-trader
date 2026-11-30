/**
 * Holdings and allocation for the dashboard (#226), from Alpaca's positions and account.
 * React-free for the node test environment.
 */
import type { AlpacaPosition } from "@/lib/broker/broker-api";
import { toNumber } from "@/lib/format";

export interface HoldingRow {
  symbol: string;
  qty: number | null;
  avgCost: number | null;
  lastPrice: number | null;
  marketValue: number | null;
  unrealizedPnl: number | null;
  /** A fraction, e.g. 0.05 = +5% (Alpaca's `unrealized_plpc`). */
  unrealizedPct: number | null;
  /** Share of equity, or null without a usable equity. */
  allocation: number | null;
}

/** One row per open position, largest market value first. */
export function buildHoldings(
  positions: AlpacaPosition[],
  equity: string | number | null | undefined,
): HoldingRow[] {
  const total = toNumber(equity);
  return positions
    .map((p) => {
      const marketValue = toNumber(p.market_value);
      return {
        symbol: p.symbol,
        qty: toNumber(p.qty),
        avgCost: toNumber(p.avg_entry_price),
        lastPrice: toNumber(p.current_price),
        marketValue,
        unrealizedPnl: toNumber(p.unrealized_pl),
        unrealizedPct: toNumber(p.unrealized_plpc),
        allocation: marketValue !== null && total ? marketValue / total : null,
      };
    })
    .sort((a, b) => Math.abs(b.marketValue ?? 0) - Math.abs(a.marketValue ?? 0));
}

export interface AllocationRow {
  label: string;
  value: number;
  /** Share of equity (0..1). */
  share: number;
  kind: "position" | "cash";
}

/** Each holding's share of equity, largest first, then cash; empty without equity. */
export function buildAllocation(
  positions: AlpacaPosition[],
  cash: string | number | null | undefined,
  equity: string | number | null | undefined,
): AllocationRow[] {
  const total = toNumber(equity);
  if (!total || total <= 0) return [];
  const rows: AllocationRow[] = buildHoldings(positions, total)
    .filter((h) => h.marketValue !== null)
    .map((h) => ({
      label: h.symbol,
      value: h.marketValue as number,
      share: (h.marketValue as number) / total,
      kind: "position" as const,
    }));
  const cashValue = toNumber(cash);
  if (cashValue !== null) {
    rows.push({ label: "Cash", value: cashValue, share: cashValue / total, kind: "cash" });
  }
  return rows;
}

/** The sum of every position's unrealized P&L (0 with no positions). */
export function totalUnrealized(positions: AlpacaPosition[]): number {
  return positions.reduce((sum, p) => sum + (toNumber(p.unrealized_pl) ?? 0), 0);
}
