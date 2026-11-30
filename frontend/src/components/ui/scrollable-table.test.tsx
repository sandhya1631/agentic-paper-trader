// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { ScrollableTable } from "./scrollable-table";

const originals = {
  scrollWidth: Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollWidth"),
  clientWidth: Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth"),
};

/** jsdom has no layout: give every element these widths. */
function setWidths(scrollWidth: number, clientWidth: number) {
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", {
    configurable: true,
    get: () => scrollWidth,
  });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get: () => clientWidth,
  });
}

afterEach(() => {
  cleanup();
  for (const [name, descriptor] of Object.entries(originals)) {
    if (descriptor) Object.defineProperty(HTMLElement.prototype, name, descriptor);
  }
});

function renderTable() {
  return render(
    <ScrollableTable label="Purchase and sale history table">
      <table>
        <tbody>
          <tr>
            <td>wide</td>
          </tr>
        </tbody>
      </table>
    </ScrollableTable>,
  );
}

describe("ScrollableTable (G-31)", () => {
  it("shows a sideways-scroll hint and a right-edge fade when the table is wider than its box", () => {
    setWidths(760, 292); // the history table at 390 px

    renderTable();

    expect(screen.getByText(/Scroll sideways for more columns/)).toBeTruthy();
    expect(screen.getByTestId("scroll-fade")).toBeTruthy();
    const region = screen.getByRole("region", { name: "Purchase and sale history table" });
    expect(region.getAttribute("tabindex")).toBe("0"); // keyboard-scrollable
  });

  it("drops the fade at the end of the scroll but keeps the hint, so nothing jumps", () => {
    setWidths(760, 292);
    renderTable();
    const region = screen.getByRole("region", { name: "Purchase and sale history table" });

    region.scrollLeft = 760 - 292;
    fireEvent.scroll(region);

    expect(screen.queryByTestId("scroll-fade")).toBeNull();
    expect(screen.getByText(/Scroll sideways for more columns/)).toBeTruthy();
  });

  it("shows neither when the table fits", () => {
    setWidths(900, 1100); // desktop

    renderTable();

    expect(screen.queryByText(/Scroll sideways/)).toBeNull();
    expect(screen.queryByTestId("scroll-fade")).toBeNull();
  });
});
