import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

async function loadModule() {
  vi.resetModules();
  return import("./app-config");
}

describe("useTestMode", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("reflects the backend flag and fetches once for every caller", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ test_mode: true }));
    vi.stubGlobal("fetch", fetchMock);
    const { useTestMode } = await loadModule();

    const first = useTestMode();
    expect(first.value).toBe(false);
    const second = useTestMode();
    await flushPromises();

    expect(first.value).toBe(true);
    expect(second.value).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("stays off when the backend says so", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({ test_mode: false })));
    const { useTestMode } = await loadModule();

    const testMode = useTestMode();
    await flushPromises();

    expect(testMode.value).toBe(false);
  });

  it("retries on the next call after a network failure", async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockResolvedValueOnce(jsonResponse({ test_mode: true }));
    vi.stubGlobal("fetch", fetchMock);
    const { useTestMode } = await loadModule();

    const testMode = useTestMode();
    await flushPromises();
    expect(testMode.value).toBe(false);

    useTestMode();
    await flushPromises();
    expect(testMode.value).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
