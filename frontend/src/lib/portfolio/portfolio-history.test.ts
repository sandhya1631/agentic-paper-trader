import { describe, expect, it } from "vitest";
import type { PortfolioHistory } from "@/lib/broker/broker-api";
import {
  DEFAULT_RANGE,
  axisTicks,
  PORTFOLIO_RANGES,
  formatAxisMoney,
  formatAxisTime,
  formatPointTime,
  periodLabel,
  summarizeHistory,
  toChartPoints,
  valueAxis,
} from "./portfolio-history";

function history(equities: (string | null)[], base: string | null = null): PortfolioHistory {
  return {
    range: "1M",
    timeframe: "1D",
    base_value: base,
    points: equities.map((equity, i) => ({
      timestamp: new Date(Date.UTC(2026, 10, 2 + i, 21)).toISOString(),
      equity: equity as string,
      profit_loss: null,
      profit_loss_pct: null,
    })),
  };
}

describe("ranges", () => {
  it("offers the five broker-app ranges, defaulting to one month", () => {
    expect(PORTFOLIO_RANGES.map((r) => r.key)).toEqual(["1D", "1W", "1M", "3M", "1Y"]);
    expect(DEFAULT_RANGE).toBe("1M");
  });
});

describe("toChartPoints", () => {
  it("parses timestamps and values and skips unreadable points", () => {
    const points = toChartPoints(history(["100000", "abc", "100500.5"]));
    expect(points.map((p) => p.equity)).toEqual([100000, 100500.5]);
    expect(points[0].t).toBe(Date.UTC(2026, 10, 2, 21));
  });

  it("is empty without a history", () => {
    expect(toChartPoints(null)).toEqual([]);
  });
});

describe("summarizeHistory", () => {
  it("measures the change from the range's base value to the latest point", () => {
    const summary = summarizeHistory(history(["100500", "101000", "99800"], "100000"));
    expect(summary).toMatchObject({ start: 100000, end: 99800, change: -200, high: 101000, low: 99800 });
    expect(summary?.changePct).toBeCloseTo(-0.002);
  });

  it("falls back to the first point without a usable base value", () => {
    expect(summarizeHistory(history(["100000", "100250"], "0"))?.change).toBe(250);
    expect(summarizeHistory(history(["100000", "100250"], null))?.start).toBe(100000);
  });

  it("is null for an empty history", () => {
    expect(summarizeHistory(history([]))).toBeNull();
  });
});

describe("valueAxis", () => {
  it("uses round ticks with air around the data", () => {
    const axis = valueAxis([
      { t: 1, equity: 99345.53 },
      { t: 2, equity: 100000 },
    ]);
    expect(axis.ticks).toEqual([99200, 99400, 99600, 99800, 100000, 100200]);
    expect(axis.domain).toEqual([99200, 100200]);
  });

  it("gives a flat line some height with whole-dollar steps", () => {
    const axis = valueAxis([
      { t: 1, equity: 100000 },
      { t: 2, equity: 100000 },
    ]);
    expect(axis.domain[0]).toBeLessThan(100000);
    expect(axis.domain[1]).toBeGreaterThan(100000);
    expect(axis.ticks.every((t) => Number.isInteger(t))).toBe(true);
  });
});

describe("labels (US/Eastern)", () => {
  const t = Date.UTC(2026, 10, 20, 15, 30); // 10:30 AM ET, Fri Nov 20 2026

  it("shows a time for 1D and a date for longer ranges", () => {
    expect(formatAxisTime("1D", t)).toBe("10:30 AM");
    expect(formatAxisTime("1M", t)).toBe("Nov 20");
    expect(formatAxisTime("1Y", t)).toBe("Nov 26");
    expect(formatAxisTime("1W", t)).toBe("Nov 20");
  });

  it("shows the time in the hover readout for short ranges", () => {
    expect(formatPointTime("1D", t)).toBe("Nov 20, 10:30 AM ET");
    expect(formatPointTime("3M", t)).toBe("Fri, Nov 20, 2026");
  });

  it("formats axis money in whole dollars", () => {
    expect(formatAxisMoney(100250.75)).toBe("$100,251");
  });
});

describe("axisTicks", () => {
  const hour = 3_600_000;
  const mon = Date.UTC(2026, 10, 16, 14, 30); // 9:30 AM ET
  const tue = Date.UTC(2026, 10, 17, 14, 30);
  const points = [mon, mon + hour, mon + 2 * hour, tue, tue + hour].map((t) => ({
    t,
    equity: 1,
  }));

  it("labels each trading day once for 1W (as point indexes)", () => {
    expect(axisTicks("1W", points)).toEqual([0, 3]);
  });

  it("lets the chart choose for the other ranges", () => {
    expect(axisTicks("1M", points)).toBeUndefined();
  });
});

describe("periodLabel", () => {
  const friday = Date.UTC(2026, 10, 27, 17, 0); // Fri Nov 27, 12:00 PM ET
  const points = [{ t: friday, equity: 1 }];

  it("says today while the chart shows today's session", () => {
    expect(periodLabel("1D", points, Date.UTC(2026, 10, 27, 20, 0))).toBe("today");
  });

  it("names the session's day on a weekend", () => {
    expect(periodLabel("1D", points, Date.UTC(2026, 10, 29, 23, 0))).toBe("on Fri, Nov 27");
  });

  it("uses the range's period otherwise", () => {
    expect(periodLabel("1W", points)).toBe("past week");
  });
});
