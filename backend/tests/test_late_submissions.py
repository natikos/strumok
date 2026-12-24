"""Late and missed submissions, end to end through the API.

One plot really uses 100 day / 40 night kWh a month (564.00 UAH). Whatever it
skips, corrects or reports late, every kWh has to be billed exactly once, so
each scenario checks the reading, the kWh, the charge and the balance after
every step. All figures are invented.
"""

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlmodel import Session, select

from app.core.domain.billing import KYIV_TZ, next_period
from app.core.time import set_clock_offset
from app.db.models import (
    BillingPeriod,
    ChargeAdjustment,
    HouseholdCharge,
    MeterReading,
)
from tests.factories import (
    authenticate,
    make_electricity_rate,
    make_household,
    make_meter_reading,
    make_user,
)

D = Decimal
P1, P2, P3, P4 = "2026-03", "2026-04", "2026-05", "2026-06"


@pytest.fixture(autouse=True)
def _restore_clock() -> Iterator[None]:
    yield
    set_clock_offset(timedelta(0))


class World:
    """A co-op with a neighbour who always submits and the plot under test."""

    def __init__(self, client, session: Session, *, history: bool = True) -> None:
        self.client = client
        self.session = session
        self.at("2025-11", 1)  # the plots are older than every period used here
        self.admin = make_user(session, is_admin=True)
        self.owner = make_user(session, first_name="Olena")
        make_electricity_rate(
            session,
            day_rate_uah="4.70",
            night_rate_uah="2.35",
            effective_from="2025-01",
        )
        self.neighbour = make_household(
            session, name="Neighbour", user_id=make_user(session).id
        )
        self.plot = make_household(session, name="Plot", user_id=self.owner.id)
        make_meter_reading(session, household_id=self.neighbour.id, period="2026-02")
        for period in ("2025-12", "2026-01", "2026-02"):
            session.add(BillingPeriod(period=period, status="closed"))
        if history:
            self.history("1000", "500", "1100", "540", "1200", "580")
        session.flush()
        self.at(P1, 1)

    def history(self, *values: str) -> None:
        for period, day, night in zip(
            ("2025-12", "2026-01", "2026-02"), values[::2], values[1::2]
        ):
            make_meter_reading(
                self.session,
                household_id=self.plot.id,
                period=period,
                day_meter_value=day,
                night_meter_value=night,
            )

    def at(self, period: str, day: int) -> None:
        """Noon, Kyiv, on `day` of the month in which `period` is reported."""
        year, month = (int(part) for part in next_period(period).split("-"))
        moment = datetime(year, month, day, 12, tzinfo=KYIV_TZ)
        set_clock_offset(moment - datetime.now(timezone.utc))

    def as_owner(self):
        authenticate(self.client, self.owner)
        return self.client

    def as_admin(self):
        authenticate(self.client, self.admin)
        return self.client

    def submit(self, period: str, day: str, night: str):
        return self.as_owner().post(
            "/meter-readings",
            params={"household_id": self.plot.id},
            json={
                "period": period,
                "day_meter_value": day,
                "night_meter_value": night,
            },
        )

    def admin_reading(self, period: str, day: str, night: str):
        return self.as_admin().post(
            f"/admin/households/{self.plot.id}/readings",
            json={
                "period": period,
                "day_meter_value": day,
                "night_meter_value": night,
                "reason": "phoned in",
            },
        )

    def hand_over(self, new_owner, day: str, night: str):
        return self.as_admin().patch(
            f"/admin/households/{self.plot.id}/owner",
            json={
                "user_id": new_owner.id,
                "confirm_reassignment": True,
                "handover_day_meter_value": day,
                "handover_night_meter_value": night,
                "acknowledge_balance": True,
            },
        )

    def owed_by(self, user) -> Decimal:
        """What `user` was billed for the plot, corrections included."""
        charges = self.session.exec(
            select(HouseholdCharge.total_uah).where(
                HouseholdCharge.household_id == self.plot.id,
                HouseholdCharge.owner_user_id == user.id,
            )
        )
        return sum(charges, D("0.00"))

    def restate(self, period: str, day: str, night: str):
        return self.as_admin().post(
            f"/admin/periods/{period}/restate",
            json={
                "corrections": {
                    "readings": [
                        {
                            "household_id": self.plot.id,
                            "day_meter_value": day,
                            "night_meter_value": night,
                        }
                    ]
                },
                "reason": "late reading",
                "confirm": True,
            },
        )

    def pay(self, amount: str, paid_on: str) -> None:
        response = self.as_admin().post(
            f"/admin/households/{self.plot.id}/payments",
            json={"amount_uah": amount, "paid_on": paid_on, "method": "transfer"},
        )
        assert response.status_code == 201, response.text

    def close(self, period: str, *, acknowledge: bool = False):
        """The neighbour submits, the bill is entered, the window passes."""
        if not self.session.exec(
            select(MeterReading).where(
                MeterReading.household_id == self.neighbour.id,
                MeterReading.period == period,
            )
        ).first():
            make_meter_reading(
                self.session, household_id=self.neighbour.id, period=period
            )
        client = self.as_admin()
        bill = client.put(
            f"/admin/periods/{period}/bill",
            json={
                "day_kwh": "1",
                "night_kwh": "1",
                "total_uah": "1000.00",
                "confirm": True,
            },
        )
        assert bill.status_code == 200, bill.text
        return client.post(
            f"/admin/periods/{period}/close",
            json={"confirm": True, "acknowledge_flags": acknowledge},
        )

    def close_ok(self, period: str, *, acknowledge: bool = False) -> None:
        self.at(period, 10)
        response = self.close(period, acknowledge=acknowledge)
        assert response.status_code == 200, response.text

    def balance(self) -> Decimal:
        rows = self.as_admin().get("/admin/balances").json()["households"]
        return next(
            D(r["balance_uah"]) for r in rows if r["household_id"] == self.plot.id
        )

    def billed(self, period: str):
        """(day reading, night reading, source, day kWh, night kWh, charge)."""
        charge = self.session.exec(
            select(HouseholdCharge).where(
                HouseholdCharge.household_id == self.plot.id,
                HouseholdCharge.period == period,
            )
        ).one()
        reading = self.session.exec(
            select(MeterReading).where(
                MeterReading.household_id == self.plot.id,
                MeterReading.period == period,
            )
        ).one()
        return (
            reading.day_meter_value,
            reading.night_meter_value,
            reading.source,
            charge.day_usage_kwh,
            charge.night_usage_kwh,
            charge.total_uah,
        )

    def adjustments(self) -> list[tuple[str, Decimal]]:
        return [
            (a.applies_to_period, a.amount_uah)
            for a in self.session.exec(
                select(ChargeAdjustment)
                .where(ChargeAdjustment.household_id == self.plot.id)
                .order_by(ChargeAdjustment.id)  # type: ignore[arg-type]
            )
        ]


def row(day, night, source, day_kwh, night_kwh, charge):
    return (D(day), D(night), source, D(day_kwh), D(night_kwh), D(charge))


# The plot skipped P1: 1200/580 + (100/40 x 1.30), 130 x 4.70 + 52 x 2.35.
ESTIMATED = row("1330", "632", "estimate", "130", "52", "733.20")


@pytest.fixture
def world(client, session: Session) -> World:
    return World(client, session)


class TestAfterTheWindow:
    def test_a_reading_after_the_5th_is_billed_like_one_on_time(self, world) -> None:
        world.at(P1, 9)

        assert world.submit(P1, "1300", "620").status_code == 201

        world.close_ok(P1)
        assert world.billed(P1) == row("1300", "620", "resident", "100", "40", "564.00")
        assert world.balance() == D("564.00")

    def test_a_reading_after_the_close_is_refused_and_changes_nothing(
        self, world
    ) -> None:
        world.close_ok(P1)

        response = world.submit(P1, "1300", "620")

        assert (response.status_code, response.json()["detail"]) == (
            409,
            "periodClosed",
        )
        assert world.billed(P1) == ESTIMATED
        assert world.balance() == D("733.20")


class TestAPastMonth:
    def test_a_resident_cannot_report_it_before_or_after_the_close(self, world) -> None:
        world.at(P2, 2)
        before = world.submit(P1, "1300", "620")
        world.close(P1)
        after = world.submit(P1, "1300", "620")

        assert before.json()["detail"] == after.json()["detail"] == "periodNotOpen"

    def test_the_admin_enters_it_before_the_close(self, world) -> None:
        world.at(P2, 2)
        assert world.submit(P2, "1400", "660").status_code == 201
        assert world.admin_reading(P1, "1300", "620").status_code == 201

        assert world.close(P1).status_code == 200
        assert world.billed(P1) == row("1300", "620", "admin", "100", "40", "564.00")
        assert world.balance() == D("564.00")
        world.close_ok(P2)
        assert world.billed(P2) == row("1400", "660", "resident", "100", "40", "564.00")
        assert world.balance() == D("1128.00")

    def test_the_admin_enters_it_after_the_close_as_a_restatement(self, world) -> None:
        world.close_ok(P1)
        world.at(P2, 2)
        refused = world.admin_reading(P1, "1300", "620")
        assert (refused.status_code, refused.json()["detail"]) == (409, "periodClosed")

        assert world.restate(P1, "1300", "620").status_code == 200

        # The charge stays; the reading becomes real and the difference is posted.
        assert world.billed(P1) == row("1300", "620", "admin", "130", "52", "733.20")
        assert world.adjustments() == [(P1, D("-169.20"))]
        assert world.balance() == D("564.00")
        assert world.submit(P2, "1400", "660").status_code == 201
        world.close_ok(P2)
        assert world.billed(P2) == row("1400", "660", "resident", "100", "40", "564.00")
        assert world.balance() == D("1128.00")

    def test_a_restatement_after_the_true_up_does_not_credit_it_twice(
        self, world
    ) -> None:
        world.close_ok(P1)
        world.at(P2, 2)
        world.submit(P2, "1400", "660")
        world.close_ok(P2)
        assert world.billed(P2) == row("1400", "660", "resident", "70", "28", "394.80")

        assert world.restate(P1, "1300", "620").status_code == 200

        assert world.adjustments() == [(P1, D("-169.20")), (P2, D("169.20"))]
        assert world.balance() == D("1128.00")


class TestClosingOutOfOrder:
    def test_a_month_cannot_be_closed_before_an_earlier_open_one(self, world) -> None:
        """Closing P2 first bills P1 + P2 against the last closed reading; closing
        P1 afterwards would bill P1 a second time."""
        world.at(P1, 2)
        assert world.submit(P1, "1300", "620").status_code == 201
        world.at(P2, 10)
        assert world.submit(P2, "1400", "660").status_code == 201

        response = world.close(P2)

        assert (response.status_code, response.json()["detail"]) == (
            409,
            "earlierPeriodOpen",
        )
        overview = {
            p["period"]: p for p in world.as_admin().get("/admin/periods").json()
        }
        assert "earlierPeriodOpen" in overview[P2]["blockers"]
        assert "earlierPeriodOpen" not in overview[P1]["blockers"]
        assert world.close(P1).status_code == 200
        assert world.close(P2).status_code == 200
        assert world.balance() == D("1128.00")

    def test_a_month_nobody_reported_still_blocks_the_next(self, world) -> None:
        """No row and no readings exist for P1, yet it was never billed."""
        world.at(P2, 10)
        world.submit(P2, "1400", "660")

        response = world.close(P2)

        assert response.json()["detail"] == "earlierPeriodOpen"
        assert world.close(P1).status_code == 200
        assert world.close(P2).status_code == 200
        assert world.balance() == D("1128.00")


class TestSkippedMonths:
    def test_one_skipped_month(self, world) -> None:
        world.close_ok(P1)
        assert world.billed(P1) == ESTIMATED
        assert world.balance() == D("733.20")

        world.at(P2, 2)
        world.submit(P2, "1400", "660")
        world.close_ok(P2)

        assert world.billed(P2) == row("1400", "660", "resident", "70", "28", "394.80")
        assert world.balance() == 2 * D("564.00")

    def test_two_skipped_months(self, world) -> None:
        world.close_ok(P1)
        world.close_ok(P2)
        assert world.billed(P2) == row("1330", "632", "estimate", "0", "0", "0.00")
        assert world.balance() == D("733.20")

        world.at(P3, 2)
        world.submit(P3, "1500", "700")
        world.close_ok(P3)

        assert world.billed(P3) == row("1500", "700", "resident", "170", "68", "958.80")
        assert world.balance() == 3 * D("564.00")

    def test_three_skipped_months(self, world) -> None:
        for period in (P1, P2, P3):
            world.close_ok(period)
        assert world.billed(P3) == row("1330", "632", "estimate", "0", "0", "0.00")
        assert world.balance() == D("733.20")

        world.at(P4, 2)
        world.submit(P4, "1600", "740")
        # Four months at once look like a spike, so the admin is asked to check.
        world.close_ok(P4, acknowledge=True)

        assert world.billed(P4) == row(
            "1600", "740", "resident", "270", "108", "1522.80"
        )
        assert world.balance() == 4 * D("564.00")

    def test_a_middle_month_restated_later_keeps_the_total(self, world) -> None:
        for period in (P1, P2):
            world.close_ok(period)
        world.at(P3, 2)
        assert world.restate(P1, "1300", "620").status_code == 200
        # P2's virtual 1330/632 now stands 30/12 above the real P1 value.
        assert world.adjustments() == [(P1, D("-169.20")), (P2, D("169.20"))]
        assert world.balance() == D("733.20")

        world.submit(P3, "1500", "700")
        world.close_ok(P3)

        assert world.balance() == 3 * D("564.00")


class TestAReadingBelowTheEstimate:
    def test_the_over_estimate_comes_back_as_a_credit(self, world) -> None:
        world.close_ok(P1)
        world.at(P2, 2)
        assert world.submit(P2, "1310", "600").status_code == 201
        world.close_ok(P2)

        assert world.billed(P2) == row(
            "1310", "600", "resident", "-20", "-32", "-169.20"
        )
        # 110 day + 20 night kWh really used in two months.
        assert world.balance() == D("564.00")

    def test_below_the_last_real_reading_too_once_the_admin_has_looked(
        self, world
    ) -> None:
        """1150 is 50 under the last real value: the whole difference comes back,
        because the next month is measured from 1150."""
        world.close_ok(P1)
        world.at(P2, 2)
        assert world.submit(P2, "1150", "580").status_code == 201
        world.at(P2, 10)
        assert world.close(P2).json()["detail"] == "periodHasUnreviewedReadings"
        world.close_ok(P2, acknowledge=True)

        assert world.billed(P2) == row(
            "1150", "580", "resident", "-180", "-52", "-968.20"
        )
        assert world.balance() == D("-235.00")

        world.at(P3, 2)
        world.submit(P3, "1300", "620")
        world.close_ok(P3)
        assert world.balance() == D("564.00")  # 1200 -> 1300 and 580 -> 620


class TestAReadingBelowTheLastRealOne:
    def test_the_difference_is_credited_so_no_kwh_is_billed_twice(self, world) -> None:
        world.at(P1, 2)
        assert world.submit(P1, "1150", "560").status_code == 201
        world.at(P1, 10)
        assert world.close(P1).json()["detail"] == "periodHasUnreviewedReadings"
        world.close_ok(P1, acknowledge=True)
        assert world.billed(P1) == row(
            "1150", "560", "resident", "-50", "-20", "-282.00"
        )
        assert world.balance() == D("-282.00")

        world.at(P2, 2)
        world.submit(P2, "1300", "620")
        world.close_ok(P2)

        assert world.billed(P2) == row("1300", "620", "resident", "150", "60", "846.00")
        assert world.balance() == D("564.00")

    def test_the_estimate_averages_the_credited_month_too(self, world) -> None:
        world.at(P1, 2)
        world.submit(P1, "1150", "580")
        world.close_ok(P1, acknowledge=True)
        world.close_ok(P2)

        # Day (100 + 100 - 50) / 3 x 1.30, night (40 + 40 + 0) / 3 x 1.30.
        assert world.billed(P2) == row(
            "1215", "614.67", "estimate", "65", "34.67", "386.97"
        )

    def test_a_restatement_of_the_earlier_month_bills_the_same_total(
        self, world
    ) -> None:
        world.at(P1, 2)
        world.submit(P1, "1300", "620")
        world.close_ok(P1)
        world.at(P2, 2)
        world.submit(P2, "1280", "620")
        world.close_ok(P2, acknowledge=True)
        assert world.balance() == D("470.00")  # 1200 -> 1280, 580 -> 620

        assert world.restate(P1, "1250", "600").status_code == 200

        assert world.adjustments() == [(P1, D("-282.00")), (P2, D("282.00"))]
        assert world.balance() == D("470.00")


class TestNothingToEstimateFrom:
    def test_a_plot_without_history_is_not_billed_and_starts_at_its_first_reading(
        self, client, session: Session
    ) -> None:
        world = World(client, session, history=False)
        world.close_ok(P1)
        assert world.balance() == D("0.00")

        world.at(P2, 2)
        world.submit(P2, "5000", "2000")
        world.close_ok(P2)
        assert world.billed(P2) == row("5000", "2000", "resident", "0", "0", "0.00")
        world.at(P3, 2)
        world.submit(P3, "5100", "2040")
        world.close_ok(P3)

        assert world.billed(P3) == row(
            "5100", "2040", "resident", "100", "40", "564.00"
        )
        assert world.balance() == D("564.00")

    def test_an_estimate_under_50_uah_is_deferred_not_lost(
        self, client, session: Session
    ) -> None:
        world = World(client, session, history=False)
        # 8 day kWh a month: 8 x 1.30 x 4.70 = 48.88 UAH.
        world.history("100", "0", "108", "0", "116", "0")
        world.close_ok(P1)
        assert world.billed(P1) == row("116", "0", "estimate", "0", "0", "0.00")
        assert world.balance() == D("0.00")

        world.at(P2, 2)
        world.submit(P2, "132", "0")
        world.close_ok(P2)

        assert world.billed(P2) == row("132", "0", "resident", "16", "0", "75.20")
        assert world.balance() == D("75.20")

    def test_zero_usage_reported_is_not_replaced_by_an_estimate(self, world) -> None:
        world.at(P1, 2)
        world.submit(P1, "1200", "580")
        world.close_ok(P1)

        assert world.billed(P1) == row("1200", "580", "resident", "0", "0", "0.00")
        assert world.balance() == D("0.00")


class TestAChangeDuringTheGap:
    def test_a_new_tariff_prices_the_true_up_at_the_month_it_is_read(
        self, world
    ) -> None:
        world.close_ok(P1)
        make_electricity_rate(
            world.session,
            day_rate_uah="5.00",
            night_rate_uah="2.50",
            effective_from=P2,
        )
        world.at(P2, 2)
        world.submit(P2, "1400", "660")
        world.close_ok(P2)

        assert world.billed(P1) == ESTIMATED
        # 70 x 5.00 + 28 x 2.50: every kWh once, the deferred part at the new rate.
        assert world.billed(P2) == row("1400", "660", "resident", "70", "28", "420.00")
        assert world.balance() == D("1153.20")

    def _replace_meter(self, world: World, period: str) -> None:
        """The old meter stopped at 1250/600, the new one started at 0/0."""
        response = world.as_admin().post(
            f"/admin/households/{world.plot.id}/meter-change",
            json={
                "period": period,
                "old_final_day": "1250",
                "old_final_night": "600",
                "new_start_day": "0",
                "new_start_night": "0",
                "reason": "replaced by the utility",
            },
        )
        assert response.status_code == 201, response.text

    def test_a_meter_replaced_in_the_skipped_month(self, world) -> None:
        world.at(P1, 2)
        self._replace_meter(world, P1)
        world.close_ok(P1)

        # The estimate is still 130/52; 50/20 of it was on the old meter, so the
        # new one virtually stands at 80/32.
        assert world.billed(P1) == row("80", "32", "estimate", "130", "52", "733.20")
        assert world.balance() == D("733.20")

        world.at(P2, 2)
        assert world.submit(P2, "150", "60").status_code == 201
        world.close_ok(P2)

        assert world.billed(P2) == row("150", "60", "resident", "70", "28", "394.80")
        assert world.balance() == 2 * D("564.00")

    def test_a_reading_below_the_estimate_on_the_new_meter(self, world) -> None:
        """60/25 is far below the old meter's last value, but nothing is wrong."""
        world.at(P1, 2)
        self._replace_meter(world, P1)
        world.close_ok(P1)
        world.at(P2, 2)
        response = world.submit(P2, "60", "25")
        assert response.status_code == 201
        world.close_ok(P2)

        assert world.billed(P2) == row("60", "25", "resident", "-20", "-7", "-110.45")
        # 50/20 on the old meter + 60/25 on the new one.
        assert world.balance() == D("622.75")

    def test_a_value_below_the_new_meters_start_is_flagged(self, world) -> None:
        world.at(P1, 2)
        response = world.as_admin().post(
            f"/admin/households/{world.plot.id}/meter-change",
            json={
                "period": P1,
                "old_final_day": "1250",
                "old_final_night": "600",
                "new_start_day": "70",
                "new_start_night": "0",
                "reason": "replaced by the utility",
            },
        )
        assert response.status_code == 201
        assert world.submit(P1, "7", "20").status_code == 201

        world.at(P1, 10)
        assert world.close(P1).json()["detail"] == "periodHasUnreviewedReadings"

    def test_a_meter_replaced_in_the_month_after_the_skipped_one(self, world) -> None:
        world.close_ok(P1)
        world.at(P2, 2)
        self._replace_meter(world, P2)
        world.submit(P2, "150", "60")
        world.close_ok(P2)

        # (1250 - 1330) + 150, (600 - 632) + 60.
        assert world.billed(P2) == row("150", "60", "resident", "70", "28", "394.80")
        assert world.balance() == 2 * D("564.00")

    def test_a_meter_replaced_in_the_second_skipped_month(self, world) -> None:
        world.close_ok(P1)
        world.at(P2, 2)
        self._replace_meter(world, P2)
        world.close_ok(P2)
        # Second miss in a row bills nothing: the 80/32 estimated beyond the old
        # meter's end moves onto the new one.
        assert world.billed(P2) == row("80", "32", "estimate", "0", "0", "0.00")

        world.at(P3, 2)
        world.submit(P3, "250", "100")
        world.close_ok(P3)

        assert world.billed(P3) == row("250", "100", "resident", "170", "68", "958.80")
        assert world.balance() == 3 * D("564.00")

    def test_a_meter_change_and_a_restated_month_agree(self, world) -> None:
        world.at(P1, 2)
        self._replace_meter(world, P1)
        world.close_ok(P1)
        world.at(P2, 2)
        world.submit(P2, "60", "25")
        world.close_ok(P2)

        # The real P1 value on the new meter was 45/20.
        assert world.restate(P1, "45", "20").status_code == 200

        assert world.balance() == D("622.75")


class TestANewOwnerDuringTheGap:
    def test_a_handover_in_the_window_is_the_missing_reading(self, world) -> None:
        world.at(P1, 3)
        buyer = make_user(world.session, first_name="Taras")
        assert world.hand_over(buyer, "1300", "620").status_code == 200
        world.close_ok(P1)

        assert world.billed(P1) == row("1300", "620", "admin", "100", "40", "564.00")
        assert world.owed_by(world.owner) == D("564.00")

        world.at(P2, 2)
        world.owner = buyer
        assert world.submit(P2, "1400", "660").status_code == 201
        world.close_ok(P2)
        assert world.owed_by(buyer) == D("564.00")

    def test_a_later_handover_leaves_the_true_up_to_the_new_owner(self, world) -> None:
        """Every kWh is billed once, but the estimate is settled by whoever
        reports next: the handover values are kept on record, not billed."""
        seller, buyer = world.owner, make_user(world.session, first_name="Taras")
        world.close_ok(P1)
        world.at(P1, 15)
        assert world.hand_over(buyer, "1350", "640").status_code == 200

        world.at(P2, 2)
        world.owner = buyer
        assert world.submit(P2, "1400", "660").status_code == 201
        world.close_ok(P2)

        assert world.billed(P2) == row("1400", "660", "resident", "70", "28", "394.80")
        assert world.owed_by(seller) == D("733.20")
        assert world.owed_by(buyer) == D("394.80")


class TestTogetherWithMoney:
    @pytest.mark.parametrize(
        ("paid", "after_p1", "after_p2"),
        [
            pytest.param(None, "733.20", "1128.00", id="debt"),
            pytest.param("1000.00", "-266.80", "128.00", id="overpaid"),
            pytest.param("733.20", "0.00", "394.80", id="paid exactly"),
        ],
    )
    def test_a_skipped_month_then_a_reading(
        self, world, paid, after_p1, after_p2
    ) -> None:
        world.close_ok(P1)
        if paid:
            world.pay(paid, "2026-04-09")
        assert world.balance() == D(after_p1)

        world.at(P2, 2)
        world.submit(P2, "1400", "660")
        world.close_ok(P2)

        assert world.balance() == D(after_p2)

    def test_a_credit_larger_than_the_month_leaves_the_plot_overpaid(
        self, world
    ) -> None:
        world.close_ok(P1)
        world.pay("733.20", "2026-04-09")
        world.at(P2, 2)
        world.submit(P2, "1210", "584")
        world.close_ok(P2)

        # Really used 10/4 in two months: 47.00 + 9.40.
        assert world.billed(P2)[-1] == D("-676.80")
        assert world.balance() == D("-676.80")
