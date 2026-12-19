"""Households that miss the window are estimated at close and pay the plain
tariff on the estimate (no penalty, no credit to the others)."""

import random
from decimal import Decimal

from sqlmodel import Session, select

from app.core.domain import ChargeInput, derive_usage, reconcile_period
from app.db.models import HouseholdCharge, MeterReading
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
        assert estimate.day_meter_value == D("100")  # virtual: 50 + 50 estimated
        charges = {
            c.household_id: c
            for c in session.exec(
                select(HouseholdCharge).where(HouseholdCharge.period == "2024-03")
            )
        }
        assert charges[sleeper.id].is_estimated is True
        assert charges[sleeper.id].penalty_uah == D("0.00")
        assert charges[sleeper.id].total_uah == D("100.00")  # 50 kWh x 2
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
        _close(client, "2024-03")  # sleeper estimated at virtual 100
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
        # 120 against the virtual 100, not against the real 50: no double billing.
        assert april[sleeper.id].day_usage_kwh == D("20")

    def test_a_lower_real_reading_after_an_estimate_gives_negative_usage(
        self, client, session: Session
    ) -> None:
        regular, sleeper = _setup(client, session)
        make_meter_reading(
            session, household_id=regular.id, period="2024-03", day_meter_value="150"
        )
        _bill(client, "2024-03", "200.00")
        _close(client, "2024-03")  # sleeper virtual 100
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
        assert april[sleeper.id].day_usage_kwh == D("-20")
        assert april[sleeper.id].tariff_uah == D("-40.00")  # a credit, not clamped to 0
        assert april[sleeper.id].total_uah == D("-40.00")
        assert april[regular.id].total_uah == D("100.00")  # 50 kWh x 2, flat

    def test_no_usage_history_falls_back_to_the_median_never_zero(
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
        make_meter_reading(
            session, household_id=regular.id, period="2024-03", day_meter_value="160"
        )
        _bill(client, "2024-03", "300.00")

        assert _close(client, "2024-03").status_code == 200

        estimate = session.exec(
            select(MeterReading).where(
                MeterReading.household_id == baseline_only.id,
                MeterReading.period == "2024-03",
            )
        ).one()
        assert estimate.day_meter_value > D("500")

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
