import { describe, expect, it } from "vitest";

import { paymentPurpose } from "./paymentPurpose";

describe("paymentPurpose", () => {
  it("writes id and surname", () => {
    expect(paymentPurpose([11], "Костельна")).toBe("11 Костельна");
  });

  it("lists every household, sorted", () => {
    expect(paymentPurpose([9, 2], "Коваленко")).toBe("2 Коваленко, 9 Коваленко");
  });

  it("omits a missing surname", () => {
    expect(paymentPurpose([5])).toBe("5");
  });
});
