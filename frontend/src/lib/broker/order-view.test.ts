import { describe, expect, it } from "vitest";
import {
  formatOrderQuantity,
  formatOrderSource,
  formatOrderStatus,
  orderStatusTone,
} from "./order-view";

describe("formatOrderQuantity", () => {
  it("shows the share quantity of a regular order", () => {
    expect(formatOrderQuantity({ qty: "5", notional: null })).toBe("5");
  });

  it("shows the dollar amount of a notional order (qty null)", () => {
    expect(formatOrderQuantity({ qty: null, notional: "100" })).toBe("$100.00 notional");
    expect(formatOrderQuantity({ qty: null, notional: "1250.5" })).toBe("$1,250.50 notional");
  });

  it("renders an em dash when neither is present", () => {
    expect(formatOrderQuantity({ qty: null, notional: null })).toBe("—");
  });
});

describe("order status and source labels (#226)", () => {
  it("turns Alpaca's status into a readable label", () => {
    expect(formatOrderStatus("partially_filled")).toBe("Partially filled");
    expect(formatOrderStatus("filled")).toBe("Filled");
    expect(formatOrderStatus("")).toBe("—");
  });

  it("colors only filled and rejected orders", () => {
    expect(orderStatusTone("filled")).toBe("positive");
    expect(orderStatusTone("rejected")).toBe("negative");
    expect(orderStatusTone("canceled")).toBe("neutral");
    expect(orderStatusTone("new")).toBe("neutral");
  });

  it("names each source", () => {
    expect(formatOrderSource("AGENT")).toBe("Agent");
    expect(formatOrderSource("MANUAL")).toBe("Manual ticket");
    expect(formatOrderSource("EXTERNAL")).toBe("External");
  });
});
