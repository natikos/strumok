"""Households that miss the window are estimated at close and pay the plain
tariff on the estimate (no penalty, no credit to the others)."""

import random
from decimal import Decimal

from sqlmodel import Session, select

from app.api.billing.restatement import Corrections, _inputs_with_overrides
from app.api.billing.service import charge_inputs_for_period
from app.core.domain import ChargeInput, derive_usage, reconcile_period
from app.db.models import AuditLog, HouseholdCharge, MeterReading
from tests.factories import (
    authenticate,
    make_electricity_rate,
    make_household,
    make_meter_reading,
    make_user,
)

D = Decimal
BODY = {"confirm": True, "acknowledge_flags": False}


def _bill(client, period: str, total: str) -> None:
    response = client.put(
        f"/admin/periods/{period}/bill",
        json={"day_kwh": "1", "night_kwh": "1", "total_uah": total, "confirm": True},
    )
    assert response.status_code == 200, response.text


def _close(client, period: str):
    return client.post(f"/admin/periods/{period}/close", json=BODY)


class TestDeriveUsageAfterAnEstimate:
    def test_a_lower_real_reading_is_a_negative_true_up_not_zero(self) -> None:
        assert derive_usage(D("200"), D("180"), previous_is_estimate=True) == D("-20")
        assert derive_usage(D("200"), D("180")) == D("0")


class TestPenaltyInTheDomain:
    def _inputs(self, rng: random.Random):
        count = rng.randint(2, 9)
        inputs = []
        for i in range(1, count + 1):
            inputs.append(
                ChargeInput(
                    household_id=i,
                    owner_user_id=None,
                    reading_id=None,
                    day_usage_kwh=D(f"{rng.randint(0, 600)}.{rng.randint(0, 99):02d}"),
                    night_usage_kwh=D(
                        f"{rng.randint(0, 600)}.{rng.randint(0, 99):02d}"
                    ),
                    is_estimated=rng.random() < 0.3 and i != 1,
                )
            )
        return inputs

    def test_an_estimated_household_pays_its_plain_tariff_with_no_penalty_or_credit(
        self,
    ) -> None:
        rng = random.Random(11)
        for _ in range(200):
            inputs = self._inputs(rng)
            bill = D(f"{rng.randint(0, 9000)}.{rng.randint(0, 99):02d}")

            result = reconcile_period(
                inputs,
                day_rate_uah=D("4.32"),
                night_rate_uah=D("2.16"),
                bill_total_uah=bill,
            )

            for line in result.lines:
                assert line.total_uah == line.tariff_uah
                assert line.penalty_uah == D("0.00")
                assert line.penalty_credit_uah == D("0.00")

    def test_a_submitter_gets_no_credit_for_a_neighbours_estimate(self) -> None:
        inputs = [
            ChargeInput(1, None, None, D("100"), D("0")),
            ChargeInput(2, None, None, D("100"), D("0"), is_estimated=True),
        ]

        result = reconcile_period(
            inputs,
            day_rate_uah=D("2"),
            night_rate_uah=D("1"),
            bill_total_uah=D("500.00"),
        )

        on_time, estimated = result.lines
        assert estimated.is_estimated is True
        assert estimated.total_uah == D("200.00")
        assert on_time.total_uah == D("200.00")
        assert on_time.penalty_credit_uah == D("0.00")


def _setup(client, session: Session):
    authenticate(client, make_user(session, is_admin=True))
    make_electricity_rate(session, day_rate_uah="2", night_rate_uah="0")
    regular = make_household(session, name="Regular", user_id=make_user(session).id)
    sleeper = make_household(session, name="Sleeper", user_id=make_user(session).id)
    for household, values in ((regular, ("0", "100")), (sleeper, ("0", "50"))):
        make_meter_reading(
            session,
            household_id=household.id,
            period="2024-01",
            day_meter_value=values[0],
        )
        make_meter_reading(
            session,
            household_id=household.id,
            period="2024-02",
            day_meter_value=values[1],
        )
    return regular, sleeper


class TestEstimatesAtClose:
    def test_a_missing_household_is_estimated_and_billed_the_plain_tariff(
        self, client, session: Session
    ) -> None:
        regular, sleeper = _setup(client, session)
        # March: only `regular` submits (150 -> 50 kWh); sleeper's last real usage was 50.
        make_meter_reading(
            session, household_id=regular.id, period="2024-03", day_meter_value="150"
        )
        _bill(client, "2024-03", "200.00")

        assert _close(client, "2024-03").status_code == 200

        estimate = session.exec(
            select(MeterReading).where(
                MeterReading.household_id == sleeper.id,
                MeterReading.period == "2024-03",
            )
        ).one()
        assert estimate.source == "estimate"
        # virtual: 50 + average real usage (50) x 1.30
        assert estimate.day_meter_value == D("115.00")
        charges = {
            c.household_id: c
            for c in session.exec(
                select(HouseholdCharge).where(HouseholdCharge.period == "2024-03")
            )
        }
        assert charges[sleeper.id].is_estimated is True
        assert charges[sleeper.id].penalty_uah == D("0.00")
        assert charges[sleeper.id].day_usage_kwh == D("65.00")
        assert charges[sleeper.id].total_uah == D("130.00")  # 65 kWh x 2
        assert charges[regular.id].penalty_credit_uah == D("0.00")
        assert charges[regular.id].total_uah == D("100.00")

    def test_the_next_real_reading_is_measured_against_the_virtual_value(
        self, client, session: Session
    ) -> None:
        regular, sleeper = _setup(client, session)
        make_meter_reading(
            session, household_id=regular.id, period="2024-03", day_meter_value="150"
        )
        _bill(client, "2024-03", "200.00")
        _close(client, "2024-03")  # sleeper estimated at virtual 115
        make_meter_reading(
            session, household_id=sleeper.id, period="2024-04", day_meter_value="120"
        )
        make_meter_reading(
            session, household_id=regular.id, period="2024-04", day_meter_value="200"
        )
        _bill(client, "2024-04", "200.00")

        assert _close(client, "2024-04").status_code == 200

        april = {
            c.household_id: c
            for c in session.exec(
                select(HouseholdCharge).where(HouseholdCharge.period == "2024-04")
            )
        }
        # 120 against the virtual 115, not against the real 50: no double billing.
        assert april[sleeper.id].day_usage_kwh == D("5.00")

    def test_a_lower_real_reading_after_an_estimate_gives_negative_usage(
        self, client, session: Session
    ) -> None:
        regular, sleeper = _setup(client, session)
        make_meter_reading(
            session, household_id=regular.id, period="2024-03", day_meter_value="150"
        )
        _bill(client, "2024-03", "200.00")
        _close(client, "2024-03")  # sleeper virtual 115
        make_meter_reading(
            session, household_id=sleeper.id, period="2024-04", day_meter_value="80"
        )
        make_meter_reading(
            session, household_id=regular.id, period="2024-04", day_meter_value="200"
        )
        _bill(client, "2024-04", "150.00")

        assert _close(client, "2024-04").status_code == 200

        april = {
            c.household_id: c
            for c in session.exec(
                select(HouseholdCharge).where(HouseholdCharge.period == "2024-04")
            )
        }
        # 80 is above the last real reading (50): credit of 115 - 80 = 35 kWh
        assert april[sleeper.id].day_usage_kwh == D("-35.00")
        assert april[sleeper.id].tariff_uah == D("-70.00")  # a credit, not clamped to 0
        assert april[sleeper.id].total_uah == D("-70.00")
        assert april[regular.id].total_uah == D("100.00")  # 50 kWh x 2, flat

    def test_no_usage_history_is_estimated_at_zero_not_the_co_op_median(
        self, client, session: Session
    ) -> None:
        regular, _sleeper = _setup(client, session)
        baseline_only = make_household(
            session, name="New", user_id=make_user(session).id
        )
        make_meter_reading(
            session,
            household_id=baseline_only.id,
            period="2024-02",
            day_meter_value="500",
        )
        # A neighbour submits a big reading: the median would be 5000 kWh.
        make_meter_reading(
            session, household_id=regular.id, period="2024-03", day_meter_value="5100"
        )
        _bill(client, "2024-03", "300.00")

        assert _close(client, "2024-03").status_code == 200

        estimate = session.exec(
            select(MeterReading).where(
                MeterReading.household_id == baseline_only.id,
                MeterReading.period == "2024-03",
            )
        ).one()
        assert estimate.source == "estimate"
        assert estimate.day_meter_value == D("500")
        charge = session.exec(
            select(HouseholdCharge).where(
                HouseholdCharge.household_id == baseline_only.id,
                HouseholdCharge.period == "2024-03",
            )
        ).one()
        assert charge.total_uah == D("0.00")

    def test_inactive_households_are_not_estimated_and_never_submitted_ones_are_skipped(
        self, client, session: Session
    ) -> None:
        regular, sleeper = _setup(client, session)
        sleeper_row = session.get(type(sleeper), sleeper.id)
        sleeper_row.is_active = False
        make_household(session, name="Brand new")  # no readings at all
        make_meter_reading(
            session, household_id=regular.id, period="2024-03", day_meter_value="150"
        )
        session.flush()
        _bill(client, "2024-03", "100.00")

        assert _close(client, "2024-03").status_code == 200

        assert [
            r.source
            for r in session.exec(
                select(MeterReading).where(MeterReading.period == "2024-03")
            )
        ] == ["resident"]


class TestUnownedEstimatesAreFlagged:
    def test_close_lists_unowned_households_that_were_estimated(
        self, client, session: Session
    ) -> None:
        regular, sleeper = _setup(client, session)
        orphan = make_household(session, name="Orphan", user_id=None)
        for period, value in (("2024-01", "0"), ("2024-02", "40")):
            make_meter_reading(
                session,
                household_id=orphan.id,
                period=period,
                day_meter_value=value,
            )
        # March: only `regular` submits; sleeper (owned) and orphan are estimated.
        make_meter_reading(
            session, household_id=regular.id, period="2024-03", day_meter_value="150"
        )
        _bill(client, "2024-03", "200.00")

        response = _close(client, "2024-03")

        assert response.status_code == 200
        assert response.json()["unowned_estimated"] == [
            {"household_id": orphan.id, "name": "Orphan"}
        ]

    def test_close_lists_nothing_when_every_estimated_household_has_an_owner(
        self, client, session: Session
    ) -> None:
        regular, _ = _setup(client, session)
        make_meter_reading(
            session, household_id=regular.id, period="2024-03", day_meter_value="150"
        )
        _bill(client, "2024-03", "200.00")

        response = _close(client, "2024-03")

        assert response.json()["unowned_estimated"] == []


class TestCurrentPeriodAndAdminStatus:
    def test_residents_can_see_whether_the_current_period_is_closed(
        self, client, session: Session
    ) -> None:
        from app.core.domain import current_billing_period
        from app.db.models import BillingPeriod

        user = make_user(session)
        authenticate(client, user)
        period = current_billing_period()

        assert client.get("/billing/current-period").json() == {
            "period": period,
            "status": "open",
        }

        session.add(BillingPeriod(period=period, status="closed"))
        session.flush()
        assert client.get("/billing/current-period").json()["status"] == "closed"

    def test_the_admin_dashboard_labels_estimates(
        self, client, session: Session
    ) -> None:
        from app.core.domain import current_billing_period

        authenticate(client, make_user(session, is_admin=True))
        household = make_household(session, user_id=make_user(session).id)
        reading = make_meter_reading(
            session, household_id=household.id, period=current_billing_period()
        )
        reading.source = "estimate"
        session.flush()

        rows = client.get("/admin/dashboard").json()["households"]

        assert (
            next(r for r in rows if r["id"] == household.id)["submission_status"]
            == "estimated"
        )


def _admin(client, session: Session, *, day_rate: str, night_rate: str = "0"):
    authenticate(client, make_user(session, is_admin=True))
    make_electricity_rate(session, day_rate_uah=day_rate, night_rate_uah=night_rate)


def _readings(session: Session, household, series: dict, source: str = "resident"):
    """`series` maps period -> day value or (day, night) values."""
    for period, value in series.items():
        day, night = value if isinstance(value, tuple) else (value, "0")
        make_meter_reading(
            session,
            household_id=household.id,
            period=period,
            day_meter_value=day,
            night_meter_value=night,
            source=source,
        )


def _estimate_of(session: Session, household, period: str) -> MeterReading:
    return session.exec(
        select(MeterReading).where(
            MeterReading.household_id == household.id,
            MeterReading.period == period,
        )
    ).one()


def _charge_of(session: Session, household, period: str) -> HouseholdCharge:
    return session.exec(
        select(HouseholdCharge).where(
            HouseholdCharge.household_id == household.id,
            HouseholdCharge.period == period,
        )
    ).one()


def _close_with_bill(client, session: Session, period: str) -> None:
    """Closing needs at least one reading in the period: a companion plot
    always submits, so the household under test is the one that may miss."""
    from app.db.models import Household

    companion = session.exec(
        select(Household).where(Household.name == "Companion")
    ).first() or make_household(session, name="Companion")
    make_meter_reading(session, household_id=companion.id, period=period)
    _bill(client, period, "100.00")
    assert _close(client, period).status_code == 200


class TestEstimateBasis:
    def test_only_the_last_12_months_count_across_a_year_boundary(
        self, client, session: Session
    ) -> None:
        _admin(client, session, day_rate="10")
        plot = make_household(session, name="Plot", user_id=make_user(session).id)
        # 2024-05 used 1000 kWh (13 months before the close): outside the window.
        # 2024-06 .. 2025-05 each used 10 kWh.
        series = {"2024-04": "0", "2024-05": "1000"}
        value = 1000
        period = "2024-05"
        for _ in range(12):
            from app.core.domain import next_period

            period = next_period(period)
            value += 10
            series[period] = str(value)
        _readings(session, plot, series)

        _close_with_bill(client, session, "2025-06")

        # 10 x 1.30 = 13.00 (a 13th month would pull the average to ~86)
        assert _estimate_of(session, plot, "2025-06").day_meter_value == D("1133.00")

    def test_estimated_trued_up_and_gap_months_say_nothing_about_real_usage(
        self, client, session: Session
    ) -> None:
        _admin(client, session, day_rate="2")
        plot = make_household(session, name="Plot", user_id=make_user(session).id)
        _readings(
            session,
            plot,
            {"2024-01": "0", "2024-02": "20", "2024-04": "1000", "2024-05": "1040"},
        )
        _readings(session, plot, {"2024-03": "25"}, source="estimate")
        _readings(session, plot, {"2024-07": "5000", "2024-08": "5060"})
        # Eligible: Feb (20), May (40), Aug (60). Mar is an estimate, Apr is
        # measured against an estimate, Jul follows a missing June.

        _close_with_bill(client, session, "2024-09")

        # avg 40 x 1.30 = 52.00
        assert _estimate_of(session, plot, "2024-09").day_meter_value == D("5112.00")

    def test_day_and_night_are_averaged_separately(
        self, client, session: Session
    ) -> None:
        _admin(client, session, day_rate="2", night_rate="1")
        plot = make_household(session, name="Plot", user_id=make_user(session).id)
        _readings(
            session,
            plot,
            {"2024-01": ("0", "0"), "2024-02": ("10", "4"), "2024-03": ("40", "4")},
        )

        _close_with_bill(client, session, "2024-04")

        estimate = _estimate_of(session, plot, "2024-04")
        assert (estimate.day_meter_value, estimate.night_meter_value) == (
            D("66.00"),  # 40 + avg 20 x 1.30
            D("6.60"),  # 4 + avg 2 x 1.30
        )
        assert _charge_of(session, plot, "2024-04").total_uah == D("54.60")


class TestEstimateThreshold:
    def _closed_with_usage(self, client, session: Session, usage: str):
        _admin(client, session, day_rate="1.00")
        plot = make_household(session, name="Plot", user_id=make_user(session).id)
        _readings(session, plot, {"2024-01": "0", "2024-02": usage})
        _close_with_bill(client, session, "2024-03")
        return plot

    def test_an_estimate_worth_just_under_50_uah_is_zero(
        self, client, session: Session
    ) -> None:
        # 38.45 x 1.30 = 49.985 -> 49.99 UAH
        plot = self._closed_with_usage(client, session, "38.45")

        assert _estimate_of(session, plot, "2024-03").day_meter_value == D("38.45")
        assert _charge_of(session, plot, "2024-03").total_uah == D("0.00")

    def test_an_estimate_worth_exactly_50_uah_is_billed(
        self, client, session: Session
    ) -> None:
        # 38.46 x 1.30 = 50.00 UAH on the nose
        plot = self._closed_with_usage(client, session, "38.46")

        assert _estimate_of(session, plot, "2024-03").day_meter_value == D("88.46")
        assert _charge_of(session, plot, "2024-03").total_uah == D("50.00")


class TestConsecutiveMisses:
    def _two_misses_then_a_real_reading(self, client, session: Session):
        _admin(client, session, day_rate="2")
        plot = make_household(session, name="Plot", user_id=make_user(session).id)
        _readings(session, plot, {"2024-01": "0", "2024-02": "100"})
        _close_with_bill(client, session, "2024-03")
        _close_with_bill(client, session, "2024-04")
        return plot

    def test_the_second_missed_month_in_a_row_is_zero(
        self, client, session: Session
    ) -> None:
        plot = self._two_misses_then_a_real_reading(client, session)

        assert _estimate_of(session, plot, "2024-03").day_meter_value == D("230.00")
        second = _estimate_of(session, plot, "2024-04")
        assert second.source == "estimate"
        assert second.day_meter_value == D("230.00")
        assert _charge_of(session, plot, "2024-03").total_uah == D("260.00")
        assert _charge_of(session, plot, "2024-04").total_uah == D("0.00")

    def test_the_real_reading_after_two_misses_bills_both_months_once(
        self, client, session: Session
    ) -> None:
        plot = self._two_misses_then_a_real_reading(client, session)
        # Real consumption since February: 160 kWh (100 -> 260).
        _readings(session, plot, {"2024-05": "260"})

        _close_with_bill(client, session, "2024-05")

        may = _charge_of(session, plot, "2024-05")
        assert may.day_usage_kwh == D("30.00")  # 260 against the virtual 230
        billed = sum(
            _charge_of(session, plot, p).day_usage_kwh
            for p in ("2024-03", "2024-04", "2024-05")
        )
        assert billed == D("160.00")  # equals the meter's real movement


class TestNoHistory:
    def test_a_household_with_no_reading_at_all_is_skipped_and_reported(
        self, client, session: Session
    ) -> None:
        _admin(client, session, day_rate="2")
        regular = make_household(session, name="Regular", user_id=make_user(session).id)
        newcomer = make_household(session, name="Newcomer")  # no readings
        _readings(session, regular, {"2024-02": "0", "2024-03": "10"})

        _close_with_bill(client, session, "2024-03")

        assert (
            session.exec(
                select(MeterReading).where(MeterReading.household_id == newcomer.id)
            ).all()
            == []
        )
        entry = session.exec(
            select(AuditLog).where(
                AuditLog.action == "periodClosed", AuditLog.period == "2024-03"
            )
        ).one()
        assert entry.after["households_without_history"] == [newcomer.id]


class TestRestatementAgreesWithClose:
    def test_re_deriving_a_closed_estimated_month_gives_the_stored_charge(
        self, client, session: Session
    ) -> None:
        _admin(client, session, day_rate="2.37", night_rate="1.19")
        plot = make_household(session, name="Plot", user_id=make_user(session).id)
        _readings(
            session,
            plot,
            {"2024-01": ("0", "0"), "2024-02": ("101.7", "33.3")},
        )
        _close_with_bill(client, session, "2024-03")  # estimated
        # Real reading below the last real one (typo): credit capped at the estimate.
        _readings(session, plot, {"2024-04": ("90", "20")})
        _close_with_bill(client, session, "2024-04")

        for period in ("2024-03", "2024-04"):
            stored = _charge_of(session, plot, period)
            from_readings = reconcile_period(
                charge_inputs_for_period(session=session, period=period),
                day_rate_uah=D("2.37"),
                night_rate_uah=D("1.19"),
            ).lines[0]
            restated = reconcile_period(
                _inputs_with_overrides(
                    session=session, period=period, corrections=Corrections()
                ),
                day_rate_uah=D("2.37"),
                night_rate_uah=D("1.19"),
            ).lines[0]
            assert from_readings.total_uah == stored.total_uah
            assert restated.total_uah == stored.total_uah
            assert restated.day_usage_kwh == stored.day_usage_kwh
        # the typo credit is capped at the estimate (it cannot exceed what was billed)
        assert _charge_of(session, plot, "2024-04").day_usage_kwh == D("-132.21")
