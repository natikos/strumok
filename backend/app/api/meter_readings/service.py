from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, asc, desc, select

from app.api.billing.service import lock_period_for_submission
from app.api.electricity_rates.service import get_effective_rate
from app.api.meter_readings.schemas import MeterReadingOut
from app.core.domain import current_billing_period
from app.core.domain.billing import derive_usage, detect_review_reason, previous_period
from app.db.models import Household, MeterReading, MeterSegment, User


class NoHouseholdMembershipError(Exception):
    pass


class HouseholdNotAccessibleError(Exception):
    pass


class HouseholdInactiveError(Exception):
    pass


class PeriodAlreadySubmittedError(Exception):
    pass


class PeriodNotOpenError(Exception):
    pass


def get_owned_household_id(*, session: Session, user: User, household_id: int) -> int:
    household = session.exec(
        select(Household)
        .where(Household.user_id == user.id)
        .where(Household.id == household_id)
    ).first()

    if household is None:
        raise HouseholdNotAccessibleError

    if not household.is_active:
        raise HouseholdInactiveError

    return household.id


def get_user_household_id(*, session: Session, user: User) -> int:
    household_id = session.exec(
        select(Household.id)
        .where(Household.user_id == user.id)
        .where(Household.is_active)
        .order_by(asc(Household.created_at))
    ).first()

    if household_id is None:
        raise NoHouseholdMembershipError

    return household_id


def list_meter_readings(
    *, session: Session, household_id: int, since_period: str | None = None
) -> list[MeterReadingOut]:
    """`since_period` hides everything before it: an owner who took a plot over
    doesn't see the previous owner's readings."""
    household_created_at = session.exec(
        select(Household.created_at).where(Household.id == household_id)
    ).one()

    query = select(MeterReading).where(MeterReading.household_id == household_id)
    if since_period is not None:
        query = query.where(MeterReading.period >= since_period)
    readings = list(session.exec(query.order_by(desc(MeterReading.period))).all())

    start_period = (
        readings[-1].period if readings else household_created_at.strftime("%Y-%m")
    )
    if since_period is not None:
        start_period = max(start_period, since_period)
    readings_by_period = {reading.period: reading for reading in readings}

    result: list[MeterReadingOut] = []
    period = current_billing_period()
    while period >= start_period:
        reading = readings_by_period.get(period)
        if reading is not None:
            result.append(MeterReadingOut.model_validate(reading))
        else:
            result.append(
                MeterReadingOut(
                    id=None,
                    household_id=household_id,
                    submitted_by_user_id=None,
                    period=period,
                    day_meter_value=None,
                    night_meter_value=None,
                    submitted_at=None,
                    source="resident",
                    corrected_at=None,
                    correction_reason=None,
                )
            )
        period = previous_period(period)

    replaced_periods = set(
        session.exec(
            select(MeterSegment.period).where(MeterSegment.household_id == household_id)
        )
    )
    for entry in result:
        entry.meter_replaced = entry.period in replaced_periods

    return result


def _review_reason(
    *,
    session: Session,
    household_id: int,
    period: str,
    day_meter_value: Decimal,
    night_meter_value: Decimal,
) -> str | None:
    """Looks at the last four real readings: the newest is the comparison
    point, the rest give up to three past usages. A first reading against
    a 0/0 baseline is flagged as `zeroBaseline`. After a recorded meter
    replacement the comparison point is the new meter's start, and there are no
    past usages to call a spike against."""
    history = list(
        session.exec(
            select(MeterReading)
            .where(MeterReading.household_id == household_id)
            .where(MeterReading.period < period)
            .where(MeterReading.source != "estimate")
            .order_by(desc(MeterReading.period))
            .limit(4)
        )
    )
    if not history:
        return None
    first = history[0]
    replaced = session.exec(
        select(MeterSegment)
        .where(MeterSegment.household_id == household_id)
        .where(MeterSegment.period > first.period)
        .where(MeterSegment.period <= period)
        .order_by(desc(MeterSegment.period))
    ).first()
    if replaced is not None:
        return detect_review_reason(
            previous=(replaced.new_start_day, replaced.new_start_night),
            recent_usages_kwh=[],
            day_meter_value=day_meter_value,
            night_meter_value=night_meter_value,
        )

    if (
        len(history) == 1
        and first.source == "baseline"
        and first.day_meter_value == 0
        and first.night_meter_value == 0
    ):
        # A 0/0 baseline is what a household gets when created without
        # starting values; on an existing meter the first reading would bill
        # its whole lifetime, so the administrator checks it before close.
        return "zeroBaseline"

    usages = []
    for newer, older in zip(history, history[1:]):
        usages.append(
            max(
                derive_usage(older.day_meter_value, newer.day_meter_value)
                + derive_usage(older.night_meter_value, newer.night_meter_value),
                Decimal("0"),
            )
        )
    return detect_review_reason(
        previous=(history[0].day_meter_value, history[0].night_meter_value),
        recent_usages_kwh=usages,
        day_meter_value=day_meter_value,
        night_meter_value=night_meter_value,
    )


def submit_meter_reading(
    *,
    session: Session,
    user: User,
    household_id: int,
    period: str,
    day_meter_value: Decimal,
    night_meter_value: Decimal,
) -> MeterReading:
    if period != current_billing_period():
        raise PeriodNotOpenError

    lock_period_for_submission(session=session, period=period)

    review_reason = _review_reason(
        session=session,
        household_id=household_id,
        period=period,
        day_meter_value=day_meter_value,
        night_meter_value=night_meter_value,
    )

    # Charges live in the ledger now, but a period with no rate can't be billed,
    # so residents are still told before they submit (noRateConfigured).
    get_effective_rate(session=session, period=period)

    reading = MeterReading(
        household_id=household_id,
        submitted_by_user_id=user.id,
        period=period,
        day_meter_value=day_meter_value,
        night_meter_value=night_meter_value,
        needs_review=review_reason is not None,
        review_reason=review_reason,
    )
    session.add(reading)

    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise PeriodAlreadySubmittedError from exc

    session.refresh(reading)
    return reading
