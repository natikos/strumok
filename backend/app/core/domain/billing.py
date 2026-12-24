from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from app.core.time import now_utc_aware

# Residents are in Kyiv; "the current period" must follow Kyiv local time, not
# server UTC, or a resident near midnight on the 1st sees the wrong month (issue
# #141).
KYIV_TZ = ZoneInfo("Europe/Kyiv")

# Submission window: days 1-5 of the month, Kyiv time. Mirrors DEADLINE_DAY in
# frontend/src/shared/utils/deadline.ts; keep the two in sync.
SUBMISSION_OPEN_DAY = 1
SUBMISSION_DEADLINE_DAY = 5


def previous_period(period: str) -> str:
    year, month = (int(part) for part in period.split("-"))
    if month == 1:
        return f"{year - 1}-12"
    return f"{year}-{month - 1:02d}"


def next_period(period: str) -> str:
    year, month = (int(part) for part in period.split("-"))
    if month == 12:
        return f"{year + 1}-01"
    return f"{year}-{month + 1:02d}"


def period_window_closed(period: str, now: datetime | None = None) -> bool:
    """Whether the submission window for `period` is over: it runs through day
    SUBMISSION_DEADLINE_DAY of the following month, Kyiv time. Only then may
    the administrator close the period."""
    reference = (now if now is not None else kyiv_now()).astimezone(KYIV_TZ)
    year, month = (int(part) for part in next_period(period).split("-"))
    first_day_after_window = datetime(
        year, month, SUBMISSION_DEADLINE_DAY + 1, tzinfo=KYIV_TZ
    )
    return reference >= first_day_after_window


def kyiv_now() -> datetime:
    return now_utc_aware().astimezone(KYIV_TZ)


def current_billing_period(now: datetime | None = None) -> str:
    """The period residents currently submit a reading for (the prior calendar
    month), based on Kyiv local time. Pass `now` (a tz-aware datetime) in tests;
    live callers get the actual current Kyiv time."""
    reference = now if now is not None else kyiv_now()
    return previous_period(reference.astimezone(KYIV_TZ).strftime("%Y-%m"))


CENT = Decimal("0.01")


def derive_usage(
    previous_value: Decimal | None,
    value: Decimal,
    *,
    previous_is_estimate: bool = False,
    last_real_value: Decimal | None = None,
) -> Decimal:
    """kWh used since the previous reading. The first reading is a baseline
    (no usage), and a meter that reads lower than before counts as zero.

    Measured against an *estimate*, a lower real reading is a true-up, not a
    meter fault: the difference stays negative so the over-estimate comes back
    as a credit instead of being clamped away. The credit never exceeds what
    was estimated: a reading below the last *real* one (`last_real_value`) is
    treated as that value, so a typo can't turn into free kWh."""
    if previous_value is None:
        return Decimal("0")
    if previous_is_estimate:
        if last_real_value is not None:
            value = max(value, last_real_value)
        return value - previous_value
    return max(value - previous_value, Decimal("0"))


def derive_usage_across_replacement(
    previous_value: Decimal | None,
    value: Decimal,
    *,
    old_final: Decimal,
    new_start: Decimal,
    previous_is_estimate: bool = False,
    last_real_value: Decimal | None = None,
) -> Decimal:
    """kWh in a period where the meter was replaced: what the old meter
    recorded after the previous reading, plus what the new one recorded since
    its starting value."""
    return derive_usage(
        previous_value,
        old_final,
        previous_is_estimate=previous_is_estimate,
        last_real_value=last_real_value,
    ) + max(value - new_start, Decimal("0"))


def virtual_value_after_replacement(
    previous_value: Decimal,
    usage: Decimal,
    *,
    old_final: Decimal,
    new_start: Decimal,
    previous_is_estimate: bool = False,
    last_real_value: Decimal | None = None,
) -> Decimal:
    """The estimated reading of a period in which the meter was replaced, on the
    new meter's scale: `usage` minus what the old meter recorded, counted from
    the new meter's start. The next real reading is taken on the new meter, so a
    value on the old one's scale would never be trued up."""
    on_old_meter = derive_usage(
        previous_value,
        old_final,
        previous_is_estimate=previous_is_estimate,
        last_real_value=last_real_value,
    )
    return new_start + max(usage - on_old_meter, Decimal("0"))


# A household that did not submit is billed on an estimate: its average real
# monthly usage over the last ESTIMATE_WINDOW_MONTHS, marked up 30%. The markup
# is returned as a true-up when the next real reading is measured against the
# estimated (virtual) one, so it is a deferral, not a penalty.
ESTIMATE_WINDOW_MONTHS = 12
ESTIMATE_MARKUP = Decimal("1.30")
# An estimate worth less than this is not worth billing: it becomes zero.
ESTIMATE_MIN_CHARGE_UAH = Decimal("50.00")


def estimate_usage(
    monthly_usage: Sequence[tuple[Decimal, Decimal]],
) -> tuple[Decimal, Decimal]:
    """Day and night kWh to estimate from the real (day, night) usage of the
    eligible months: the average of each, times ESTIMATE_MARKUP, rounded once to
    2 decimals. No eligible month means no basis, so (0, 0)."""
    count = len(monthly_usage)
    if count == 0:
        return Decimal("0.00"), Decimal("0.00")
    day = sum((d for d, _ in monthly_usage), Decimal("0"))
    night = sum((n for _, n in monthly_usage), Decimal("0"))
    return (
        (day * ESTIMATE_MARKUP / count).quantize(CENT, rounding=ROUND_HALF_UP),
        (night * ESTIMATE_MARKUP / count).quantize(CENT, rounding=ROUND_HALF_UP),
    )


def money(amount: Decimal) -> Decimal:
    """Final rounding for a UAH amount. ROUND_HALF_UP so a resident can
    reproduce it with a calculator."""
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class ChargeInput:
    household_id: int
    owner_user_id: int | None
    reading_id: int | None
    day_usage_kwh: Decimal
    night_usage_kwh: Decimal
    is_estimated: bool = False


@dataclass(frozen=True)
class ChargeLine:
    household_id: int
    owner_user_id: int | None
    reading_id: int | None
    day_usage_kwh: Decimal
    night_usage_kwh: Decimal
    is_estimated: bool
    tariff_uah: Decimal
    loss_share_uah: Decimal
    penalty_uah: Decimal
    penalty_credit_uah: Decimal
    total_uah: Decimal


@dataclass(frozen=True)
class Reconciliation:
    lines: list[ChargeLine]
    total_tariff_uah: Decimal
    # bill_total - Σ tariff; negative when the meters read high. None until the
    # bill is known. Information only: it is not billed to anyone.
    loss_uah: Decimal | None


def reconcile_period(
    inputs: Sequence[ChargeInput],
    *,
    day_rate_uah: Decimal,
    night_rate_uah: Decimal,
    bill_total_uah: Decimal | None = None,
) -> Reconciliation:
    """Pure: no database, no clock. Flat tariff: a household's charge is its
    usage × rate, rounded once. An estimated household is priced the same way
    on its synthetic usage (the estimate carries the markup), so there is no
    loss share, penalty or penalty credit: those stay 0.00. The bill only
    feeds `loss_uah` (bill - Σ tariff), shown to the administrator as the
    unbilled difference."""
    ordered = sorted(inputs, key=lambda i: i.household_id)
    zero = Decimal("0.00")
    lines = []
    for item in ordered:
        tariff = money(
            item.day_usage_kwh * day_rate_uah + item.night_usage_kwh * night_rate_uah
        )
        lines.append(
            ChargeLine(
                household_id=item.household_id,
                owner_user_id=item.owner_user_id,
                reading_id=item.reading_id,
                day_usage_kwh=item.day_usage_kwh,
                night_usage_kwh=item.night_usage_kwh,
                is_estimated=item.is_estimated,
                tariff_uah=tariff,
                loss_share_uah=zero,
                penalty_uah=zero,
                penalty_credit_uah=zero,
                total_uah=tariff,
            )
        )
    total_tariff = sum((line.tariff_uah for line in lines), zero)
    loss = money(bill_total_uah) - total_tariff if bill_total_uah is not None else None
    return Reconciliation(lines=lines, total_tariff_uah=total_tariff, loss_uah=loss)


def compute_period_statement(
    inputs: Sequence[ChargeInput],
    *,
    day_rate_uah: Decimal,
    night_rate_uah: Decimal,
    bill_total_uah: Decimal | None = None,
) -> list[ChargeLine]:
    """The charge lines of `reconcile_period`, ordered by household_id."""
    return reconcile_period(
        inputs,
        day_rate_uah=day_rate_uah,
        night_rate_uah=night_rate_uah,
        bill_total_uah=bill_total_uah,
    ).lines


SPIKE_FACTOR = Decimal("3")
SPIKE_FLOOR_KWH = Decimal("50")


def median(values: Sequence[Decimal]) -> Decimal:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def detect_review_reason(
    *,
    previous: tuple[Decimal, Decimal] | None,
    recent_usages_kwh: Sequence[Decimal],
    day_meter_value: Decimal,
    night_meter_value: Decimal,
) -> str | None:
    """Why a freshly submitted reading deserves the administrator's eye, or None.

    `previous` is the household's last real (non-estimate) reading; the recent
    usages are its last up-to-3 real usages. A decrease might be a typo or a
    replaced meter; a spike is usage over 3x the recent median and over 50 kWh
    (the floor keeps tiny baselines from tripping it). The reading is always
    accepted; this only flags it."""
    if previous is None:
        return None
    previous_day, previous_night = previous
    if day_meter_value < previous_day or night_meter_value < previous_night:
        return "decrease"
    usage = (day_meter_value - previous_day) + (night_meter_value - previous_night)
    if (
        recent_usages_kwh
        and usage > SPIKE_FLOOR_KWH
        and usage > SPIKE_FACTOR * median(recent_usages_kwh)
    ):
        return "spike"
    return None
