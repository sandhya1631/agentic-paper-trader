"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";

/**
 * A wide table that scrolls sideways inside its card, with a visible cue when it does
 * (#226, G-31): at phone width the dashboard's tables are wider than the screen, and their
 * last columns (e.g. the Agent cycle link) started off-screen with no hint.
 *
 * Only when the table overflows: a "Scroll sideways" line above it, which stays put while
 * scrolling so the layout never jumps, and a fade at the right edge until the end is reached.
 * The scroll box is focusable, so keyboard users can scroll it with the arrow keys.
 */
export function ScrollableTable({ label, children }: { label: string; children: ReactNode }) {
  const ref = useRef<HTMLDivElement | null>(null);
  const [overflows, setOverflows] = useState(false);
  const [atEnd, setAtEnd] = useState(false);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => {
      setOverflows(el.scrollWidth > el.clientWidth + 1);
      setAtEnd(el.scrollLeft + el.clientWidth >= el.scrollWidth - 1);
    };
    measure();
    el.addEventListener("scroll", measure, { passive: true });
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(measure) : null;
    ro?.observe(el);
    return () => {
      el.removeEventListener("scroll", measure);
      ro?.disconnect();
    };
  }, []);

  return (
    <div>
      {overflows && (
        <p className="mb-2 text-xs text-muted">
          Scroll sideways for more columns <span aria-hidden>→</span>
        </p>
      )}
      <div className="relative">
        <div
          ref={ref}
          className="overflow-x-auto"
          role="region"
          aria-label={label}
          tabIndex={0}
        >
          {children}
        </div>
        {overflows && !atEnd && (
          <div
            aria-hidden
            data-testid="scroll-fade"
            className="pointer-events-none absolute inset-y-0 right-0 w-10"
            style={{ background: "linear-gradient(to left, var(--surface), transparent)" }}
          />
        )}
      </div>
    </div>
  );
}
