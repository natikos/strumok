// The backend matcher reads the leading "<id> <surname>" (and older `STR-<id>`
// references); keep the format in sync with backend/app/api/bank/matching.

// One "<id> <surname>" entry per household, e.g. "11 Костельна".
export function paymentPurpose(householdIds: number[], surname = ""): string {
  return [...householdIds]
    .sort((a, b) => a - b)
    .map((id) => [String(id), surname.trim()].filter(Boolean).join(" "))
    .join(", ");
}
