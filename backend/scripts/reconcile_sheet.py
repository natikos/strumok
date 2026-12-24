"""Compare the app's readings, charges, payments and balances with the spreadsheet.

Usage:
    cd backend
    uv run python scripts/reconcile_sheet.py --mapping <mapping.csv> \\
        --start <tab.csv> --month 2026-04:2026-05-14:<tab.csv> [--month ...] \\
        [--together 10,68] [--accepted <accepted.csv>] [--verbose]

Read-only: it opens a READ ONLY transaction and only prints. It exits 1 while any
difference is unexplained.

Every CSV is one month tab exported with the sheet's own columns (A id, B name,
C/D reading, G billed, H billed or average, I paid, J balance, P/Q virtual
reading). `--start` is the tab whose balance the app started from. Each
`--month` names the billed period, the last bank day the tab counts, and the
file; give them in order, because the balance is carried from tab to tab.
`--mapping` is the csv_id,household_id file the import scripts use; rows
without an entry are listed and skipped.

What is compared for each household and month:

- the reading: C/D, or P/Q for a month nobody reported;
- the charge: H against the period's charge plus corrections posted in it;
- the payments: I against payments dated in the tab's bank days;
- the balance: J against the start balance, corrections, charges and payments
  up to that tab.

The sheet keeps fractions of a kopiyka and the app rounds each charge, so a
charge may differ by exactly that rounding. A balance may differ only by the sum
of the charge and payment differences already listed for that household, so each
cause is reported once. Anything else needs a line in `--accepted` (period,csv_id,field,difference,reason) with
the exact amount, or it is an unexplained difference.

`--together` compares households the sheet bills as one: their figures must
match in total, and each one's own difference is shown.
"""

import argparse
import csv
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from app.core.domain import money
from app.core.domain.billing import KYIV_TZ
from app.db.engine import engine
from app.db.models import (
    BalanceCutover,
    ChargeAdjustment,
    HouseholdCharge,
    MeterReading,
    OpeningBalance,
    OpeningBalanceCorrection,
    Payment,
)
from sqlalchemy import text
from sqlmodel import Session, col, select

from scripts.import_meter_history import (
    HEADER_MARKER,
    TOTAL_ROW_MARKER,
    ImportValidationError,
    load_mapping,
    parse_decimal,
)

ZERO = Decimal("0")
FIELDS = ("day", "night", "charge", "paid", "balance")
# Column positions in a tab, from the id column.
COLUMNS = {
    "day": 2,
    "night": 3,
    "billed": 6,
    "charge": 7,
    "paid": 8,
    "balance": 9,
    "virtual_day": 15,
    "virtual_night": 16,
}


@dataclass(frozen=True)
class Figures:
    """One household in one month. `None` means the app has no such record."""

    day: Decimal | None
    night: Decimal | None
    charge: Decimal | None
    paid: Decimal
    # The sheet's sign: negative = owes.
    balance: Decimal


@dataclass(frozen=True)
class Month:
    period: str
    paid_through: date
    path: str


@dataclass(frozen=True)
class Difference:
    period: str
    csv_ids: tuple[str, ...]
    field: str
    sheet: Decimal
    app: Decimal | None
    # 'rounding' | 'accepted' | 'carried' | 'together' | 'unexplained'
    kind: str
    reason: str = ""

    @property
    def amount(self) -> Decimal | None:
        return None if self.app is None else self.app - self.sheet


@dataclass
class Report:
    differences: list[Difference] = field(default_factory=list)
    # period -> households compared
    compared: dict[str, int] = field(default_factory=dict)

    @property
    def unexplained(self) -> list[Difference]:
        return [d for d in self.differences if d.kind == "unexplained"]


# (period, csv_id, field) -> (difference, reason)
Accepted = dict[tuple[str, str, str], tuple[Decimal, str]]


def _exact(value: Decimal) -> Decimal:
    """Drops binary-float noise from an exported cell (2524.135000000005)."""
    return value.quantize(Decimal("0.000001")).normalize() + ZERO


def parse_tab(path: str) -> dict[str, Figures]:
    """csv_id -> the sheet's figures. Rows without an id or a name, and totals,
    are skipped; a repeated id is an error."""
    rows: dict[str, Figures] = {}
    with open(path, encoding="utf-8", newline="") as handle:
        for row_num, row in enumerate(csv.reader(handle), start=1):
            if len(row) < 2 or not row[0].strip().isdigit() or not row[1].strip():
                continue
            if TOTAL_ROW_MARKER in row[1].lower() or HEADER_MARKER in row[1].lower():
                continue
            csv_id = row[0].strip()
            if csv_id in rows:
                raise ImportValidationError(row_num, "id", csv_id)
            cell = {
                name: _exact(
                    parse_decimal(
                        row[idx] if idx < len(row) else "",
                        row_num=row_num,
                        column=name,
                    )
                )
                for name, idx in COLUMNS.items()
            }
            estimated = cell["billed"] == 0 and cell["charge"] != 0
            rows[csv_id] = Figures(
                day=cell["virtual_day"] if estimated else cell["day"],
                night=cell["virtual_night"] if estimated else cell["night"],
                charge=cell["charge"],
                paid=cell["paid"],
                balance=cell["balance"],
            )
    return rows


def load_accepted(path: str) -> Accepted:
    accepted: Accepted = {}
    with open(path, encoding="utf-8", newline="") as handle:
        for row_num, row in enumerate(csv.DictReader(handle), start=2):
            if row["field"] not in FIELDS or not (row.get("reason") or "").strip():
                raise ImportValidationError(row_num, "field/reason", str(row))
            key = (row["period"], row["csv_id"], row["field"])
            accepted[key] = (
                parse_decimal(row["difference"], row_num=row_num, column="difference"),
                row["reason"].strip(),
            )
    return accepted


def _sum(figures: Iterable[Figures]) -> Figures:
    items = list(figures)

    def total(name: str) -> Decimal | None:
        values = [getattr(item, name) for item in items]
        return None if None in values else sum(values, ZERO)

    return Figures(**{name: total(name) for name in FIELDS})  # type: ignore[arg-type]


def compare(
    *,
    start: tuple[dict[str, Decimal], dict[str, Decimal]],
    months: Sequence[tuple[str, dict[str, Figures], dict[str, Figures]]],
    accepted: Accepted,
    together: Sequence[tuple[str, ...]] = (),
) -> Report:
    """Pure. `start` is (sheet, app) balances by csv_id before the first month;
    `months` are (period, sheet rows, app rows) in order."""
    report = Report()
    grouped = {csv_id for group in together for csv_id in group}
    # What the balance may differ by: the differences already listed.
    carried: dict[tuple[str, ...], Decimal] = defaultdict(lambda: ZERO)
    known = set(start[0])

    def begin(ids: tuple[str, ...]) -> None:
        sheet = sum((start[0].get(i, ZERO) for i in ids), ZERO)
        app = sum((start[1].get(i, ZERO) for i in ids), ZERO)
        difference = app - sheet
        if difference == 0:
            return
        # Every household's start balance was rounded once.
        rounded = sum((money(start[0].get(i, ZERO)) for i in ids), ZERO)
        kind = "rounding" if app == rounded else "unexplained"
        carried[ids] = difference
        report.differences.append(Difference("start", ids, "balance", sheet, app, kind))

    def check(
        period: str, ids: tuple[str, ...], sheet: Figures, app: Figures | None
    ) -> None:
        for name in FIELDS:
            expected = getattr(sheet, name)
            actual = getattr(app, name) if app is not None else None
            if actual == expected:
                if name == "balance" and carried[ids] != 0:
                    # The app agrees although it shouldn't: something that isn't
                    # listed cancels the listed differences out.
                    report.differences.append(
                        Difference(period, ids, name, expected, actual, "unexplained")
                    )
                continue
            kind, reason = "unexplained", ""
            difference = actual - expected if actual is not None else None
            agreed = [accepted.get((period, i, name)) for i in ids]
            agreed_total = sum((a[0] for a in agreed if a), ZERO)
            if name == "balance":
                if difference == carried[ids]:
                    kind = "carried"
            elif any(agreed) and difference == agreed_total:
                kind = "accepted"
                reason = "; ".join(a[1] for a in agreed if a)
            elif name == "charge" and actual == money(expected):
                kind = "rounding"
            if (
                kind == "unexplained"
                and name in ("charge", "paid")
                and len(ids) == 1
                and ids[0] in grouped
            ):
                # Settled by the group's own line.
                kind = "together"
            if difference is not None:
                if name == "charge":
                    carried[ids] -= difference
                elif name == "paid":
                    carried[ids] += difference
            report.differences.append(
                Difference(period, ids, name, expected, actual, kind, reason)
            )

    singles = sorted(known | {i for _, sheet, _ in months for i in sheet}, key=int)
    for csv_id in singles:
        begin((csv_id,))
    for group in together:
        begin(group)
    for period, sheet_rows, app_rows in months:
        report.compared[period] = len(sheet_rows)
        for csv_id in sorted(sheet_rows, key=int):
            check(period, (csv_id,), sheet_rows[csv_id], app_rows.get(csv_id))
        for group in together:
            present = [i for i in group if i in sheet_rows]
            missing = [i for i in present if i not in app_rows]
            check(
                period,
                group,
                _sum(sheet_rows[i] for i in present),
                None if missing else _sum(app_rows[i] for i in present),
            )
    return report


class AppLedger:
    """The app's side, read from the tables the balance is built from."""

    def __init__(self, session: Session, household_ids: Iterable[int]) -> None:
        ids = list(household_ids)

        def rows(model):  # type: ignore[no-untyped-def]
            return session.exec(
                select(model).where(col(model.household_id).in_(ids))
            ).all()

        self.openings = {o.household_id: o for o in rows(OpeningBalance)}
        self.cutovers: dict[int, BalanceCutover] = {}
        for cutover in sorted(rows(BalanceCutover), key=lambda c: (c.as_of, c.id)):
            self.cutovers[cutover.household_id] = cutover
        self.corrections = rows(OpeningBalanceCorrection)
        self.charges = {(c.household_id, c.period): c for c in rows(HouseholdCharge)}
        self.adjustments = rows(ChargeAdjustment)
        self.payments = [p for p in rows(Payment) if p.voided_at is None]
        self.readings = {(r.household_id, r.period): r for r in rows(MeterReading)}

    def start(self, household_id: int) -> tuple[Decimal, date | None]:
        """What the household owed at the start, and the day it was struck."""
        row = self.cutovers.get(household_id) or self.openings.get(household_id)
        return (row.amount_uah, row.as_of) if row else (ZERO, None)

    def _corrections(self, household_id: int, through: date) -> Decimal:
        cutover = self.cutovers.get(household_id)
        end = datetime.combine(through + timedelta(days=1), time(), KYIV_TZ)
        return sum(
            (
                c.amount_uah
                for c in self.corrections
                if c.household_id == household_id
                and c.created_at.replace(tzinfo=timezone.utc) < end
                and (cutover is None or c.created_at > cutover.created_at)
            ),
            ZERO,
        )

    def figures(
        self, household_id: int, *, periods: Sequence[str], after: date, through: date
    ) -> Figures:
        """`periods` are the compared periods up to and including this tab's;
        payments of the tab are dated in (`after`, `through`]."""
        period = periods[-1]
        owed, since = self.start(household_id)
        reading = self.readings.get((household_id, period))

        def billed(in_period: str) -> Decimal | None:
            charge = self.charges.get((household_id, in_period))
            if charge is None:
                return None
            return charge.total_uah + sum(
                (
                    a.amount_uah
                    for a in self.adjustments
                    if a.household_id == household_id
                    and a.posted_in_period == in_period
                ),
                ZERO,
            )

        def paid(first: date | None) -> Decimal:
            return sum(
                (
                    p.amount_uah
                    for p in self.payments
                    if p.household_id == household_id
                    and p.paid_on <= through
                    and (since is None or p.paid_on > since)
                    and (first is None or p.paid_on > first)
                ),
                ZERO,
            )

        balance = (
            paid(None)
            - owed
            - self._corrections(household_id, through)
            - sum((billed(p) or ZERO for p in periods), ZERO)
        )
        return Figures(
            day=reading.day_meter_value if reading else None,
            night=reading.night_meter_value if reading else None,
            charge=billed(period),
            paid=paid(after),
            balance=balance,
        )


def parse_month(raw: str) -> Month:
    period, through, path = raw.split(":", 2)
    return Month(period=period, paid_through=date.fromisoformat(through), path=path)


def print_report(report: Report, *, verbose: bool) -> None:
    for period, count in report.compared.items():
        found = [d for d in report.differences if d.period == period]
        kinds = defaultdict(int)
        for difference in found:
            kinds[difference.kind] += 1
        summary = ", ".join(f"{kind} {n}" for kind, n in sorted(kinds.items()))
        print(
            f"{period}: {count} households x {len(FIELDS)} fields; {summary or 'all equal'}"
        )
    for d in report.differences:
        if not verbose and d.kind in ("rounding", "carried"):
            continue
        amount = "missing in the app" if d.amount is None else f"{d.amount:+f}"
        print(
            f"  [{d.kind}] {d.period} №{'+'.join(d.csv_ids)} {d.field}: "
            f"sheet {d.sheet:f}, app {d.app if d.app is not None else '-'} "
            f"({amount}){' ' + d.reason if d.reason else ''}"
        )
    print(f"\nUnexplained differences: {len(report.unexplained)}")


def reconcile(
    session: Session,
    *,
    mapping: dict[str, int],
    start_path: str,
    months: Sequence[Month],
    accepted: Accepted,
    together: Sequence[tuple[str, ...]] = (),
) -> tuple[Report, list[str]]:
    """Returns the report and the csv_ids that have no mapping entry."""
    start_rows = parse_tab(start_path)
    tabs = [(month, parse_tab(month.path)) for month in months]
    seen = set(start_rows) | {i for _, rows in tabs for i in rows}
    unmapped = sorted(seen - set(mapping), key=int)
    ledger = AppLedger(session, mapping.values())

    start_sheet = {i: r.balance for i, r in start_rows.items() if i in mapping}
    start_app = {i: -ledger.start(mapping[i])[0] for i in seen if i in mapping}
    compared = []
    after = date.min
    for index, (month, rows) in enumerate(tabs):
        periods = [m.period for m in months[: index + 1]]
        sheet_rows = {i: r for i, r in rows.items() if i in mapping}
        compared.append(
            (
                month.period,
                sheet_rows,
                {
                    i: ledger.figures(
                        mapping[i],
                        periods=periods,
                        after=after,
                        through=month.paid_through,
                    )
                    for i in sheet_rows
                },
            )
        )
        after = month.paid_through
    return (
        compare(
            start=(start_sheet, start_app),
            months=compared,
            accepted=accepted,
            together=together,
        ),
        unmapped,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mapping", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--month", action="append", required=True, type=parse_month)
    parser.add_argument("--together", action="append", default=[])
    parser.add_argument("--accepted")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    try:
        with Session(engine) as session:
            session.exec(text("SET TRANSACTION READ ONLY"))  # type: ignore[call-overload]
            report, unmapped = reconcile(
                session,
                mapping=load_mapping(args.mapping),
                start_path=args.start,
                months=args.month,
                accepted=load_accepted(args.accepted) if args.accepted else {},
                together=[tuple(group.split(",")) for group in args.together],
            )
            session.rollback()
    except ImportValidationError as exc:
        print(f"Aborting: {exc}", file=sys.stderr)
        return 2

    if unmapped:
        print(f"Not compared (no mapping entry): {', '.join(unmapped)}")
    print_report(report, verbose=args.verbose)
    return 1 if report.unexplained else 0


if __name__ == "__main__":
    sys.exit(main())
