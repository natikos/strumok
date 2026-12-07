import { ref } from "vue";

import { appApiClient } from "./client";

// Fetched once per page load and shared by every caller. Unknown until the
// request lands, so the banner stays hidden rather than flashing. A failed
// request (offline start) is forgotten, so the next caller tries again.
const testMode = ref(false);
let request: Promise<void> | null = null;

export function useTestMode() {
  request ??= appApiClient
    .GET("/app-config")
    .then(({ data }) => {
      testMode.value = data?.test_mode ?? false;
    })
    .catch(() => {
      request = null;
    });
  return testMode;
}
