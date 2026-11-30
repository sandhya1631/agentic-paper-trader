"use client";

import { useState } from "react";
import Link from "next/link";
import { Badge } from "@/components/ui/badge";
import { ScrollableTable } from "@/components/ui/scrollable-table";
import { StatCard } from "@/components/ui/stat-card";
import type { OrderHistoryItem } from "@/lib/broker/broker-api";
import {
  formatOrderQuantity,
  formatOrderSource,
  formatOrderStatus,
  orderStatusTone,
} from "@/lib/broker/order-view";
import {
  formatDateTime,
  formatMoney,
  formatPercent,
  formatSignedMoney,
  signTone,
} from "@/lib/format";
import { filledValue, type TradeStats } from "@/lib/portfolio/trade-stats";

const CLOSED_ROWS = 10;
const HISTORY_ROWS = 15;
const toneText = { positive: "text-positive", negative: "text-negative", neutral: "" };

function shortDate(value: string): string {
  const ms = Date.parse(value);
  if (!Number.isFinite(ms)) return "—";
  return new Date(ms).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

/** Trade statistics from Alpaca's filled orders (#226); "—" when order history is unavailable. */
export function TradeStatsRow({ stats }: { stats: TradeStats | null }) {
  const best = stats?.best ?? null;
  const worst = stats?.worst ?? null;
  return (
    <section className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4" aria-label="Trading performance">
      <StatCard
        label="Filled orders"
        value={stats ? String(stats.filledOrders) : "—"}
        hint={stats ? `${stats.buys} buys · ${stats.sells} sells` : undefined}
      />
      <StatCard
        label="Realized P&L"
        value={stats ? formatSignedMoney(stats.realizedPnl) : "—"}
        tone={stats ? signTone(Math.round(stats.realizedPnl * 100)) : "neutral"}
        hint="Average-cost basis"
      />
      <StatCard
        label="Win rate"
        value={stats?.winRate != null ? `${Math.round(stats.winRate * 100)}%` : "—"}
        hint={
          stats
            ? `${stats.wins} of ${stats.closedPositions.length} closed position${
                stats.closedPositions.length === 1 ? "" : "s"
              }`
            : undefined
        }
      />
      <StatCard
        label="Best / worst trade"
        value={best ? `${formatSignedMoney(best.realizedPnl)} ${best.symbol}` : "—"}
        tone={best ? signTone(best.realizedPnl) : "neutral"}
        hint={worst ? `Worst: ${formatSignedMoney(worst.realizedPnl)} ${worst.symbol}` : undefined}
      />
    </section>
  );
}

/** Positions that went back to zero, newest first, with their realized P&L. */
export function ClosedPositionsCard({ stats }: { stats: TradeStats | null }) {
  const [showAll, setShowAll] = useState(false);
  const closed = stats?.closedPositions ?? [];
  const rows = showAll ? closed : closed.slice(0, CLOSED_ROWS);

  return (
    <section className="rounded-xl border border-border bg-surface">
      <div className="flex items-baseline justify-between gap-3 px-5 pt-5">
        <h3 className="text-sm font-semibold">Closed positions</h3>
        <span className="text-xs text-muted">Realized P&amp;L, average-cost basis</span>
      </div>
      {stats === null ? (
        <p className="px-5 py-6 text-sm text-muted">Order history is unavailable right now.</p>
      ) : closed.length === 0 ? (
        <p className="px-5 py-6 text-sm text-muted">No closed positions yet.</p>
      ) : (
        <div className="p-5 pt-3">
          <ScrollableTable label="Closed positions table">
            <table className="w-full min-w-[640px] text-left text-sm">
              <thead className="text-xs uppercase tracking-wide text-muted">
                <tr>
                  <th className="py-2 pr-3 font-medium">Symbol</th>
                  <th className="py-2 pr-3 font-medium">Held</th>
                  <th className="py-2 pr-3 text-right font-medium">Qty</th>
                  <th className="py-2 pr-3 text-right font-medium">Avg cost</th>
                  <th className="py-2 pr-3 text-right font-medium">Avg exit</th>
                  <th className="py-2 text-right font-medium">Realized P&amp;L</th>
                </tr>
              </thead>
              <tbody className="tabular-nums">
                {rows.map((c) => (
                  <tr key={`${c.symbol}-${c.closedAt}`} className="border-t border-border">
                    <td className="py-2 pr-3 font-medium">{c.symbol}</td>
                    <td className="py-2 pr-3 text-muted">
                      {shortDate(c.openedAt)} – {shortDate(c.closedAt)}
                    </td>
                    <td className="py-2 pr-3 text-right">{c.quantity}</td>
                    <td className="py-2 pr-3 text-right">{formatMoney(c.avgCost)}</td>
                    <td className="py-2 pr-3 text-right">{formatMoney(c.avgExit)}</td>
                    <td className={`py-2 text-right ${toneText[signTone(c.realizedPnl)]}`}>
                      {formatSignedMoney(c.realizedPnl)}{" "}
                      <span className="text-xs">({formatPercent(c.realizedPnlPct)})</span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </ScrollableTable>
          {closed.length > CLOSED_ROWS && (
            <ShowAllButton showAll={showAll} total={closed.length} onToggle={setShowAll} />
          )}
        </div>
      )}
      {stats && stats.unmatchedSellQty > 0 && (
        <p className="px-5 pb-4 text-xs text-muted">
          {stats.unmatchedSellQty} sold share{stats.unmatchedSellQty === 1 ? "" : "s"} had no
          matching purchase in the order history and are left out.
        </p>
      )}
    </section>
  );
}

/** Every order, newest first: what was bought and sold, at what price, and from where. */
export function TradeHistoryCard({
  orders,
  error,
}: {
  orders: OrderHistoryItem[] | null;
  error: string | null;
}) {
  const [showAll, setShowAll] = useState(false);
  const list = orders ?? [];
  const rows = showAll ? list : list.slice(0, HISTORY_ROWS);

  return (
    <section className="rounded-xl border border-border bg-surface">
      <div className="flex items-baseline justify-between gap-3 px-5 pt-5">
        <h3 className="text-sm font-semibold">Purchase and sale history</h3>
        <span className="text-xs text-muted">
          {orders ? `${orders.length} order${orders.length === 1 ? "" : "s"}` : ""}
        </span>
      </div>
      {orders === null ? (
        <p className="px-5 py-6 text-sm text-muted">{error ?? "Order history is unavailable right now."}</p>
      ) : list.length === 0 ? (
        <p className="px-5 py-6 text-sm text-muted">No orders yet.</p>
      ) : (
        <div className="p-5 pt-3">
          <ScrollableTable label="Purchase and sale history table">
            <table className="w-full min-w-[760px] text-left text-sm">
              <thead className="text-xs uppercase tracking-wide text-muted">
                <tr>
                  <th className="py-2 pr-3 font-medium">Time</th>
                  <th className="py-2 pr-3 font-medium">Symbol</th>
                  <th className="py-2 pr-3 font-medium">Side</th>
                  <th className="py-2 pr-3 text-right font-medium">Qty</th>
                  <th className="py-2 pr-3 text-right font-medium">Fill price</th>
                  <th className="py-2 pr-3 text-right font-medium">Value</th>
                  <th className="py-2 pr-3 font-medium">Status</th>
                  <th className="py-2 font-medium">Source</th>
                </tr>
              </thead>
              <tbody className="tabular-nums">
                {rows.map((o) => (
                  <tr key={o.id} className="border-t border-border">
                    <td className="py-2 pr-3 text-muted">{formatDateTime(o.filled_at ?? o.submitted_at)}</td>
                    <td className="py-2 pr-3 font-medium">{o.symbol}</td>
                    <td className="py-2 pr-3">{o.side.toUpperCase()}</td>
                    <td className="py-2 pr-3 text-right">{filledQuantity(o)}</td>
                    <td className="py-2 pr-3 text-right">{formatMoney(o.average_fill_price)}</td>
                    <td className="py-2 pr-3 text-right">{formatMoney(filledValue(o))}</td>
                    <td className="py-2 pr-3">
                      <Badge tone={orderStatusTone(o.status)}>{formatOrderStatus(o.status)}</Badge>
                    </td>
                    <td className="py-2">
                      {o.source === "AGENT" && o.cycle_id ? (
                        <Link href={`/audit?cycle=${o.cycle_id}`} className="text-brand hover:underline">
                          Agent cycle
                        </Link>
                      ) : (
                        <span className="text-muted">{formatOrderSource(o.source)}</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </ScrollableTable>
          {list.length > HISTORY_ROWS && (
            <ShowAllButton showAll={showAll} total={list.length} onToggle={setShowAll} />
          )}
        </div>
      )}
    </section>
  );
}

/** "5" when everything filled, "3 of 5" for a partial fill, the order size if nothing did. */
function filledQuantity(o: OrderHistoryItem): string {
  const ordered = formatOrderQuantity(o);
  const filled = Number(o.filled_qty);
  if (!Number.isFinite(filled) || filled <= 0) return ordered;
  return o.qty !== null && Number(o.qty) !== filled ? `${o.filled_qty} of ${ordered}` : o.filled_qty;
}

function ShowAllButton({
  showAll,
  total,
  onToggle,
}: {
  showAll: boolean;
  total: number;
  onToggle: (value: boolean) => void;
}) {
  return (
    <button
      type="button"
      onClick={() => onToggle(!showAll)}
      className="mt-3 rounded-lg border border-border px-3 py-1.5 text-xs hover:bg-surface-muted"
    >
      {showAll ? "Show fewer" : `Show all ${total}`}
    </button>
  );
}
