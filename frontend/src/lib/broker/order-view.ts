/**
 * React-free display helpers for broker orders.
 */
import { formatMoney } from "@/lib/format";
import type { AlpacaOrder } from "./broker-api";

/**
 * An order's size: its share quantity, or e.g. `$100.00 notional` for a notional
 * (dollar-amount) order, which Alpaca returns with `qty: null` (#177).
 */
export function formatOrderQuantity(order: Pick<AlpacaOrder, "qty" | "notional">): string {
  if (order.qty !== null) return order.qty;
  if (order.notional !== null) return `${formatMoney(order.notional)} notional`;
  return "—";
}

/** Alpaca's lowercase order status as a label, e.g. `partially_filled` -> `Partially filled`. */
export function formatOrderStatus(status: string): string {
  const words = status.toLowerCase().replace(/_/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : "—";
}

/** A badge tone for an order status: filled is positive, rejected negative, the rest neutral. */
export function orderStatusTone(status: string): "positive" | "negative" | "neutral" {
  const s = status.toLowerCase();
  if (s === "filled") return "positive";
  if (s === "rejected") return "negative";
  return "neutral";
}

/** Where an order came from, for the dashboard's history (#226). */
export function formatOrderSource(source: "AGENT" | "MANUAL" | "EXTERNAL"): string {
  if (source === "AGENT") return "Agent";
  if (source === "MANUAL") return "Manual ticket";
  return "External";
}
