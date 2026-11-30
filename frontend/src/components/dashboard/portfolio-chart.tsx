"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Area, AreaChart, CartesianGrid, Tooltip, XAxis, YAxis } from "recharts";
import type { PortfolioHistory, PortfolioRange } from "@/lib/broker/broker-api";
import { formatMoney, formatPercent, formatSignedMoney, signTone } from "@/lib/format";
import {
  PORTFOLIO_RANGES,
  axisTicks,
  formatAxisMoney,
  formatAxisTime,
  formatPointTime,
  periodLabel,
  summarizeHistory,
  toChartPoints,
  valueAxis,
  type ChartPoint,
} from "@/lib/portfolio/portfolio-history";

/** Plot plus x-axis band: the box never changes height, so refreshes don't move the page. */
const CHART_HEIGHT = 240;
const DEFAULT_WIDTH = 640;

const toneText = { positive: "text-positive", negative: "text-negative", neutral: "text-muted" };

function useMeasuredWidth(): [React.RefObject<HTMLDivElement | null>, number] {
  const ref = useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(DEFAULT_WIDTH);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver((entries) => {
      const w = entries[0]?.contentRect.width;
      if (w && w > 0) setWidth(Math.floor(w));
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, width];
}

/**
 * The dashboard's lead card (#226): the portfolio value as the hero figure, its change
 * over the selected range, range buttons, and Alpaca's equity history as one area series
 * (brand hue, 2px line, 10% wash, hairline grid, crosshair readout). A text summary
 * under the chart carries the same numbers without hovering.
 */
export function PortfolioChartCard({
  equity,
  history,
  range,
  onRangeChange,
  switching,
  error,
}: {
  equity: string | null | undefined;
  history: PortfolioHistory | null;
  range: PortfolioRange;
  onRangeChange: (range: PortfolioRange) => void;
  /** A new range is loading: the previous render stays, dimmed. */
  switching: boolean;
  error: string | null;
}) {
  const shown = history?.range === range ? history : null;
  // While a new range loads, the previous one stays on screen, labelled as what it is.
  const chartRange = history?.range ?? range;
  const points = useMemo(() => toChartPoints(history), [history]);
  // Evenly spaced points (an index axis): nights and weekends take no room, as in broker apps.
  const rows = useMemo(() => points.map((p, i) => ({ ...p, i })), [points]);
  const summary = useMemo(() => summarizeHistory(history), [history]);
  const period = periodLabel(chartRange, points);
  const axis = useMemo(() => valueAxis(points), [points]);
  const [ref, width] = useMeasuredWidth();
  const tone = signTone(summary?.change);

  return (
    <section className="rounded-xl border border-border bg-surface p-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <p className="text-xs font-medium uppercase tracking-wide text-muted">Portfolio value</p>
          <p className="mt-1 text-4xl font-semibold sm:text-5xl">{formatMoney(equity)}</p>
          <p className="mt-2 min-h-5 text-sm" aria-live="polite">
            {summary && shown ? (
              <>
                <span className={`font-medium ${toneText[tone]}`}>
                  {formatSignedMoney(summary.change)}
                  {summary.changePct !== null ? ` (${formatPercent(summary.changePct)})` : ""}
                </span>{" "}
                <span className="text-muted">{period}</span>
              </>
            ) : (
              <span className="text-muted">&nbsp;</span>
            )}
          </p>
        </div>
        <div role="group" aria-label="Chart range" className="flex rounded-lg border border-border p-0.5">
          {PORTFOLIO_RANGES.map((r) => (
            <button
              key={r.key}
              type="button"
              aria-pressed={r.key === range}
              onClick={() => onRangeChange(r.key)}
              className={`min-w-10 rounded-md px-2.5 py-1 text-xs font-semibold ${
                r.key === range ? "bg-brand text-brand-foreground" : "text-muted hover:bg-surface-muted"
              }`}
            >
              {r.label}
            </button>
          ))}
        </div>
      </div>

      <div ref={ref} className="mt-4" style={{ height: CHART_HEIGHT }}>
        {points.length > 0 ? (
          <div
            role="img"
            aria-label={chartLabel(summary, period)}
            className={`transition-opacity ${switching ? "opacity-50" : ""}`}
          >
            <AreaChart
              width={width}
              height={CHART_HEIGHT}
              data={rows}
              margin={{ top: 8, right: 8, bottom: 0, left: 0 }}
            >
              <CartesianGrid vertical={false} stroke="var(--border)" />
              <XAxis
                dataKey="i"
                type="number"
                domain={[0, Math.max(rows.length - 1, 1)]}
                allowDecimals={false}
                ticks={axisTicks(chartRange, points)}
                tickFormatter={(i: number) =>
                  rows[i] ? formatAxisTime(chartRange, rows[i].t) : ""
                }
                tick={{ fontSize: 11, fill: "var(--muted)" }}
                axisLine={{ stroke: "var(--border)" }}
                tickLine={false}
                minTickGap={32}
              />
              <YAxis
                domain={axis.domain}
                ticks={axis.ticks}
                interval={0}
                tickFormatter={formatAxisMoney}
                tick={{ fontSize: 11, fill: "var(--muted)" }}
                axisLine={false}
                tickLine={false}
                width={76}
              />
              <Tooltip
                content={<ChartReadout range={chartRange} />}
                cursor={{ stroke: "var(--muted)", strokeWidth: 1 }}
                isAnimationActive={false}
              />
              <Area
                type="linear"
                dataKey="equity"
                name="Portfolio value"
                stroke="var(--brand)"
                strokeWidth={2}
                fill="var(--brand)"
                fillOpacity={0.1}
                dot={false}
                activeDot={{ r: 4, fill: "var(--brand)", stroke: "var(--surface)", strokeWidth: 2 }}
                isAnimationActive={false}
              />
            </AreaChart>
          </div>
        ) : (
          <div className="flex h-full items-center justify-center rounded-lg border border-dashed border-border text-sm text-muted">
            {error ?? (switching ? "Loading history..." : "No portfolio history for this range yet.")}
          </div>
        )}
      </div>

      {summary && points.length > 0 ? (
        <p className="mt-3 text-xs text-muted">
          {`High ${formatMoney(summary.high)} · Low ${formatMoney(summary.low)} · Start ${formatMoney(
            summary.start,
          )}`}
          {error ? ` · ${error}` : ""}
        </p>
      ) : (
        <p className="mt-3 text-xs text-muted">&nbsp;</p>
      )}
    </section>
  );
}

function chartLabel(summary: ReturnType<typeof summarizeHistory>, period: string): string {
  if (!summary) return `Portfolio value, ${period}`;
  return (
    `Portfolio value, ${period}: from ${formatMoney(summary.start)} to ${formatMoney(summary.end)}` +
    ` (${formatSignedMoney(summary.change)}). High ${formatMoney(summary.high)}, low ${formatMoney(
      summary.low,
    )}.`
  );
}

/** The hover readout: the value leads, the time follows. */
function ChartReadout({
  active,
  payload,
  range,
}: {
  active?: boolean;
  payload?: { payload: ChartPoint }[];
  range: PortfolioRange;
}) {
  if (!active || !payload || payload.length === 0) return null;
  const point = payload[0].payload;
  return (
    <div className="rounded-lg border border-border bg-surface px-3 py-2 shadow-sm">
      <p className="text-sm font-semibold">{formatMoney(point.equity)}</p>
      <p className="text-xs text-muted">{formatPointTime(range, point.t)}</p>
    </div>
  );
}
