"use client";

import type { AlpacaPosition } from "@/lib/broker/broker-api";
import { formatMoney, formatPercent, formatSignedMoney, signTone } from "@/lib/format";
import { ScrollableTable } from "@/components/ui/scrollable-table";
import { buildAllocation, buildHoldings } from "@/lib/portfolio/holdings";

const toneText = { positive: "text-positive", negative: "text-negative", neutral: "" };

function formatShare(share: number | null): string {
  return share === null ? "—" : `${(share * 100).toFixed(1)}%`;
}

/**
 * Current holdings with their P&L, beside each holding's share of equity as ranked bars
 * (one hue; cash in gray, last). Both come from Alpaca's positions and account (#226).
 */
export function HoldingsCard({
  positions,
  equity,
  cash,
}: {
  positions: AlpacaPosition[] | null;
  equity: string | null | undefined;
  cash: string | null | undefined;
}) {
  const holdings = positions ? buildHoldings(positions, equity) : [];
  const allocation = positions ? buildAllocation(positions, cash, equity) : [];

  return (
    <section className="rounded-xl border border-border bg-surface">
      <div className="flex items-baseline justify-between gap-3 px-5 pt-5">
        <h3 className="text-sm font-semibold">Holdings</h3>
        <span className="text-xs text-muted">
          {positions === null ? "" : `${positions.length} open position${positions.length === 1 ? "" : "s"}`}
        </span>
      </div>

      {positions === null ? (
        <p className="px-5 py-6 text-sm text-muted">Holdings are unavailable right now.</p>
      ) : (
        <div className="grid grid-cols-1 gap-6 p-5 lg:grid-cols-3">
          {/* min-w-0: the table scrolls inside its own box instead of widening the page. */}
          <div className="min-w-0 lg:col-span-2">
            {holdings.length === 0 ? (
              <div className="flex h-24 items-center justify-center rounded-lg border border-dashed border-border text-sm text-muted">
                No open positions. The account is all cash.
              </div>
            ) : (
              <ScrollableTable label="Holdings table">
                <table className="w-full min-w-[640px] text-left text-sm">
                  <thead className="text-xs uppercase tracking-wide text-muted">
                    <tr>
                      <th className="py-2 pr-3 font-medium">Symbol</th>
                      <th className="py-2 pr-3 text-right font-medium">Qty</th>
                      <th className="py-2 pr-3 text-right font-medium">Avg cost</th>
                      <th className="py-2 pr-3 text-right font-medium">Last price</th>
                      <th className="py-2 pr-3 text-right font-medium">Market value</th>
                      <th className="py-2 pr-3 text-right font-medium">Unrealized P&amp;L</th>
                      <th className="py-2 text-right font-medium">Of equity</th>
                    </tr>
                  </thead>
                  <tbody className="tabular-nums">
                    {holdings.map((h) => (
                      <tr key={h.symbol} className="border-t border-border">
                        <td className="py-2 pr-3 font-medium">{h.symbol}</td>
                        <td className="py-2 pr-3 text-right">{h.qty ?? "—"}</td>
                        <td className="py-2 pr-3 text-right">{formatMoney(h.avgCost)}</td>
                        <td className="py-2 pr-3 text-right">{formatMoney(h.lastPrice)}</td>
                        <td className="py-2 pr-3 text-right">{formatMoney(h.marketValue)}</td>
                        <td className={`py-2 pr-3 text-right ${toneText[signTone(h.unrealizedPnl)]}`}>
                          {formatSignedMoney(h.unrealizedPnl)}{" "}
                          <span className="text-xs">({formatPercent(h.unrealizedPct)})</span>
                        </td>
                        <td className="py-2 text-right">{formatShare(h.allocation)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </ScrollableTable>
            )}
          </div>

          <div className="min-w-0">
            <h4 className="text-xs font-medium uppercase tracking-wide text-muted">Allocation</h4>
            {allocation.length === 0 ? (
              <p className="mt-3 text-sm text-muted">—</p>
            ) : (
              <ul className="mt-3 space-y-2.5" aria-label="Allocation of equity">
                {allocation.map((row) => (
                  <li
                    key={row.label}
                    className="flex items-center gap-3 text-sm"
                    title={`${row.label}: ${formatMoney(row.value)} (${formatShare(row.share)})`}
                  >
                    <span className="w-12 shrink-0 font-medium">{row.label}</span>
                    <span className="h-2.5 flex-1 rounded-r bg-surface-muted" aria-hidden>
                      <span
                        className={`block h-full rounded-r ${row.kind === "cash" ? "bg-muted/50" : "bg-brand"}`}
                        style={{ width: `${Math.min(Math.max(row.share, 0), 1) * 100}%` }}
                      />
                    </span>
                    <span className="w-14 shrink-0 text-right tabular-nums text-muted">
                      {formatShare(row.share)}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
