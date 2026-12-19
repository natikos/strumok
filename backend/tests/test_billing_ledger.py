"""Billing ledger: the pure statement function, the
append-only charges table and the statements endpoint."""

import random
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session

from app.core.domain import (
    ChargeInput,
    compute_period_statement,
    current_billing_period,
    derive_usage,
    money,
    previous_period,
)
from app.db.models import BillingPeriod, HouseholdCharge
from tests.factories import (
    authenticate,
    make_electricity_rate,
    make_household,
    make_meter_reading,
    make_user,
)

D = Decimal


class TestDeriveUsage:
    def test_first_reading_is_a_baseline(self) -> None:
        assert derive_usage(None, D("1500")) == D("0")

    def test_difference_between_consecutive_readings(self) -> None:
        assert derive_usage(D("1500"), D("1620.5")) == D("120.5")

    def test_meter_decrease_counts_as_zero(self) -> None:
        assert derive_usage(D("1500"), D("20")) == D("0")


class TestMoney:
    def test_rounds_half_up_so_a_calculator_agrees(self) -> None:
        assert money(D("0.125")) == D("0.13")
        assert money(D("0.135")) == D("0.14")
        assert money(D("2.675")) == D("2.68")


class TestComputePeriodStatement:
    def _line(self, household_id: int, day: str, night: str) -> ChargeInput:
        return ChargeInput(
            household_id=household_id,
            owner_user_id=None,
            reading_id=None,
            day_usage_kwh=D(day),
            night_usage_kwh=D(night),
        )

    def test_tariff_is_usage_times_rate_and_total_equals_tariff(self) -> None:
        (line,) = compute_period_statement(
            [self._line(1, "100", "50")],
            day_rate_uah=D("4.32"),
            night_rate_uah=D("2.16"),
        )

        assert line.tariff_uah == D("540.00")
        assert line.total_uah == line.tariff_uah
        assert line.loss_share_uah == D("0.00")

    def test_zero_usage_household_is_charged_nothing(self) -> None:
        (line,) = compute_period_statement(
            [self._line(1, "0", "0")], day_rate_uah=D("4.32"), night_rate_uah=D("2.16")
        )
        assert line.total_uah == D("0.00")

    def test_lines_are_ordered_by_household_and_deterministic(self) -> None:
        rng = random.Random(1)
        inputs = [
            self._line(i, str(rng.randint(0, 900)), str(rng.randint(0, 900)))
            for i in range(1, 30)
        ]
        shuffled = rng.sample(inputs, len(inputs))
        args = {"day_rate_uah": D("4.32"), "night_rate_uah": D("2.16")}

        first = compute_period_statement(inputs, **args)
        second = compute_period_statement(shuffled, **args)

        assert first == second
        assert [line.household_id for line in first] == sorted(
            line.household_id for line in first
        )

    def test_every_amount_is_a_whole_kopeck_for_arbitrary_inputs(self) -> None:
        rng = random.Random(7)
        for _ in range(200):
            inputs = [
                self._line(
                    i,
                    f"{rng.randint(0, 5000)}.{rng.randint(0, 99):02d}",
                    f"{rng.randint(0, 5000)}.{rng.randint(0, 99):02d}",
                )
                for i in range(1, rng.randint(1, 8))
            ]
            for line in compute_period_statement(
                inputs,
                day_rate_uah=D(f"{rng.randint(1, 9)}.{rng.randint(0, 9999):04d}"),
                night_rate_uah=D(f"{rng.randint(1, 9)}.{rng.randint(0, 9999):04d}"),
            ):
                assert line.total_uah == line.total_uah.quantize(D("0.01"))
                assert line.total_uah >= 0


class TestChargesAreAppendOnly:
    @pytest.mark.parametrize(
        "statement",
        ["UPDATE household_charges SET total_uah = 1", "DELETE FROM household_charges"],
    )
    def test_update_and_delete_fail_in_the_database(
        self, session: Session, statement: str
    ) -> None:
        household = make_household(session)
        session.add(BillingPeriod(period="2026-03", status="closed"))
        session.flush()
        session.add(
            HouseholdCharge(
                period="2026-03",
                household_id=household.id,
                day_usage_kwh=D("0"),
                night_usage_kwh=D("0"),
                tariff_uah=D("1"),
                total_uah=D("1"),
            )
        )
        session.flush()

        with pytest.raises(DBAPIError, match="append-only"):
            session.execute(text(statement))


class TestStatementsEndpoint:
    def test_returns_closed_charges_and_a_provisional_current_line(
        self, client, session: Session
    ) -> None:
        user = make_user(session)
        household = make_household(session, user_id=user.id)
        make_electricity_rate(session, day_rate_uah="2", night_rate_uah="1")
        current = current_billing_period()
        before = previous_period(current)
        session.add(BillingPeriod(period=before, status="closed"))
        session.flush()
        session.add(
            HouseholdCharge(
                period=before,
                household_id=household.id,
                day_usage_kwh=D("5"),
                night_usage_kwh=D("0"),
                tariff_uah=D("10"),
                total_uah=D("10"),
            )
        )
        make_meter_reading(
            session,
            household_id=household.id,
            period=before,
            day_meter_value="100",
            night_meter_value="50",
        )
        make_meter_reading(
            session,
            household_id=household.id,
            period=current,
            day_meter_value="130",
            night_meter_value="60",
        )
        authenticate(client, user)

        body = client.get("/billing/statements").json()

        assert [(row["period"], row["status"]) for row in body] == [
            (current, "provisional"),
            (before, "closed"),
        ]
        assert body[0]["total_uah"] == "70.00"  # 30 kWh × 2 + 10 kWh × 1
        assert body[1]["total_uah"] == "10.00"

    def test_is_scoped_to_the_callers_household(self, client, session: Session) -> None:
        mine = make_user(session)
        other_household = make_household(session, user_id=make_user(session).id)
        make_household(session, user_id=mine.id)
        authenticate(client, mine)

        response = client.get(f"/billing/statements?household_id={other_household.id}")

        assert response.status_code == 403

    def test_requires_authentication(self, client) -> None:
        assert client.get("/billing/statements").status_code == 401


class TestLossAllocation:
    def _inputs(self, usages: list[tuple[str, str]]) -> list[ChargeInput]:
        return [
            ChargeInput(
                household_id=i,
                owner_user_id=None,
                reading_id=None,
                day_usage_kwh=D(day),
                night_usage_kwh=D(night),
            )
            for i, (day, night) in enumerate(usages, start=1)
        ]

    def test_total_is_the_flat_tariff_whatever_the_bill_says(self) -> None:
        from app.core.domain import reconcile_period

        rng = random.Random(42)
        for _ in range(200):
            usages = [
                (
                    f"{rng.randint(0, 800)}.{rng.randint(0, 99):02d}",
                    f"{rng.randint(0, 800)}.{rng.randint(0, 99):02d}",
                )
                for _ in range(rng.randint(1, 10))
            ]
            bill = D(f"{rng.randint(0, 9000)}.{rng.randint(0, 99):02d}")
            rates = {"day_rate_uah": D("4.32"), "night_rate_uah": D("2.16")}

            with_bill = reconcile_period(
                self._inputs(usages), bill_total_uah=bill, **rates
            )
            without = reconcile_period(self._inputs(usages), **rates)

            for line, (day, night) in zip(with_bill.lines, usages, strict=True):
                expected = money(D(day) * D("4.32") + D(night) * D("2.16"))
                assert line.total_uah == expected
                assert line.tariff_uah == expected
                assert line.loss_share_uah == D("0.00")
                assert line.penalty_uah == D("0.00")
                assert line.penalty_credit_uah == D("0.00")
            assert [x.total_uah for x in with_bill.lines] == [
                x.total_uah for x in without.lines
            ]

    def test_loss_is_bill_minus_tariff_and_is_not_billed(self) -> None:
        from app.core.domain import reconcile_period

        result = reconcile_period(
            self._inputs([("100", "0"), ("300", "0")]),
            day_rate_uah=D("1"),
            night_rate_uah=D("1"),
            bill_total_uah=D("500.00"),  # tariff 400, unbilled difference 100
        )

        assert result.loss_uah == D("100.00")
        assert [x.total_uah for x in result.lines] == [D("100.00"), D("300.00")]
        assert sum(x.total_uah for x in result.lines) != D("500.00")

    def test_negative_loss_when_the_meters_read_above_the_bill(self) -> None:
        from app.core.domain import reconcile_period

        result = reconcile_period(
            self._inputs([("100", "0"), ("100", "0")]),
            day_rate_uah=D("1"),
            night_rate_uah=D("1"),
            bill_total_uah=D("190.00"),
        )

        assert result.loss_uah == D("-10.00")
        assert [x.total_uah for x in result.lines] == [D("100.00"), D("100.00")]

    def test_loss_is_none_without_a_bill(self) -> None:
        from app.core.domain import reconcile_period

        result = reconcile_period(
            self._inputs([("5", "5")]), day_rate_uah=D("1"), night_rate_uah=D("1")
        )

        assert result.loss_uah is None
        assert result.total_tariff_uah == D("10.00")

    def test_without_a_bill_it_is_tariff_only(self) -> None:
        from app.core.domain import reconcile_period

        result = reconcile_period(
            self._inputs([("10", "0")]), day_rate_uah=D("2"), night_rate_uah=D("1")
        )

        assert result.loss_uah is None
        assert result.lines[0].total_uah == D("20.00")


class TestEstimateUsage:
    def test_no_eligible_month_means_no_basis_so_zero(self) -> None:
        from app.core.domain import estimate_usage

        assert estimate_usage([]) == (D("0.00"), D("0.00"))

    def test_one_month_is_that_month_plus_thirty_percent(self) -> None:
        from app.core.domain import estimate_usage

        assert estimate_usage([(D("100"), D("40"))]) == (D("130.00"), D("52.00"))

    def test_several_months_are_averaged_before_the_markup(self) -> None:
        from app.core.domain import estimate_usage

        months = [(D("10"), D("5")), (D("50"), D("0")), (D("30"), D("1"))]
        assert estimate_usage(months) == (D("39.00"), D("2.60"))

    def test_rounding_happens_once_at_the_end_not_on_the_average(self) -> None:
        from app.core.domain import estimate_usage

        # (1+1+2) x 1.30 / 3 = 1.7333 -> 1.73
        three = [(D("1"), D("0")), (D("1"), D("0")), (D("2"), D("0"))]
        assert estimate_usage(three)[0] == D("1.73")
        # 1 x 1.30 / 7 = 0.1857 -> 0.19; rounding the average first
        # (0.14 x 1.30 = 0.182) would give 0.18.
        seven = [(D("1"), D("0"))] + [(D("0"), D("0"))] * 6
        assert estimate_usage(seven)[0] == D("0.19")

    def test_a_half_cent_rounds_up(self) -> None:
        from app.core.domain import estimate_usage

        # 0.05 x 1.30 = 0.065 -> 0.07 (half-up, not banker's 0.06)
        assert estimate_usage([(D("0.05"), D("0.15"))]) == (D("0.07"), D("0.20"))


class TestDeriveUsageFloor:
    def test_a_real_reading_between_the_last_real_and_the_estimate_is_a_credit(
        self,
    ) -> None:
        # last real 50, estimate 115, real 80: 35 kWh credited back.
        assert derive_usage(
            D("115"), D("80"), previous_is_estimate=True, last_real_value=D("50")
        ) == D("-35")

    def test_a_real_reading_below_the_last_real_one_credits_at_most_the_estimate(
        self,
    ) -> None:
        # 10 is a typo or a swapped meter: credit only 115 - 50 = 65.
        assert derive_usage(
            D("115"), D("10"), previous_is_estimate=True, last_real_value=D("50")
        ) == D("-65")

    def test_without_a_floor_a_lower_reading_after_an_estimate_is_fully_credited(
        self,
    ) -> None:
        assert derive_usage(D("115"), D("10"), previous_is_estimate=True) == D("-105")

    def test_the_floor_does_not_change_a_real_previous_reading(self) -> None:
        assert derive_usage(
            D("100"), D("10"), previous_is_estimate=False, last_real_value=D("50")
        ) == D("0")
