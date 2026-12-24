"""scripts/reconcile_sheet.py: what counts as equal, and that it only reads."""

import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlmodel import Session, select

from app.api.billing.payments import get_balance
from app.db.engine import engine as real_engine
from app.db.models import (
    BalanceCutover,
    BillingPeriod,
    ChargeAdjustment,
    HouseholdCharge,
    MeterReading,
    OpeningBalanceCorrection,
    Payment,
    PeriodRestatement,
)
from scripts import reconcile_sheet
from scripts.import_meter_history import ImportValidationError
from scripts.reconcile_sheet import (
    Figures,
    Month,
    compare,
    load_accepted,
    parse_month,
    parse_tab,
    reconcile,
)
from tests.factories import make_household, make_meter_reading, make_user

D = Decimal


def figures(day="100", night="50", charge="0", paid="0", balance="0") -> Figures:
    return Figures(
        day=D(day),
        night=D(night),
        charge=None if charge is None else D(charge),
        paid=D(paid),
        balance=D(balance),
    )


def kinds(report) -> list[tuple[str, str, str]]:
    return [(d.period, d.field, d.kind) for d in report.differences]


def one_month(sheet: Figures, app: Figures, *, start=("0", "0"), accepted=None):
    return compare(
        start=({"1": D(start[0])}, {"1": D(start[1])}),
        months=[("2026-04", {"1": sheet}, {"1": app})],
        accepted=accepted or {},
    )


class TestCompare:
    def test_equal_figures_give_no_differences(self) -> None:
        row = figures(charge="564.00", paid="500", balance="-64")
        assert one_month(row, row).differences == []

    def test_a_charge_may_differ_only_by_its_own_rounding(self) -> None:
        sheet = figures(charge="733.205", balance="-733.205")
        rounded = figures(charge="733.21", balance="-733.21")
        wrong = figures(charge="733.20", balance="-733.20")

        assert kinds(one_month(sheet, rounded)) == [
            ("2026-04", "charge", "rounding"),
            ("2026-04", "balance", "carried"),
        ]
        assert ("2026-04", "charge", "unexplained") in kinds(one_month(sheet, wrong))

    def test_a_one_kopiyka_error_is_not_rounding(self) -> None:
        report = one_month(figures(charge="564.00"), figures(charge="564.01"))
        assert ("2026-04", "charge", "unexplained") in kinds(report)

    def test_a_balance_off_on_its_own_is_unexplained(self) -> None:
        report = one_month(figures(balance="-64"), figures(balance="-64.01"))
        assert kinds(report) == [("2026-04", "balance", "unexplained")]

    def test_a_balance_that_agrees_despite_a_listed_difference_is_unexplained(
        self,
    ) -> None:
        report = one_month(
            figures(charge="100", balance="-100"), figures(charge="90", balance="-100")
        )
        assert [d.field for d in report.unexplained] == ["charge", "balance"]

    def test_the_start_balance_is_compared_and_carried(self) -> None:
        rounded = one_month(
            figures(balance="10.125"),
            figures(balance="10.13"),
            start=("10.125", "10.13"),
        )
        wrong = one_month(
            figures(balance="10"), figures(balance="9"), start=("10", "9")
        )

        assert kinds(rounded) == [
            ("start", "balance", "rounding"),
            ("2026-04", "balance", "carried"),
        ]
        assert [(d.period, d.field) for d in wrong.unexplained] == [
            ("start", "balance")
        ]

    def test_an_accepted_difference_must_match_to_the_kopiyka_and_is_carried(
        self,
    ) -> None:
        months = [
            (
                "2026-04",
                {"1": figures(paid="100", balance="100")},
                {"1": figures(paid="60", balance="60")},
            ),
            (
                "2026-05",
                {"1": figures(paid="0", balance="100")},
                {"1": figures(paid="0", balance="60")},
            ),
        ]
        start = ({"1": D(0)}, {"1": D(0)})

        agreed = compare(
            start=start,
            months=months,
            accepted={("2026-04", "1", "paid"): (D("-40"), "typed twice")},
        )
        other = compare(
            start=start,
            months=months,
            accepted={("2026-04", "1", "paid"): (D("-39.99"), "typed twice")},
        )

        assert kinds(agreed) == [
            ("2026-04", "paid", "accepted"),
            ("2026-04", "balance", "carried"),
            ("2026-05", "balance", "carried"),
        ]
        assert agreed.unexplained == []
        assert [d.field for d in other.unexplained] == ["paid"]

    def test_a_household_the_app_did_not_bill_is_unexplained(self) -> None:
        report = one_month(figures(charge="0"), figures(charge=None))
        assert [(d.field, d.amount) for d in report.unexplained] == [("charge", None)]

    def test_households_billed_as_one_must_match_in_total(self) -> None:
        sheet = {
            "1": figures(charge="150", balance="-150"),
            "2": figures(charge="0", balance="0"),
        }
        app = {
            "1": figures(charge="100", balance="-100"),
            "2": figures(charge="50", balance="-50"),
        }
        short = {**app, "2": figures(charge="49", balance="-49")}

        def run(rows):
            return compare(
                start=({}, {}),
                months=[("2026-04", sheet, rows)],
                accepted={},
                together=[("1", "2")],
            )

        assert run(app).unexplained == []
        assert [(d.csv_ids, d.field) for d in run(short).unexplained] == [
            (("1", "2"), "charge")
        ]


class TestParseTab:
    HEADER = "№,Назва,День показник,Ніч показник,День,Ніч,Сума\n"

    def _tab(self, tmp_path, body: str) -> str:
        path = tmp_path / "tab.csv"
        path.write_text(self.HEADER + body, encoding="utf-8")
        return str(path)

    def test_reads_the_sheet_columns_and_the_virtual_reading_of_a_skipped_month(
        self, tmp_path
    ) -> None:
        rows = parse_tab(
            self._tab(
                tmp_path,
                "71,Сума лічильник,9,9,9,9,9,9,9,9\n"
                '1,Plot A,1300,620,100,40,564,564,"500,5",-63.500000000001\n'
                "2,Plot B,1200,580,0,0,0,733.205,,-733.205,,,130,52,,1330,632\n"
                "3,,1,1\n",
            )
        )

        assert rows == {
            "1": figures("1300", "620", "564", "500.5", "-63.5"),
            "2": figures("1330", "632", "733.205", "0", "-733.205"),
        }

    def test_a_repeated_id_is_refused(self, tmp_path) -> None:
        path = self._tab(tmp_path, "1,Plot A,1,1\n1,Plot A again,1,1\n")
        with pytest.raises(ImportValidationError):
            parse_tab(path)

    def test_an_accepted_difference_needs_a_reason(self, tmp_path) -> None:
        path = tmp_path / "accepted.csv"
        path.write_text(
            "period,csv_id,field,difference,reason\n2026-04,1,paid,-40,\n",
            encoding="utf-8",
        )
        with pytest.raises(ImportValidationError):
            load_accepted(str(path))

    def test_month_argument(self) -> None:
        assert parse_month("2026-04:2026-05-14:/tmp/a:b.csv") == Month(
            "2026-04", date(2026, 5, 14), "/tmp/a:b.csv"
        )


START = "1,Plot A,1200,580,0,0,0,0,0,-100.125\n"
APRIL = "1,Plot A,1300,620,100,40,564,564,600,-64.125\n"
# Billed 564 and 94 taken back from April; 9 moved here from another plot.
MAY = "1,Plot A,1400,660,100,40,564,470,0,-543.125\n"


@pytest.fixture
def ledger(session: Session, tmp_path):
    """A plot settled on 15 April and billed for April and May."""
    settled = datetime(2026, 5, 1, tzinfo=timezone.utc)
    owner = make_user(session)
    plot = make_household(session, user_id=owner.id)
    session.add(
        BalanceCutover(
            household_id=plot.id,
            owner_user_id=owner.id,
            amount_uah=D("100.13"),
            as_of=date(2026, 4, 15),
            created_at=settled,
        )
    )
    for period in ("2026-03", "2026-04", "2026-05"):
        session.add(BillingPeriod(period=period, status="closed"))
    session.flush()

    def charge(period, day, night, total):
        reading = make_meter_reading(
            session,
            household_id=plot.id,
            period=period,
            day_meter_value=day,
            night_meter_value=night,
        )
        session.add(
            HouseholdCharge(
                period=period,
                household_id=plot.id,
                owner_user_id=owner.id,
                reading_id=reading.id,
                day_usage_kwh=D("100"),
                night_usage_kwh=D("40"),
                tariff_uah=D(total),
                total_uah=D(total),
            )
        )

    def pay(amount, paid_on, **extra):
        session.add(
            Payment(
                household_id=plot.id,
                owner_user_id=owner.id,
                amount_uah=D(amount),
                paid_on=paid_on,
                method="transfer",
                **extra,
            )
        )

    charge("2026-03", "1200", "580", "999.00")  # inside the start balance
    charge("2026-04", "1300", "620", "564.00")
    charge("2026-05", "1400", "660", "564.00")
    pay("777.00", date(2026, 4, 15))  # inside the start balance
    pay("600.00", date(2026, 5, 14))
    pay("50.00", date(2026, 5, 14), voided_at=settled)
    restatement = PeriodRestatement(period="2026-04", reason="typo", inputs={})
    session.add(restatement)
    session.flush()
    session.add(
        ChargeAdjustment(
            household_id=plot.id,
            owner_user_id=owner.id,
            applies_to_period="2026-04",
            posted_in_period="2026-05",
            amount_uah=D("-94.00"),
            reason_code="readingCorrection",
            reason="typo",
            restatement_id=restatement.id,
        )
    )
    session.add(
        OpeningBalanceCorrection(
            household_id=plot.id,
            owner_user_id=owner.id,
            amount_uah=D("9.00"),
            reason="moved",
            created_at=settled + timedelta(days=30),
        )
    )
    session.flush()

    paths = {}
    for name, body in (("start", START), ("april", APRIL), ("may", MAY)):
        paths[name] = tmp_path / f"{name}.csv"
        paths[name].write_text(body + "999,Neighbours,1,1\n", encoding="utf-8")

    def run():
        return reconcile(
            session,
            mapping={"1": plot.id},
            start_path=str(paths["start"]),
            months=[
                Month("2026-04", date(2026, 5, 14), str(paths["april"])),
                Month("2026-05", date(2026, 6, 14), str(paths["may"])),
            ],
            accepted={},
        )

    return plot, run


class TestReconcile:
    def test_every_part_of_the_balance_lands_in_its_tab(self, session, ledger) -> None:
        plot, run = ledger

        report, unmapped = run()

        assert unmapped == ["999"]
        assert report.unexplained == []
        # Only the start balance's half kopiyka is left.
        assert {d.amount for d in report.differences} == {D("-0.005")}
        # The last tab is what the app itself shows as owed.
        balance = get_balance(session=session, household_id=plot.id).balance_uah
        assert balance == D("543.13")
        assert report.differences[-1].app == -balance

    def test_a_payment_booked_on_another_day_moves_between_tabs(
        self, session, ledger
    ) -> None:
        plot, run = ledger
        payment = session.exec(
            select(Payment).where(Payment.amount_uah == D("600.00"))
        ).one()
        payment.paid_on = date(2026, 5, 15)
        session.add(payment)
        session.flush()

        report, _ = run()

        assert [(d.period, d.field) for d in report.unexplained] == [
            ("2026-04", "paid"),
            ("2026-05", "paid"),
        ]


class TestMain:
    @pytest.mark.usefixtures("engine")
    def test_it_only_reads_and_fails_on_an_unexplained_difference(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        with Session(real_engine) as db:
            household = make_household(db, name="Plot A")
            db.commit()
            household_id = household.id
        mapping = tmp_path / "mapping.csv"
        mapping.write_text(f"csv_id,household_id\n1,{household_id}\n", encoding="utf-8")
        for name, body in (("start", START), ("april", APRIL)):
            (tmp_path / f"{name}.csv").write_text(body, encoding="utf-8")
        modes: list[str] = []
        real = reconcile_sheet.reconcile

        def spy(session, **kwargs):
            modes.append(
                session.exec(text("SHOW transaction_read_only")).scalar_one()  # type: ignore[call-overload]
            )
            return real(session, **kwargs)

        monkeypatch.setattr(reconcile_sheet, "reconcile", spy)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "reconcile_sheet.py",
                "--mapping",
                str(mapping),
                "--start",
                str(tmp_path / "start.csv"),
                "--month",
                f"2026-04:2026-05-14:{tmp_path / 'april.csv'}",
            ],
        )
        try:
            assert reconcile_sheet.main() == 1
        finally:
            with Session(real_engine) as db:
                db.delete(db.get(type(household), household_id))
                db.commit()

        output = capsys.readouterr().out
        assert modes == ["on"]
        assert "missing in the app" in output
        assert "Plot A" not in output

    def test_readings_are_compared_too(self, session, ledger) -> None:
        plot, run = ledger
        reading = session.exec(
            select(MeterReading).where(
                MeterReading.household_id == plot.id,
                MeterReading.period == "2026-05",
            )
        ).one()
        reading.night_meter_value = D("661")
        session.add(reading)
        session.flush()

        report, _ = run()

        assert [(d.period, d.field, d.amount) for d in report.unexplained] == [
            ("2026-05", "night", D("1"))
        ]
