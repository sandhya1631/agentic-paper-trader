/**
 * Realized P&L, closed positions and trade statistics from Alpaca's own orders (#226).
 * React-free so it can be unit-tested in the node environment.
 *
 * Method: average cost, the same basis Alpaca uses for a position's `avg_entry_price`.
 * A buy raises the position and re-averages its cost; a sell realizes
 * `shares x (sell price - average cost)`. A position that goes back to zero is a closed
 * position. Only executed shares count: an order's `filled_qty` at its
 * `average_fill_price`, so a cancelled order with a partial fill still counts.
 */
import type { OrderHistoryItem } from "@/lib/broker/broker-api";
import { toNumber } from "@/lib/format";

/** Shares below this are treated as zero (guards float drift on fractional fills). */
const EPSILON = 1e-9;

export interface Execution {
  orderId: string;
  symbol: string;
  side: "buy" | "sell";
  qty: number;
  price: number;
  /** ISO time of the fill (or of the submission, if Alpaca gave no fill time). */
  time: string;
}

export interface ClosedPosition {
  symbol: string;
  openedAt: string;
  closedAt: string;
  /** Shares sold over the position's life. */
  quantity: number;
  /** Average cost of the shares sold. */
  avgCost: number;
  /** Average price they were sold at. */
  avgExit: number;
  realizedPnl: number;
  /** A fraction of the cost of the shares sold, e.g. 0.05 = +5%. */
  realizedPnlPct: number;
}

export interface TradeStats {
  /** Orders that executed at least one share. */
  filledOrders: number;
  buys: number;
  sells: number;
  /** Everything realized so far, including partial sales of positions still open. */
  realizedPnl: number;
  /** Newest close first. */
  closedPositions: ClosedPosition[];
  /** Share of closed positions with a positive realized P&L; null when none closed. */
  winRate: number | null;
  wins: number;
  best: ClosedPosition | null;
  worst: ClosedPosition | null;
  /**
   * Shares sold with no matching purchase in the history (a short sale, or history
   * Alpaca no longer returns). They are left out of realized P&L.
   */
  unmatchedSellQty: number;
}

function timeOf(order: OrderHistoryItem): string {
  return order.filled_at ?? order.submitted_at ?? "";
}

/** Orders that executed any shares, oldest first. */
export function executionsFromOrders(orders: OrderHistoryItem[]): Execution[] {
  const executions: Execution[] = [];
  for (const order of orders) {
    const qty = toNumber(order.filled_qty);
    const price = toNumber(order.average_fill_price);
    const side = order.side.toLowerCase();
    if (qty === null || qty <= 0 || price === null) continue;
    if (side !== "buy" && side !== "sell" && side !== "sell_short") continue;
    executions.push({
      orderId: order.id,
      symbol: order.symbol,
      side: side === "buy" ? "buy" : "sell",
      qty,
      price,
      time: timeOf(order),
    });
  }
  return executions.sort((a, b) => {
    const byTime = (Date.parse(a.time) || 0) - (Date.parse(b.time) || 0);
    return byTime !== 0 ? byTime : a.orderId.localeCompare(b.orderId);
  });
}

interface OpenTrip {
  openedAt: string;
  soldQty: number;
  soldCost: number;
  soldProceeds: number;
  realized: number;
}

interface Holding {
  qty: number;
  avgCost: number;
  trip: OpenTrip | null;
}

export function computeTradeStats(orders: OrderHistoryItem[]): TradeStats {
  const executions = executionsFromOrders(orders);
  const holdings = new Map<string, Holding>();
  const closed: ClosedPosition[] = [];
  let realizedPnl = 0;
  let unmatchedSellQty = 0;

  for (const e of executions) {
    const h = holdings.get(e.symbol) ?? { qty: 0, avgCost: 0, trip: null };
    if (e.side === "buy") {
      if (h.qty <= EPSILON || h.trip === null) {
        h.qty = 0;
        h.avgCost = 0;
        h.trip = { openedAt: e.time, soldQty: 0, soldCost: 0, soldProceeds: 0, realized: 0 };
      }
      h.avgCost = (h.qty * h.avgCost + e.qty * e.price) / (h.qty + e.qty);
      h.qty += e.qty;
    } else {
      const closing = Math.min(e.qty, h.qty);
      unmatchedSellQty += e.qty - closing;
      if (closing > EPSILON && h.trip !== null) {
        const pnl = closing * (e.price - h.avgCost);
        realizedPnl += pnl;
        h.trip.soldQty += closing;
        h.trip.soldCost += closing * h.avgCost;
        h.trip.soldProceeds += closing * e.price;
        h.trip.realized += pnl;
        h.qty -= closing;
        if (h.qty <= EPSILON) {
          const trip = h.trip;
          closed.push({
            symbol: e.symbol,
            openedAt: trip.openedAt,
            closedAt: e.time,
            quantity: trip.soldQty,
            avgCost: trip.soldCost / trip.soldQty,
            avgExit: trip.soldProceeds / trip.soldQty,
            realizedPnl: trip.realized,
            realizedPnlPct: trip.soldCost > 0 ? trip.realized / trip.soldCost : 0,
          });
          h.qty = 0;
          h.avgCost = 0;
          h.trip = null;
        }
      }
    }
    holdings.set(e.symbol, h);
  }

  const wins = closed.filter((c) => c.realizedPnl > 0).length;
  const byPnl = [...closed].sort((a, b) => b.realizedPnl - a.realizedPnl);
  return {
    filledOrders: executions.length,
    buys: executions.filter((e) => e.side === "buy").length,
    sells: executions.filter((e) => e.side === "sell").length,
    realizedPnl,
    closedPositions: closed.reverse(),
    winRate: closed.length > 0 ? wins / closed.length : null,
    wins,
    best: byPnl[0] ?? null,
    worst: byPnl.length > 0 ? byPnl[byPnl.length - 1] : null,
    unmatchedSellQty,
  };
}

/** A fill's value in dollars (executed shares x average fill price), or null if none. */
export function filledValue(order: Pick<OrderHistoryItem, "filled_qty" | "average_fill_price">):
  | number
  | null {
  const qty = toNumber(order.filled_qty);
  const price = toNumber(order.average_fill_price);
  if (qty === null || price === null || qty <= 0) return null;
  return qty * price;
}
