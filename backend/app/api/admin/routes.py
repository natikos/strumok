import logging
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from sqlmodel import Session, col, select

from app.api.admin.export import CsvFormat, audit_rows, payment_rows, render_csv
from app.api.admin.schemas import (
    AdminDashboardOut,
    AdminHouseholdCreateIn,
    AdminHouseholdOut,
    AdminHouseholdUpdateIn,
    AdminInviteIn,
    AdminInviteOut,
    AdminUserOut,
    AdminUserSummaryOut,
    AdminUserUpdateIn,
    AuditLogEntryOut,
    AuditLogPageOut,
    BillIn,
    HouseholdOwnerAssignIn,
    ReconciliationOut,
    BalancesOut,
    HouseholdBalanceOut,
    OpeningBalanceCorrectionIn,
    OpeningBalanceCorrectionOut,
    OpeningBalanceIn,
    OpeningBalanceOut,
    PaymentIn,
    PaymentOut,
    PaymentVoidIn,
    PeriodCloseIn,
    PeriodCloseOut,
    UnownedEstimatedHouseholdOut,
    ReadingReviewIn,
    AdminReadingCreateIn,
    MeterChangeIn,
    MeterChangeOut,
    AdminReadingResultOut,
    AdminReadingUpdateIn,
    AdminReadingVoidIn,
    RestateIn,
    RestatementOut,
    PeriodOverviewOut,
)
from app.api.admin.service import (
    PeriodClosedForEditError,
    PeriodInFutureError,
    ReadingAlreadyExistsError,
    BaselineNotFirstError,
    MeterChangeAlreadyRecordedError,
    record_meter_change,
    admin_correct_reading,
    admin_submit_reading,
    admin_void_reading,
    ReadingNotFoundError,
    review_reading,
    EmailTakenError,
    InviteAlreadyAcceptedError,
    invite_user,
    resend_invite,
    CannotModifySelfError,
    LastAdminRequiredError,
    UserOwnsActiveHouseholdsError,
    update_household,
    update_user,
    HandoverReadingRequiredError,
    HouseholdAlreadyAssignedError,
    HouseholdHasOutstandingBalanceError,
    HouseholdNotFoundError,
    UserInactiveError,
    UserNotFoundError,
    assign_household_owner,
    create_household,
    get_admin_dashboard,
    list_audit_log,
    list_households_with_owners,
    list_users,
)
from app.api.auth.schemas import ErrorOut
from app.api.billing.payment_details import (
    InvalidEdrpouError,
    InvalidIbanError,
    get_payment_details,
    set_payment_details,
)
from app.api.billing.schemas import PaymentDetailsIn, PaymentDetailsOut
from app.api.billing.payments import (
    HouseholdMissingError,
    OpeningBalanceAlreadySetError,
    OpeningBalanceMissingError,
    PaymentAlreadyVoidedError,
    PaymentNotFoundError,
    list_balances,
    get_opening_balance,
    list_payments,
    set_opening_balance,
    correct_opening_balance,
    list_opening_balance_corrections,
    record_payment,
    void_payment,
)
from app.api.billing.restatement import (
    Corrections,
    NothingToCorrectError,
    PeriodNotClosedError,
    restate_period,
)
from app.api.billing.service import (
    derive_reading_usage,
    BillNotEnteredError,
    EarlierPeriodOpenError,
    PeriodHasUnreviewedReadingsError,
    PeriodHasNoReadingsError,
    enter_bill,
    get_reconciliation,
    PeriodAlreadyClosedError,
    PeriodNotEndedError,
    close_period,
    list_period_overviews,
)
from app.api.electricity_rates.service import NoRateConfiguredError
from app.api.auth.throttle import TooManyAttemptsError
from app.api.deps import require_admin
from app.api.push.billing_notifications import (
    notify_bill_ready,
    notify_corrections,
    notify_shortfall,
)
from app.db import get_session
from app.db.models import Household, OpeningBalance, User


def _owner_deltas(session: Session, result) -> dict[int, Decimal]:
    owners = {
        h.id: h.user_id
        for h in session.exec(
            select(Household).where(
                col(Household.id).in_({line.household_id for line in result.lines})
            )
        )
    }
    deltas: dict[int, Decimal] = {}
    for line in result.lines:
        owner = owners.get(line.household_id)
        if owner is not None:
            deltas[owner] = deltas.get(owner, Decimal("0.00")) + line.delta_uah
    return deltas


def _notify_safely(notify, **kwargs) -> None:
    """The ledger change has already committed; a notification failure must
    not turn that success into a 500."""
    try:
        notify(**kwargs)
    except Exception:
        logger.exception("Billing notification failed")


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)

# FastAPI caches dependencies per request, so this reuses the router-level
# check and just hands the admin to the handler (needed as the audit actor).
CurrentAdmin = Depends(require_admin)

USER_LOOKUP_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "User does not exist",
        "model": ErrorOut,
        "content": {"application/json": {"example": {"detail": "userNotFound"}}},
    },
    status.HTTP_409_CONFLICT: {
        "description": "User is not active",
        "model": ErrorOut,
        "content": {"application/json": {"example": {"detail": "userInactive"}}},
    },
}

ASSIGN_OWNER_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "Household or user does not exist",
        "model": ErrorOut,
        "content": {
            "application/json": {
                "examples": {
                    "householdNotFound": {"value": {"detail": "householdNotFound"}},
                    "userNotFound": {"value": {"detail": "userNotFound"}},
                }
            }
        },
    },
    status.HTTP_409_CONFLICT: {
        "description": "Household already has a different owner, or user is not active",
        "model": ErrorOut,
        "content": {
            "application/json": {
                "examples": {
                    "householdAlreadyAssigned": {
                        "value": {"detail": "householdAlreadyAssigned"}
                    },
                    "userInactive": {"value": {"detail": "userInactive"}},
                    "handoverReadingRequired": {
                        "value": {"detail": "handoverReadingRequired"}
                    },
                    "householdHasOutstandingBalance": {
                        "summary": "The outgoing owner owes money; resend with acknowledge_balance",
                        "value": {"detail": "householdHasOutstandingBalance"},
                    },
                }
            }
        },
    },
}


UPDATE_USER_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: USER_LOOKUP_RESPONSES[status.HTTP_404_NOT_FOUND],
    status.HTTP_409_CONFLICT: {
        "description": "The change would lock out the co-op or orphan households",
        "model": ErrorOut,
        "content": {
            "application/json": {
                "examples": {
                    "cannotModifySelf": {"value": {"detail": "cannotModifySelf"}},
                    "lastAdminRequired": {"value": {"detail": "lastAdminRequired"}},
                    "userOwnsActiveHouseholds": {
                        "value": {"detail": "userOwnsActiveHouseholds"}
                    },
                }
            }
        },
    },
}


@router.get("/users", response_model=list[AdminUserOut])
def list_admin_users(session: Session = Depends(get_session)) -> list[AdminUserOut]:
    return list_users(session=session)


@router.patch(
    "/users/{user_id}",
    response_model=AdminUserOut,
    responses=UPDATE_USER_RESPONSES,
)
def update_admin_user(
    user_id: int,
    payload: AdminUserUpdateIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> AdminUserOut:
    try:
        return update_user(
            session=session,
            user_id=user_id,
            actor_id=admin.id,
            is_active=payload.is_active,
            is_admin=payload.is_admin,
            unassign_households=payload.unassign_households,
        )
    except UserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="userNotFound"
        ) from exc
    except CannotModifySelfError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="cannotModifySelf"
        ) from exc
    except LastAdminRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="lastAdminRequired"
        ) from exc
    except UserOwnsActiveHouseholdsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="userOwnsActiveHouseholds"
        ) from exc


@router.get("/dashboard", response_model=AdminDashboardOut)
def get_admin_dashboard_summary(
    session: Session = Depends(get_session),
) -> AdminDashboardOut:
    return get_admin_dashboard(session=session)


@router.get("/households", response_model=list[AdminHouseholdOut])
def list_admin_households(
    session: Session = Depends(get_session),
) -> list[AdminHouseholdOut]:
    return [
        AdminHouseholdOut.from_household(household, owner=owner)
        for household, owner in list_households_with_owners(session=session)
    ]


@router.post(
    "/households",
    response_model=AdminHouseholdOut,
    responses=USER_LOOKUP_RESPONSES,
    status_code=status.HTTP_201_CREATED,
)
def create_admin_household(
    payload: AdminHouseholdCreateIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> AdminHouseholdOut:
    try:
        household, owner = create_household(
            session=session,
            name=payload.name,
            user_id=payload.user_id,
            actor_id=admin.id,
            starting_day=payload.starting_day_meter_value,
            starting_night=payload.starting_night_meter_value,
        )
    except UserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="userNotFound"
        ) from exc
    except UserInactiveError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="userInactive"
        ) from exc

    return AdminHouseholdOut.from_household(household, owner=owner)


@router.patch(
    "/households/{household_id}/owner",
    response_model=AdminHouseholdOut,
    responses=ASSIGN_OWNER_RESPONSES,
)
def assign_admin_household_owner(
    household_id: int,
    payload: HouseholdOwnerAssignIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> AdminHouseholdOut:
    try:
        household, owner = assign_household_owner(
            session=session,
            household_id=household_id,
            user_id=payload.user_id,
            confirm_reassignment=payload.confirm_reassignment,
            actor_id=admin.id,
            handover_day=payload.handover_day_meter_value,
            handover_night=payload.handover_night_meter_value,
            acknowledge_balance=payload.acknowledge_balance,
        )
    except HouseholdNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="householdNotFound"
        ) from exc
    except UserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="userNotFound"
        ) from exc
    except UserInactiveError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="userInactive"
        ) from exc
    except HouseholdAlreadyAssignedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="householdAlreadyAssigned"
        ) from exc
    except HandoverReadingRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="handoverReadingRequired"
        ) from exc
    except HouseholdHasOutstandingBalanceError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="householdHasOutstandingBalance",
        ) from exc

    return AdminHouseholdOut.from_household(household, owner=owner)


@router.get("/payment-details", response_model=PaymentDetailsOut | None)
def get_admin_payment_details(
    session: Session = Depends(get_session),
) -> PaymentDetailsOut | None:
    row = get_payment_details(session)
    return PaymentDetailsOut.model_validate(row) if row else None


@router.put(
    "/payment-details",
    response_model=PaymentDetailsOut,
    responses={
        422: {
            "description": "IBAN is malformed or fails its checksum, or EDRPOU/ІПН is not 8 or 10 digits",
            "model": ErrorOut,
            "content": {"application/json": {"example": {"detail": "invalidIban"}}},
        }
    },
)
def put_admin_payment_details(
    payload: PaymentDetailsIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> PaymentDetailsOut:
    try:
        row = set_payment_details(
            session,
            actor_id=admin.id,
            iban=payload.iban,
            recipient_name=payload.recipient_name,
            edrpou=payload.edrpou,
        )
    except InvalidIbanError as exc:
        raise HTTPException(status_code=422, detail="invalidIban") from exc
    except InvalidEdrpouError as exc:
        raise HTTPException(status_code=422, detail="invalidEdrpou") from exc
    return PaymentDetailsOut.model_validate(row)


@router.get("/audit-log", response_model=AuditLogPageOut)
def get_audit_log(
    household_id: int | None = None,
    period: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    action: str | None = None,
    cursor: int | None = None,
    session: Session = Depends(get_session),
) -> AuditLogPageOut:
    rows, next_cursor = list_audit_log(
        session=session,
        household_id=household_id,
        period=period,
        action=action,
        cursor=cursor,
    )
    return AuditLogPageOut(
        items=[
            AuditLogEntryOut.model_validate(
                {
                    **entry.model_dump(),
                    "actor": AdminUserSummaryOut.model_validate(actor)
                    if actor
                    else None,
                }
            )
            for entry, actor in rows
        ],
        next_cursor=next_cursor,
    )


@router.patch(
    "/households/{household_id}",
    response_model=AdminHouseholdOut,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "Household does not exist",
            "model": ErrorOut,
            "content": {
                "application/json": {"example": {"detail": "householdNotFound"}}
            },
        }
    },
)
def update_admin_household(
    household_id: int,
    payload: AdminHouseholdUpdateIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> AdminHouseholdOut:
    try:
        household, owner = update_household(
            session=session,
            household_id=household_id,
            actor_id=admin.id,
            name=payload.name,
            is_active=payload.is_active,
        )
    except HouseholdNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="householdNotFound"
        ) from exc

    return AdminHouseholdOut.from_household(household, owner=owner)


INVITE_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: ASSIGN_OWNER_RESPONSES[status.HTTP_404_NOT_FOUND],
    status.HTTP_409_CONFLICT: {
        "description": "Email taken, household owned, or invite already accepted",
        "model": ErrorOut,
        "content": {
            "application/json": {
                "examples": {
                    "emailAlreadyRegistered": {
                        "value": {"detail": "emailAlreadyRegistered"}
                    },
                    "householdAlreadyAssigned": {
                        "value": {"detail": "householdAlreadyAssigned"}
                    },
                    "inviteAlreadyAccepted": {
                        "value": {"detail": "inviteAlreadyAccepted"}
                    },
                }
            }
        },
    },
    status.HTTP_429_TOO_MANY_REQUESTS: {
        "description": "Invite resent too often; see Retry-After",
        "model": ErrorOut,
        "content": {"application/json": {"example": {"detail": "tooManyAttempts"}}},
    },
}


@router.post(
    "/users",
    response_model=AdminInviteOut,
    responses=INVITE_RESPONSES,
    status_code=status.HTTP_201_CREATED,
)
def invite_admin_user(
    payload: AdminInviteIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> AdminInviteOut:
    try:
        user, link, sent = invite_user(
            session=session,
            actor_id=admin.id,
            email=payload.email,
            first_name=payload.first_name,
            last_name=payload.last_name,
            household_id=payload.household_id,
        )
    except EmailTakenError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="emailAlreadyRegistered"
        ) from exc
    except HouseholdNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="householdNotFound"
        ) from exc
    except HouseholdAlreadyAssignedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="householdAlreadyAssigned"
        ) from exc
    return AdminInviteOut(user=user, invite_link=link, email_sent=sent)


@router.post(
    "/users/{user_id}/invite",
    response_model=AdminInviteOut,
    responses=INVITE_RESPONSES,
)
def resend_admin_invite(
    user_id: int,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> AdminInviteOut:
    try:
        user, link, sent = resend_invite(
            session=session, actor_id=admin.id, user_id=user_id
        )
    except UserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="userNotFound"
        ) from exc
    except InviteAlreadyAcceptedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="inviteAlreadyAccepted"
        ) from exc
    except TooManyAttemptsError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="tooManyAttempts",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    return AdminInviteOut(user=user, invite_link=link, email_sent=sent)


CLOSE_PERIOD_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_409_CONFLICT: {
        "description": "The period can't be closed",
        "model": ErrorOut,
        "content": {
            "application/json": {
                "examples": {
                    "periodAlreadyClosed": {"value": {"detail": "periodAlreadyClosed"}},
                    "periodNotEnded": {"value": {"detail": "periodNotEnded"}},
                    "earlierPeriodOpen": {"value": {"detail": "earlierPeriodOpen"}},
                    "noRateConfigured": {"value": {"detail": "noRateConfigured"}},
                    "billNotEntered": {"value": {"detail": "billNotEntered"}},
                    "periodHasNoReadings": {"value": {"detail": "periodHasNoReadings"}},
                    "periodHasUnreviewedReadings": {
                        "value": {"detail": "periodHasUnreviewedReadings"}
                    },
                }
            }
        },
    }
}


@router.get("/periods", response_model=list[PeriodOverviewOut])
def get_admin_periods(
    session: Session = Depends(get_session),
) -> list[PeriodOverviewOut]:
    return [
        PeriodOverviewOut.model_validate(overview, from_attributes=True)
        for overview in list_period_overviews(session=session)
    ]


@router.post(
    "/periods/{period}/close",
    response_model=PeriodCloseOut,
    responses=CLOSE_PERIOD_RESPONSES,
)
def close_admin_period(
    payload: PeriodCloseIn,
    period: str = Path(pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> PeriodCloseOut:
    try:
        charges = close_period(
            session=session,
            period=period,
            actor_id=admin.id,
            acknowledge_flags=payload.acknowledge_flags,
        )
    except PeriodAlreadyClosedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodAlreadyClosed"
        ) from exc
    except PeriodNotEndedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodNotEnded"
        ) from exc
    except EarlierPeriodOpenError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="earlierPeriodOpen"
        ) from exc
    except NoRateConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="noRateConfigured"
        ) from exc
    except BillNotEnteredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="billNotEntered"
        ) from exc
    except PeriodHasUnreviewedReadingsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="periodHasUnreviewedReadings",
        ) from exc
    except PeriodHasNoReadingsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodHasNoReadings"
        ) from exc

    _notify_safely(notify_bill_ready, session=session, period=period)
    _notify_safely(notify_shortfall, session=session)

    unowned_ids = [
        c.household_id for c in charges if c.is_estimated and c.owner_user_id is None
    ]
    unowned = (
        session.exec(
            select(Household)
            .where(col(Household.id).in_(unowned_ids))
            .order_by(col(Household.name))
        ).all()
        if unowned_ids
        else []
    )
    overview = next(
        overview
        for overview in list_period_overviews(session=session)
        if overview.period == period
    )
    return PeriodCloseOut(
        **PeriodOverviewOut.model_validate(overview, from_attributes=True).model_dump(),
        unowned_estimated=[
            UnownedEstimatedHouseholdOut(household_id=h.id, name=h.name)
            for h in unowned
        ],
    )


PERIOD_PATH = Path(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


@router.put(
    "/periods/{period}/bill",
    response_model=PeriodOverviewOut,
    responses=CLOSE_PERIOD_RESPONSES,
)
def put_admin_period_bill(
    payload: BillIn,
    period: str = PERIOD_PATH,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> PeriodOverviewOut:
    try:
        enter_bill(
            session=session,
            period=period,
            actor_id=admin.id,
            day_kwh=payload.day_kwh,
            night_kwh=payload.night_kwh,
            total_uah=payload.total_uah,
        )
    except PeriodAlreadyClosedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodAlreadyClosed"
        ) from exc
    return next(
        PeriodOverviewOut.model_validate(overview, from_attributes=True)
        for overview in list_period_overviews(session=session)
        if overview.period == period
    )


@router.get(
    "/periods/{period}/reconciliation",
    response_model=ReconciliationOut,
    responses=CLOSE_PERIOD_RESPONSES,
)
def get_admin_period_reconciliation(
    period: str = PERIOD_PATH,
    session: Session = Depends(get_session),
) -> ReconciliationOut:
    return _reconciliation(session=session, period=period)


def _reconciliation(*, session: Session, period: str) -> ReconciliationOut:
    try:
        result = get_reconciliation(session=session, period=period)
    except NoRateConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="noRateConfigured"
        ) from exc
    return ReconciliationOut.model_validate(result, from_attributes=True)


@router.post(
    "/readings/{reading_id}/review",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "Reading does not exist",
            "model": ErrorOut,
            "content": {"application/json": {"example": {"detail": "readingNotFound"}}},
        }
    },
)
def review_admin_reading(
    reading_id: int,
    payload: ReadingReviewIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> Response:
    try:
        review_reading(session=session, reading_id=reading_id, actor_id=admin.id)
    except ReadingNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="readingNotFound"
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/periods/{period}/restate",
    response_model=RestatementOut,
    responses={
        status.HTTP_409_CONFLICT: {
            "description": "The period isn't closed, or nothing was corrected",
            "model": ErrorOut,
            "content": {
                "application/json": {
                    "examples": {
                        "periodNotClosed": {"value": {"detail": "periodNotClosed"}},
                        "nothingToCorrect": {"value": {"detail": "nothingToCorrect"}},
                    }
                }
            },
        }
    },
)
def restate_admin_period(
    payload: RestateIn,
    period: str = PERIOD_PATH,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> RestatementOut:
    corrections = Corrections(
        rate=(
            (
                payload.corrections.rate.day_rate_uah,
                payload.corrections.rate.night_rate_uah,
            )
            if payload.corrections.rate
            else None
        ),
        bill_total_uah=payload.corrections.bill_total_uah,
        readings={
            (r.household_id, r.period or period): (
                r.day_meter_value,
                r.night_meter_value,
            )
            for r in payload.corrections.readings
        },
    )
    try:
        result = restate_period(
            session=session,
            period=period,
            corrections=corrections,
            reason=(payload.reason or "").strip(),
            actor_id=admin.id,
            dry_run=payload.dry_run,
        )
    except PeriodNotClosedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodNotClosed"
        ) from exc
    except NothingToCorrectError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="nothingToCorrect"
        ) from exc
    if result.restatement_id is not None:
        _notify_safely(
            notify_corrections,
            session=session,
            restatement_id=result.restatement_id,
            period=period,
            deltas=_owner_deltas(session, result),
        )
    return RestatementOut.from_result(result)


READING_EDIT_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "Household or reading does not exist",
        "model": ErrorOut,
        "content": {
            "application/json": {
                "examples": {
                    "householdNotFound": {"value": {"detail": "householdNotFound"}},
                    "readingNotFound": {"value": {"detail": "readingNotFound"}},
                }
            }
        },
    },
    status.HTTP_409_CONFLICT: {
        "description": "The change can't be made directly",
        "model": ErrorOut,
        "content": {
            "application/json": {
                "examples": {
                    "periodClosed": {
                        "summary": "Closed periods go through POST /admin/periods/{period}/restate",
                        "value": {"detail": "periodClosed"},
                    },
                    "periodInFuture": {"value": {"detail": "periodInFuture"}},
                    "periodAlreadySubmitted": {
                        "value": {"detail": "periodAlreadySubmitted"}
                    },
                    "baselineNotFirst": {"value": {"detail": "baselineNotFirst"}},
                }
            }
        },
    },
}


def _reading_out(reading) -> AdminReadingResultOut:  # noqa: ANN001
    return AdminReadingResultOut.model_validate(reading, from_attributes=True)


@router.post(
    "/households/{household_id}/readings",
    response_model=AdminReadingResultOut,
    responses=READING_EDIT_RESPONSES,
    status_code=status.HTTP_201_CREATED,
)
def submit_reading_on_behalf(
    household_id: int,
    payload: AdminReadingCreateIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> AdminReadingResultOut:
    try:
        reading = admin_submit_reading(
            session=session,
            household_id=household_id,
            period=payload.period,
            day=payload.day_meter_value,
            night=payload.night_meter_value,
            reason=payload.reason.strip(),
            actor_id=admin.id,
            kind=payload.kind,
        )
    except HouseholdNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="householdNotFound"
        ) from exc
    except BaselineNotFirstError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="baselineNotFirst"
        ) from exc
    except PeriodInFutureError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodInFuture"
        ) from exc
    except PeriodClosedForEditError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodClosed"
        ) from exc
    except ReadingAlreadyExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodAlreadySubmitted"
        ) from exc
    return _reading_out(reading)


METER_CHANGE_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "Household does not exist",
        "model": ErrorOut,
        "content": {"application/json": {"example": {"detail": "householdNotFound"}}},
    },
    status.HTTP_409_CONFLICT: {
        "description": "The period is in the future or closed, or a replacement is already recorded for it",
        "model": ErrorOut,
        "content": {
            "application/json": {
                "examples": {
                    "periodInFuture": {"value": {"detail": "periodInFuture"}},
                    "periodClosed": {"value": {"detail": "periodClosed"}},
                    "meterChangeAlreadyRecorded": {
                        "value": {"detail": "meterChangeAlreadyRecorded"}
                    },
                }
            }
        },
    },
}


@router.post(
    "/households/{household_id}/meter-change",
    response_model=MeterChangeOut,
    responses=METER_CHANGE_RESPONSES,
    status_code=status.HTTP_201_CREATED,
)
def change_household_meter(
    household_id: int,
    payload: MeterChangeIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> MeterChangeOut:
    try:
        segment, reading = record_meter_change(
            session=session,
            household_id=household_id,
            period=payload.period,
            old_final_day=payload.old_final_day,
            old_final_night=payload.old_final_night,
            new_start_day=payload.new_start_day,
            new_start_night=payload.new_start_night,
            reason=payload.reason.strip(),
            actor_id=admin.id,
        )
    except HouseholdNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="householdNotFound"
        ) from exc
    except PeriodInFutureError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodInFuture"
        ) from exc
    except PeriodClosedForEditError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodClosed"
        ) from exc
    except MeterChangeAlreadyRecordedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="meterChangeAlreadyRecorded"
        ) from exc

    day_usage = night_usage = None
    if reading is not None:
        day_usage, night_usage = derive_reading_usage(session=session, reading=reading)
    return MeterChangeOut(
        id=segment.id,
        household_id=segment.household_id,
        period=segment.period,
        day_usage_kwh=day_usage,
        night_usage_kwh=night_usage,
    )


@router.patch(
    "/readings/{reading_id}",
    response_model=AdminReadingResultOut,
    responses=READING_EDIT_RESPONSES,
)
def correct_reading(
    reading_id: int,
    payload: AdminReadingUpdateIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> AdminReadingResultOut:
    try:
        reading = admin_correct_reading(
            session=session,
            reading_id=reading_id,
            day=payload.day_meter_value,
            night=payload.night_meter_value,
            reason=payload.reason.strip(),
            actor_id=admin.id,
        )
    except ReadingNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="readingNotFound"
        ) from exc
    except PeriodClosedForEditError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodClosed"
        ) from exc
    return _reading_out(reading)


@router.post(
    "/readings/{reading_id}/void",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=READING_EDIT_RESPONSES,
)
def void_reading(
    reading_id: int,
    payload: AdminReadingVoidIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> Response:
    try:
        admin_void_reading(
            session=session,
            reading_id=reading_id,
            reason=payload.reason.strip(),
            actor_id=admin.id,
        )
    except ReadingNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="readingNotFound"
        ) from exc
    except PeriodClosedForEditError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodClosed"
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


PAYMENT_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "Household or payment does not exist",
        "model": ErrorOut,
        "content": {
            "application/json": {
                "examples": {
                    "householdNotFound": {"value": {"detail": "householdNotFound"}},
                    "paymentNotFound": {"value": {"detail": "paymentNotFound"}},
                }
            }
        },
    },
    status.HTTP_409_CONFLICT: {
        "description": "The payment was already voided",
        "model": ErrorOut,
        "content": {
            "application/json": {"example": {"detail": "paymentAlreadyVoided"}}
        },
    },
}


@router.post(
    "/households/{household_id}/payments",
    response_model=PaymentOut,
    responses=PAYMENT_RESPONSES,
    status_code=status.HTTP_201_CREATED,
)
def record_household_payment(
    household_id: int,
    payload: PaymentIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> PaymentOut:
    try:
        payment = record_payment(
            session=session,
            household_id=household_id,
            amount_uah=payload.amount_uah,
            paid_on=payload.paid_on,
            method=payload.method,
            note=payload.note,
            actor_id=admin.id,
        )
    except HouseholdMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="householdNotFound"
        ) from exc
    return PaymentOut.model_validate(payment)


@router.get(
    "/households/{household_id}/payments",
    response_model=list[PaymentOut],
)
def get_household_payments(
    household_id: int, session: Session = Depends(get_session)
) -> list[PaymentOut]:
    return [
        PaymentOut.model_validate(p)
        for p in list_payments(session=session, household_id=household_id)
    ]


@router.post(
    "/payments/{payment_id}/void",
    response_model=PaymentOut,
    responses=PAYMENT_RESPONSES,
)
def void_household_payment(
    payment_id: int,
    payload: PaymentVoidIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> PaymentOut:
    try:
        payment = void_payment(
            session=session,
            payment_id=payment_id,
            reason=payload.reason.strip(),
            actor_id=admin.id,
        )
    except PaymentNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="paymentNotFound"
        ) from exc
    except PaymentAlreadyVoidedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="paymentAlreadyVoided"
        ) from exc
    return PaymentOut.model_validate(payment)


OPENING_BALANCE_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": "Household does not exist",
        "model": ErrorOut,
        "content": {"application/json": {"example": {"detail": "householdNotFound"}}},
    },
    status.HTTP_409_CONFLICT: {
        "description": "The household already has an opening balance",
        "model": ErrorOut,
        "content": {
            "application/json": {"example": {"detail": "openingBalanceAlreadySet"}}
        },
    },
}


@router.post(
    "/households/{household_id}/opening-balance",
    response_model=OpeningBalanceOut,
    responses=OPENING_BALANCE_RESPONSES,
    status_code=status.HTTP_201_CREATED,
)
def create_household_opening_balance(
    household_id: int,
    payload: OpeningBalanceIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> OpeningBalanceOut:
    try:
        opening = set_opening_balance(
            session=session,
            household_id=household_id,
            amount_uah=payload.amount_uah,
            as_of=payload.as_of,
            note=payload.note,
            actor_id=admin.id,
        )
    except HouseholdMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="householdNotFound"
        ) from exc
    except OpeningBalanceAlreadySetError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="openingBalanceAlreadySet"
        ) from exc
    return OpeningBalanceOut.model_validate(opening)


@router.get(
    "/households/{household_id}/opening-balance",
    response_model=OpeningBalanceOut | None,
)
def read_household_opening_balance(
    household_id: int, session: Session = Depends(get_session)
) -> OpeningBalanceOut | None:
    opening = get_opening_balance(session=session, household_id=household_id)
    if opening is None:
        return None
    return _opening_balance_out(session=session, opening=opening)


def _opening_balance_out(
    *, session: Session, opening: OpeningBalance
) -> OpeningBalanceOut:
    corrections = list_opening_balance_corrections(
        session=session, household_id=opening.household_id
    )
    out = OpeningBalanceOut.model_validate(opening)
    out.corrections = [
        OpeningBalanceCorrectionOut.model_validate(c) for c in corrections
    ]
    out.effective_amount_uah = opening.amount_uah + sum(
        (c.amount_uah for c in corrections), Decimal("0.00")
    )
    return out


@router.post(
    "/households/{household_id}/opening-balance/corrections",
    response_model=OpeningBalanceOut,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "The household has no opening balance to correct",
            "model": ErrorOut,
            "content": {
                "application/json": {"example": {"detail": "openingBalanceNotFound"}}
            },
        },
    },
    status_code=status.HTTP_201_CREATED,
)
def create_opening_balance_correction(
    household_id: int,
    payload: OpeningBalanceCorrectionIn,
    session: Session = Depends(get_session),
    admin: User = CurrentAdmin,
) -> OpeningBalanceOut:
    try:
        correct_opening_balance(
            session=session,
            household_id=household_id,
            amount_uah=payload.amount_uah,
            reason=payload.reason.strip(),
            actor_id=admin.id,
        )
    except OpeningBalanceMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="openingBalanceNotFound"
        ) from exc
    # A correction can push an owner's carried-over debt past due.
    _notify_safely(notify_shortfall, session=session)
    opening = get_opening_balance(session=session, household_id=household_id)
    assert opening is not None
    return _opening_balance_out(session=session, opening=opening)


@router.get("/balances", response_model=BalancesOut)
def get_admin_balances(session: Session = Depends(get_session)) -> BalancesOut:
    rows = list_balances(session=session)
    return BalancesOut(
        households=[
            HouseholdBalanceOut.model_validate(row, from_attributes=True)
            for row in rows
        ],
        total_outstanding_uah=sum(
            (row.balance_uah for row in rows if row.balance_uah > 0), Decimal("0.00")
        ),
    )


def _csv_response(content: str, filename: str) -> Response:
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/export/period/{period}",
    responses={
        status.HTTP_409_CONFLICT: {
            "description": "Period is still open, or no rate is configured",
            "model": ErrorOut,
            "content": {"application/json": {"example": {"detail": "periodNotClosed"}}},
        }
    },
)
def export_period_reconciliation(
    period: str = PERIOD_PATH,
    format: CsvFormat = "standard",
    session: Session = Depends(get_session),
) -> Response:
    result = _reconciliation(session=session, period=period)
    if result.status != "closed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="periodNotClosed"
        )
    rows = [
        (
            line.household_id,
            line.household_name,
            line.usage_kwh,
            line.usage_share_percent,
            line.tariff_uah,
            line.loss_share_uah,
            line.penalty_uah,
            line.total_uah,
            line.is_estimated,
        )
        for line in result.lines
    ]
    content = render_csv(
        [
            "household_id",
            "household",
            "usage_kwh",
            "usage_share_percent",
            "tariff_uah",
            "loss_share_uah",
            "penalty_uah",
            "total_uah",
            "is_estimated",
        ],
        rows,
        format,
    )
    return _csv_response(content, f"reconciliation-{period}.csv")


@router.get("/export/balances")
def export_balances(
    format: CsvFormat = "standard", session: Session = Depends(get_session)
) -> Response:
    rows = [
        (
            r.household_id,
            r.household_name,
            r.owner_name,
            r.balance_uah,
            r.unpaid_months,
        )
        for r in list_balances(session=session)
    ]
    content = render_csv(
        ["household_id", "household", "owner", "balance_uah", "unpaid_months"],
        rows,
        format,
    )
    return _csv_response(content, "balances.csv")


@router.get("/export/payments")
def export_payments(
    date_from: date | None = Query(default=None, alias="from"),
    date_to: date | None = Query(default=None, alias="to"),
    format: CsvFormat = "standard",
    session: Session = Depends(get_session),
) -> Response:
    rows = [
        (
            p.id,
            p.household_id,
            name,
            p.amount_uah,
            p.voided_at is not None,
            p.paid_on,
            p.method,
            p.note,
            p.voided_at,
            p.void_reason,
        )
        for p, name in payment_rows(
            session=session, date_from=date_from, date_to=date_to
        )
    ]
    content = render_csv(
        [
            "id",
            "household_id",
            "household",
            "amount_uah",
            "voided",
            "paid_on",
            "method",
            "note",
            "voided_at_utc",
            "void_reason",
        ],
        rows,
        format,
    )
    return _csv_response(content, "payments.csv")


@router.get("/export/audit-log")
def export_audit_log(
    date_from: date | None = Query(default=None, alias="from"),
    date_to: date | None = Query(default=None, alias="to"),
    format: CsvFormat = "standard",
    session: Session = Depends(get_session),
) -> Response:
    rows = [
        (
            e.id,
            e.created_at,
            f"{actor.first_name} {actor.last_name}" if actor else None,
            e.action,
            e.entity_type,
            e.entity_id,
            e.household_id,
            e.period,
            e.before,
            e.after,
            e.reason,
        )
        for e, actor in audit_rows(
            session=session, date_from=date_from, date_to=date_to
        )
    ]
    content = render_csv(
        [
            "id",
            "created_at_utc",
            "actor",
            "action",
            "entity_type",
            "entity_id",
            "household_id",
            "period",
            "before",
            "after",
            "reason",
        ],
        rows,
        format,
    )
    return _csv_response(content, "audit-log.csv")
