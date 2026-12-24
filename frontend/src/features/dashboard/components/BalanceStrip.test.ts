import { flushPromises, mount } from "@vue/test-utils";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";

import { deferred, expectLoaded, expectLoading } from "@/shared/testing/loading";
import { appPlugins, tUa } from "@/shared/testing/mount";
import { APP_LOCALE, formatUah } from "@shared/utils/format";
import type { Component } from "vue";

const { getBalance, getMe, getPaymentDetails, listMyStatements, listStatements } = vi.hoisted(() => ({
  getBalance: vi.fn(),
  getMe: vi.fn(),
  getPaymentDetails: vi.fn(),
  listMyStatements: vi.fn(),
  listStatements: vi.fn(),
}));

// The suite runs with isolate: false, so mock the API late (see AuditLogPanel.test).
let BalanceStrip: Component;
let setHouseholds: (households: { id: number; name: string }[]) => unknown;
let setPastOnly: (value: boolean) => void;

beforeAll(async () => {
  vi.resetModules();
  vi.doMock("@shared/api/billing", () => ({ getBalance, getPaymentDetails, listMyStatements, listStatements }));
  vi.doMock("@shared/api/auth", () => ({ getMe }));
  BalanceStrip = (await import("./BalanceStrip.vue")).default;
  // Same module instance as the component imports after the reset.
  const household = await import("@/features/households/useCurrentHousehold");
  setHouseholds = household.useCurrentHousehold().setHouseholds;
  setPastOnly = household.useCurrentHousehold().setPastOnly;
});

afterAll(() => {
  vi.doUnmock("@shared/api/billing");
  vi.doUnmock("@shared/api/auth");
  vi.resetModules();
});

const balance = (overrides = {}) => ({
  balance_uah: "0.00",
  household_id: 1,
  periods: [],
  total_due_uah: "0.00",
  total_paid_uah: "0.00",
  unpaid_months: 0,
  ...overrides,
});

function mountStrip() {
  return mount(BalanceStrip, {
    global: {
      plugins: appPlugins(),
      stubs: { ErrorState: true, Skeleton: true, Dialog: { template: "<div><slot /></div>" } },
    },
  });
}

describe("BalanceStrip", () => {
  beforeEach(() => {
    getBalance.mockReset();
    getPaymentDetails.mockReset().mockResolvedValue(null);
    getMe.mockReset().mockResolvedValue({ last_name: "Коваленко" });
    listMyStatements.mockReset().mockResolvedValue([]);
    listStatements.mockReset().mockResolvedValue([]);
    setHouseholds([{ id: 1, name: "Plot 1" }]);
    setPastOnly(false);
  });

  describe("past-only (no plot left)", () => {
    const details = {
      iban: "UA213223130000026007233566001",
      recipient_name: "Strumok Co-op",
      edrpou: "12345678",
    };
    const past = (id: number, amount: string) => ({
      household_id: id,
      is_current_owner: false,
      balance: balance({ household_id: id, balance_uah: amount }),
    });

    beforeEach(() => {
      setHouseholds([]);
      setPastOnly(true);
    });

    it("does not request a current-plot balance and shows what is owed on gave-up plots", async () => {
      listMyStatements.mockResolvedValue([past(9, "212.40")]);
      const wrapper = mountStrip();
      await flushPromises();

      expect(getBalance).not.toHaveBeenCalled();
      expect(wrapper.text()).toContain(tUa("balance.owe", { amount: formatUah("212.40", APP_LOCALE) }));
    });

    it("pays only for the gave-up plots that owe, referencing exactly those plots", async () => {
      getPaymentDetails.mockResolvedValue(details);
      listMyStatements.mockResolvedValue([past(9, "100.10"), past(11, "-40.00"), past(12, "50.20")]);
      const wrapper = mountStrip();
      await flushPromises();

      expect(wrapper.find(".balance-strip__pay").exists()).toBe(true);
      const props = wrapper.findComponent({ name: "PaySheet" }).props();
      expect(props.comment).toMatch(/(^|, )9 /);
      expect(props.comment).toMatch(/(^|, )12 /);
      expect(props.comment).not.toMatch(/(^|, )11 /);
      expect(props.amount).toBe("150.30");
    });

    it("shows the net owed but pays only the owing plot when another is in credit", async () => {
      getPaymentDetails.mockResolvedValue(details);
      listMyStatements.mockResolvedValue([past(21, "500.00"), past(22, "-200.00")]);
      const wrapper = mountStrip();
      await flushPromises();

      expect(wrapper.text()).toContain(tUa("balance.owe", { amount: formatUah("300.00", APP_LOCALE) }));
      const props = wrapper.findComponent({ name: "PaySheet" }).props();
      expect(props.amount).toBe("500.00");
      expect(props.comment).toMatch(/(^|, )21 /);
      expect(props.comment).not.toMatch(/(^|, )22 /);
    });

    it("offers no Pay when gave-up plots are all paid or in credit", async () => {
      getPaymentDetails.mockResolvedValue(details);
      listMyStatements.mockResolvedValue([past(9, "-40.00")]);
      const wrapper = mountStrip();
      await flushPromises();

      expect(wrapper.find(".balance-strip__pay").exists()).toBe(false);
    });
  });

  it("says what is owed and how many months are unpaid", async () => {
    getBalance.mockResolvedValue(balance({ balance_uah: "250.00", unpaid_months: 2 }));
    const wrapper = mountStrip();
    await flushPromises();

    expect(wrapper.text()).toContain(tUa("balance.owe", { amount: formatUah("250.00", APP_LOCALE) }));
    expect(wrapper.text()).toContain(tUa("balance.unpaidMonths", { count: 2 }));
  });

  it("still counts what is owed on a plot the user gave up", async () => {
    getBalance.mockResolvedValue(balance({ balance_uah: "100.00" }));
    listMyStatements.mockResolvedValue([
      { household_id: 9, is_current_owner: false, balance: balance({ balance_uah: "212.00" }) },
    ]);
    const wrapper = mountStrip();
    await flushPromises();

    expect(wrapper.text()).toContain(tUa("balance.owe", { amount: formatUah("312.00", APP_LOCALE) }));
  });

  it("shows a positive all-paid-up state, not an absent element", async () => {
    getBalance.mockResolvedValue(balance());
    const wrapper = mountStrip();
    await flushPromises();

    expect(wrapper.text()).toContain("Усе сплачено");
  });

  it("shows a credit when the household has overpaid", async () => {
    getBalance.mockResolvedValue(balance({ balance_uah: "-40.00" }));
    const wrapper = mountStrip();
    await flushPromises();

    expect(wrapper.text()).toContain(tUa("balance.credit", { amount: formatUah("40.00", APP_LOCALE) }));
  });

  it("never claims everything is paid when the balance failed to load", async () => {
    getBalance.mockRejectedValue(new Error("down"));
    const wrapper = mountStrip();
    await flushPromises();

    expect(wrapper.text()).not.toContain(tUa("balance.paidUp"));
    expect(wrapper.findComponent({ name: "ErrorState" }).exists()).toBe(true);
  });

  it("names the household only when the user has more than one", async () => {
    getBalance.mockResolvedValue(balance({ balance_uah: "10.00", unpaid_months: 1 }));
    setHouseholds([
      { id: 1, name: "Plot 1" },
      { id: 2, name: "Plot 2" },
    ]);
    const wrapper = mountStrip();
    await flushPromises();

    expect(wrapper.find(".balance-strip__household").text()).toBe("Plot 1");
  });

  describe("pay action", () => {
    const details = {
      iban: "UA213223130000026007233566001",
      recipient_name: "Strumok Co-op",
      edrpou: "12345678",
    };

    it("offers Pay with this plot's balance when money is owed and details exist", async () => {
      getBalance.mockResolvedValue(balance({ balance_uah: "250.50" }));
      getPaymentDetails.mockResolvedValue(details);
      const wrapper = mountStrip();
      await flushPromises();

      expect(wrapper.find(".balance-strip__pay").exists()).toBe(true);

      expect(wrapper.findComponent({ name: "PaySheet" }).props()).toMatchObject({
        amount: "250.50",
        iban: details.iban,
        recipient: "Strumok Co-op",
        edrpou: "12345678",
        comment: "1 Коваленко",
      });
    });

    it("offers Pay for the open month's estimate once the reading is in", async () => {
      getBalance.mockResolvedValue(balance({ balance_uah: "100.00" }));
      listStatements.mockResolvedValue([{ status: "provisional", total_uah: "150.25" }]);
      getPaymentDetails.mockResolvedValue(details);
      const wrapper = mountStrip();
      await flushPromises();

      expect(wrapper.findComponent({ name: "PaySheet" }).props("amount")).toBe("250.25");
    });

    it("offers Pay with only the estimate when nothing is closed yet", async () => {
      getBalance.mockResolvedValue(balance());
      listStatements.mockResolvedValue([{ status: "provisional", total_uah: "80.00" }]);
      getPaymentDetails.mockResolvedValue(details);
      const wrapper = mountStrip();
      await flushPromises();

      expect(wrapper.find(".balance-strip__pay").exists()).toBe(true);
      expect(wrapper.findComponent({ name: "PaySheet" }).props("amount")).toBe("80.00");
    });

    it("references only the current plot when the user holds several", async () => {
      getBalance.mockResolvedValue(balance({ balance_uah: "300.00" }));
      getPaymentDetails.mockResolvedValue(details);
      setHouseholds([
        { id: 1, name: "Plot 1" },
        { id: 2, name: "Plot 2" },
      ]);
      const wrapper = mountStrip();
      await flushPromises();

      const props = wrapper.findComponent({ name: "PaySheet" }).props();
      expect(props.comment).toMatch(/(^|, )1 /);
      expect(props.comment).not.toMatch(/(^|, )2 /);
    });

    it("hides Pay when nothing is owed", async () => {
      getBalance.mockResolvedValue(balance({ balance_uah: "-10.00" }));
      getPaymentDetails.mockResolvedValue(details);
      const wrapper = mountStrip();
      await flushPromises();

      expect(wrapper.find(".balance-strip__pay").exists()).toBe(false);
    });

    it("hides Pay when the administrator has not set payment details", async () => {
      getBalance.mockResolvedValue(balance({ balance_uah: "250.00" }));
      const wrapper = mountStrip();
      await flushPromises();

      expect(wrapper.find(".balance-strip__pay").exists()).toBe(false);
    });

    it("keeps the balance visible when payment details fail to load", async () => {
      getBalance.mockResolvedValue(balance({ balance_uah: "250.00" }));
      getPaymentDetails.mockRejectedValue(new Error("boom"));
      const wrapper = mountStrip();
      await flushPromises();

      expect(wrapper.text()).toContain(tUa("balance.owe", { amount: formatUah("250.00", APP_LOCALE) }));
      expect(wrapper.find(".balance-strip__pay").exists()).toBe(false);
    });
  });

  it("shows aria-busy skeletons while loading and none once loaded", async () => {
    const gate = deferred<unknown>();
    getBalance.mockReturnValue(gate.promise);
    const wrapper = mountStrip();
    await nextTick();

    expectLoading(wrapper);

    gate.resolve(balance());
    await flushPromises();

    expectLoaded(wrapper);
  });
});
