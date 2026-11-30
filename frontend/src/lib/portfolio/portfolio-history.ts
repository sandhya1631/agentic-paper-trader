/**
 * Portfolio-value chart helpers (#226): ranges, chart points, the change over a range,
 * and axis/tooltip labels. React-free for the node test environment.
 */
import type { PortfolioHistory, PortfolioRange } from "@/lib/broker/broker-api";
import { toNumber } from "@/lib/format";

export const PORTFOLIO_RANGES: { key: PortfolioRange; label: string; period: string }[] = [
  { key: "1D", label: "1D", period: "today" },
  { key: "1W", label: "1W", period: "past week" },
  { key: "1M", label: "1M", period: "past month" },
  { key: "3M", label: "3M", period: "past 3 months" },
  { key: "1Y", label: "1Y", period: "past year" },
];

export const DEFAULT_RANGE: PortfolioRange = "1M";

/** Market time: every label is in US/Eastern, whatever the viewer's time zone. */
const MARKET_TIME_ZONE = "America/New_York";

export interface ChartPoint {
  /** Epoch milliseconds. */
  t: number;
  equity: number;
}

export function toChartPoints(history: PortfolioHistory | null): ChartPoint[] {
  if (!history) return [];
  const points: ChartPoint[] = [];
  for (const p of history.points) {
    const t = Date.parse(p.timestamp);
    const equity = toNumber(p.equity);
    if (Number.isFinite(t) && equity !== null) points.push({ t, equity });
  }
  return points;
}

export interface HistorySummary {
  start: number;
  end: number;
  change: number;
  /** A fraction of `start`, or null when `start` is 0. */
  changePct: number | null;
  high: number;
  low: number;
}

/**
 * The change over the range: from Alpaca's `base_value` (the equity when the range
 * began, which for 1D is the previous close) to the latest point; from the first
 * point when there is no usable base value.
 */
export function summarizeHistory(history: PortfolioHistory | null): HistorySummary | null {
  const points = toChartPoints(history);
  if (points.length === 0) return null;
  const base = toNumber(history?.base_value);
  const start = base !== null && base > 0 ? base : points[0].equity;
  const end = points[points.length - 1].equity;
  const values = points.map((p) => p.equity);
  return {
    start,
    end,
    change: end - start,
    changePct: start !== 0 ? (end - start) / start : null,
    high: Math.max(...values),
    low: Math.min(...values),
  };
}

export interface ValueAxis {
  domain: [number, number];
  ticks: number[];
}

/**
 * A y-axis with round ticks (steps of 1, 2 or 5 x 10^n dollars) and a little air above
 * and below the data, so the line never sits on the chart's edge and a flat line still
 * has height.
 */
export function valueAxis(points: ChartPoint[], tickCount = 4): ValueAxis {
  if (points.length === 0) return { domain: [0, 1], ticks: [0, 1] };
  const values = points.map((p) => p.equity);
  const pad = Math.max((Math.max(...values) - Math.min(...values)) * 0.05, 4);
  const low = Math.min(...values) - pad;
  const high = Math.max(...values) + pad;
  const rough = (high - low) / tickCount;
  const magnitude = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 5, 10].map((m) => m * magnitude).find((s) => s >= rough) ?? rough;
  const first = Math.floor(low / step) * step;
  const last = Math.ceil(high / step) * step;
  const ticks: number[] = [];
  for (let v = first; v <= last + step / 2; v += step) ticks.push(Math.round(v * 1e6) / 1e6);
  return { domain: [ticks[0], ticks[ticks.length - 1]], ticks };
}

const intraday = new Set<PortfolioRange>(["1D"]);

/** An x-axis tick: a time for 1D, month and year for 1Y, the date otherwise. */
export function formatAxisTime(range: PortfolioRange, t: number): string {
  const date = new Date(t);
  if (intraday.has(range)) {
    return date.toLocaleTimeString("en-US", {
      hour: "numeric",
      minute: "2-digit",
      timeZone: MARKET_TIME_ZONE,
    });
  }
  if (range === "1Y") {
    return date.toLocaleDateString("en-US", {
      month: "short",
      year: "2-digit",
      timeZone: MARKET_TIME_ZONE,
    });
  }
  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    timeZone: MARKET_TIME_ZONE,
  });
}

function marketDay(t: number): string {
  return new Date(t).toLocaleDateString("en-US", { timeZone: MARKET_TIME_ZONE });
}

/**
 * Explicit x-axis ticks, as point indexes (the chart spaces points evenly, so nights and
 * weekends take no room): for 1W (hourly points) the first point of each trading day, so
 * each day is labelled once; undefined lets the chart choose for the other ranges.
 */
export function axisTicks(range: PortfolioRange, points: ChartPoint[]): number[] | undefined {
  if (range !== "1W") return undefined;
  const ticks: number[] = [];
  let lastDay = "";
  points.forEach((p, index) => {
    const day = marketDay(p.t);
    if (day !== lastDay) {
      ticks.push(index);
      lastDay = day;
    }
  });
  return ticks;
}

/**
 * How to name the selected range next to its change: the range's period ("past week"),
 * except for 1D outside a session's day, when the chart shows the last session: "on Fri,
 * Nov 27" rather than "today".
 */
export function periodLabel(
  range: PortfolioRange,
  points: ChartPoint[],
  now: number = Date.now(),
): string {
  const period = PORTFOLIO_RANGES.find((r) => r.key === range)?.period ?? "";
  if (range !== "1D" || points.length === 0) return period;
  const last = points[points.length - 1].t;
  if (marketDay(last) === marketDay(now)) return period;
  return `on ${new Date(last).toLocaleDateString("en-US", {
    weekday: "short",
    month: "short",
    day: "numeric",
    timeZone: MARKET_TIME_ZONE,
  })}`;
}

/** The hover readout's time: date and time for 1D/1W, the date otherwise. */
export function formatPointTime(range: PortfolioRange, t: number): string {
  const date = new Date(t);
  if (range === "1D" || range === "1W") {
    return `${date.toLocaleString("en-US", {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
      timeZone: MARKET_TIME_ZONE,
    })} ET`;
  }
  return date.toLocaleDateString("en-US", {
    weekday: "short",
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: MARKET_TIME_ZONE,
  });
}

/** A whole-dollar axis value, e.g. `$100,250`. */
export function formatAxisMoney(value: number): string {
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 0,
  }).format(value);
}
