"""Import a CSV of historical meter readings into the database.

Usage:
    cd backend
    uv run python scripts/import_meter_history.py <csv_path> --mapping <mapping.csv> [--apply]

The current period may be imported; a resident's existing reading is kept and
gets a charge if its values match the sheet.

Without --apply this is a dry run: it prints the match report and would-be
writes, and changes nothing.

The mapping file is the only way a CSV row is matched to a household: a CSV
with a header row `csv_id,household_id`, where `csv_id` is the source
spreadsheet's own first-column number (not a database id) and `household_id`
is the real `Household.id`. Rows with no mapping entry are reported and
skipped. There is deliberately no name matching: two households sharing a
surname must never be silently merged.

Numeric cells parse as `Decimal` (comma separator accepted); a blank cell is 0.
A month nobody reported is recognised by a zero billed amount next to a
non-zero average one: it is imported as an estimate, with the sheet's virtual
reading, average usage and average amount.
If any non-blank cell is malformed the script aborts before writing anything
and lists every bad row and column.
"""

import argparse
import csv
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from app.api.electricity_rates.service import NoRateConfiguredError, get_effective_rate
from app.core.domain import current_billing_period
from app.core.time import utc_now
from app.db.engine import engine
from app.db.models import BillingPeriod, Household, HouseholdCharge, MeterReading
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, select


class ImportValidationError(Exception):
    """A malformed cell was found. Carries enough detail to name the exact
    row and column in the report; raising it aborts the whole import before
    any database write."""

    def __init__(self, row_num: int, column: str, raw_value: str) -> None:
        self.row_num = row_num
        self.column = column
        self.raw_value = raw_value
        super().__init__(
            f"row {row_num}, column {column!r}: invalid value {raw_value!r}"
        )


class CsvValidationError(Exception):
    """Every malformed cell found in the CSV, reported together."""

    def __init__(self, errors: list[ImportValidationError]) -> None:
        self.errors = errors
        super().__init__(f"{len(errors)} invalid cell(s)")


# Spreadsheet summary rows are labelled "Сума" ("total") and must not be imported.
TOTAL_ROW_MARKER = "сума"
HEADER_MARKER = "день показник"
UA_MONTHS = {
    "січень": 1,
    "лютий": 2,
    "березень": 3,
    "квітень": 4,
    "травень": 5,
    "червень": 6,
    "липень": 7,
    "серпень": 8,
    "вересень": 9,
    "жовтень": 10,
    "листопад": 11,
    "грудень": 12,
}
NUMERIC_COLUMNS = (
    "day_meter",
    "night_meter",
    "day_usage",
    "night_usage",
    "amount_charged",
)
# Where a month nobody reported keeps its figures, counted from the name cell:
# the amount (H), the average usage (M, N) and the virtual reading (P, Q) the
# next month is measured from.
ESTIMATE_AMOUNT_CELL = 6
ESTIMATE_CELLS = {
    "day_usage": 11,
    "night_usage": 12,
    "day_meter": 14,
    "night_meter": 15,
}


@dataclass
class ParsedRow:
    row_num: int
    csv_id: str
    household_name: str
    day_meter: Decimal
    night_meter: Decimal
    day_usage: Decimal
    night_usage: Decimal
    amount_charged: Decimal
    is_estimated: bool = False


def parse_decimal(raw: str, *, row_num: int, column: str) -> Decimal:
    """Parse a numeric cell as Decimal, accepting a comma decimal separator.
    A blank cell is 0 (the source sheets leave unused meters empty); any
    other unparseable value raises ImportValidationError rather than being
    zeroed -- silently zeroing garbage is what corrupted historical charges."""
    if not raw.strip():
        return Decimal(0)

    cleaned = raw.strip().replace(" ", "").replace(",", ".")
    try:
        return Decimal(cleaned)
    except InvalidOperation as exc:
        raise ImportValidationError(row_num, column, raw) from exc


def parse_csv(file_path: str) -> list[ParsedRow]:
    """Parse every data row up front and collect every malformed numeric
    cell, so a bad row anywhere in the file blocks the entire import rather
    than writing everything before it. Raises CsvValidationError listing all
    bad cells."""
    rows: list[ParsedRow] = []
    errors: list[ImportValidationError] = []

    with open(file_path, encoding="utf-8", newline="") as meter_file:
        for row_num, row in enumerate(csv.reader(meter_file), start=1):
            if not row or not row[0].strip():
                continue
            if any(HEADER_MARKER in cell.lower() for cell in row):
                continue

            # Some sheets lead with a numeric ID column, some don't.
            has_id = row[0].strip().isdigit()
            offset = 1 if has_id else 0

            def cell(idx: int) -> str:
                return row[offset + idx] if offset + idx < len(row) else ""

            name = cell(0).strip()
            if not name or TOTAL_ROW_MARKER in name.lower():
                continue

            values: dict[str, Decimal] = {}

            def read(column: str, idx: int) -> None:
                try:
                    values[column] = parse_decimal(
                        cell(idx), row_num=row_num, column=column
                    )
                except ImportValidationError as exc:
                    errors.append(exc)

            for idx, column in enumerate(NUMERIC_COLUMNS, start=1):
                read(column, idx)
            is_estimated = False
            if values.get("amount_charged") == 0:
                read("amount_charged", ESTIMATE_AMOUNT_CELL)
                is_estimated = values["amount_charged"] != 0
                if is_estimated:
                    for column, idx in ESTIMATE_CELLS.items():
                        read(column, idx)

            if not errors:
                values["amount_charged"] = values["amount_charged"].quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                rows.append(
                    ParsedRow(
                        row_num=row_num,
                        csv_id=row[0].strip() if has_id else "",
                        household_name=name,
                        is_estimated=is_estimated,
                        **values,
                    )
                )

    if errors:
        raise CsvValidationError(errors)
    return rows


def load_mapping(mapping_path: str) -> dict[str, int]:
    """Load the explicit csv_id -> household_id mapping file. This is the
    only accepted way to match a CSV row to a household."""
    mapping: dict[str, int] = {}

    with open(mapping_path, encoding="utf-8", newline="") as mapping_file:
        reader = csv.DictReader(mapping_file)
        for row_num, row in enumerate(reader, start=2):
            csv_id = (row.get("csv_id") or "").strip()
            household_id_raw = (row.get("household_id") or "").strip()
            if not csv_id or not household_id_raw:
                continue
            try:
                mapping[csv_id] = int(household_id_raw)
            except ValueError as exc:
                raise ImportValidationError(
                    row_num, "household_id", household_id_raw
                ) from exc

    return mapping


def get_valid_household_ids() -> set[int]:
    with Session(engine) as session:
        return set(session.exec(select(Household.id)).all())


def get_period(file_path: str) -> str:
    """Derive "YYYY-MM" from a filename like `Березень26.csv`."""
    # macOS may hand back decomposed Cyrillic (и + combining breve for й).
    stem = unicodedata.normalize("NFC", Path(file_path).stem)
    match = re.fullmatch(r"(\D+?)_?(\d{2})", stem)
    month_num = UA_MONTHS.get(match.group(1).strip().lower()) if match else None
    if match is None or month_num is None:
        raise ValueError(
            f"cannot read period from filename {Path(file_path).name!r}; "
            "expected a Ukrainian month name plus 2-digit year, e.g. Березень26.csv"
        )
    return f"20{match.group(2)}-{month_num:02d}"


def match_rows(
    rows: list[ParsedRow], mapping: dict[str, int], valid_household_ids: set[int]
) -> tuple[list[tuple[ParsedRow, int]], list[ParsedRow]]:
    """Splits rows into (row, household_id) matches and unmatched rows. A row
    with no mapping entry, or whose mapped household_id doesn't exist, is
    unmatched -- never guessed at by name."""
    matched: list[tuple[ParsedRow, int]] = []
    unmatched: list[ParsedRow] = []

    for row in rows:
        household_id = mapping.get(row.csv_id)
        if household_id is not None and household_id in valid_household_ids:
            matched.append((row, household_id))
        else:
            unmatched.append(row)

    return matched, unmatched


def print_match_report(
    matched: list[tuple[ParsedRow, int]], unmatched: list[ParsedRow]
) -> None:
    print("\nMatched rows:")
    for row, household_id in matched:
        print(
            f"  row {row.row_num}: csv_id={row.csv_id!r} ({row.household_name!r}) -> household {household_id}"
        )

    print("\nUnmatched rows (will NOT be written):")
    for row in unmatched:
        print(
            f"  row {row.row_num}: csv_id={row.csv_id!r} ({row.household_name!r}) -- no mapping entry"
        )


def insert_meter_history(
    matched: list[tuple[ParsedRow, int]], period: str
) -> tuple[int, list[tuple[ParsedRow, int]]]:
    """Writes matched rows with ON CONFLICT DO NOTHING -- an existing
    (household_id, period) reading is never overwritten. Each new reading gets
    a ledger charge with the sheet's exact amount, in a closed period, because
    those amounts include manual adjustments and must not be recomputed from
    rates. Returns (inserted_count, conflicts)."""
    if not matched:
        return 0, []

    # A period's reading is due days 1-5 of the following month.
    year, month = (int(part) for part in period.split("-"))
    due_year, due_month = (year, month + 1) if month < 12 else (year + 1, 1)
    submitted_at = datetime(due_year, due_month, 1, tzinfo=timezone.utc)

    values = [
        {
            "household_id": household_id,
            "period": period,
            "day_meter_value": row.day_meter,
            "night_meter_value": row.night_meter,
            "submitted_at": submitted_at,
            "source": "estimate" if row.is_estimated else "resident",
        }
        for row, household_id in matched
    ]

    with Session(engine) as session:
        stmt = (
            insert(MeterReading)
            .values(values)
            .on_conflict_do_nothing(index_elements=["household_id", "period"])
            .returning(MeterReading.household_id, MeterReading.id)
        )
        inserted_ids = dict(session.exec(stmt).all())
        reading_ids = dict(inserted_ids)
        # A resident may have submitted before the import ran. Its reading is
        # kept; it still needs a charge when it matches the sheet and has none.
        existing = session.exec(
            select(MeterReading).where(
                MeterReading.period == period,
                col(MeterReading.household_id).in_(
                    [h for _, h in matched if h not in inserted_ids]
                ),
            )
        ).all()
        charged = set(
            session.exec(
                select(HouseholdCharge.household_id).where(
                    HouseholdCharge.period == period
                )
            ).all()
        )
        by_household = {reading.household_id: reading for reading in existing}
        for row, household_id in matched:
            reading = by_household.get(household_id)
            if (
                reading is not None
                and household_id not in charged
                and reading.day_meter_value == row.day_meter
                and reading.night_meter_value == row.night_meter
            ):
                reading_ids[household_id] = reading.id
        conflicts = [
            (row, household_id)
            for row, household_id in matched
            if household_id not in reading_ids
        ]

        if reading_ids:
            _close_period(session, period)
            owners = dict(
                session.exec(
                    select(Household.id, Household.user_id).where(
                        col(Household.id).in_(reading_ids)
                    )
                ).all()
            )
            for row, household_id in matched:
                if household_id not in reading_ids:
                    continue
                session.add(
                    HouseholdCharge(
                        period=period,
                        household_id=household_id,
                        owner_user_id=owners.get(household_id),
                        reading_id=reading_ids[household_id],
                        day_usage_kwh=row.day_usage,
                        night_usage_kwh=row.night_usage,
                        is_estimated=row.is_estimated,
                        tariff_uah=row.amount_charged,
                        total_uah=row.amount_charged,
                    )
                )
        session.commit()

    return len(inserted_ids), conflicts


def _close_period(session: Session, period: str) -> None:
    """History is billed already, so its period is closed (charges are immutable
    once written; corrections go through restatements)."""
    billing_period = session.get(BillingPeriod, period)
    if billing_period is None:
        try:
            rate_id = get_effective_rate(session=session, period=period).id
        except NoRateConfiguredError:
            rate_id = None
        billing_period = BillingPeriod(period=period, rate_id=rate_id)
    billing_period.status = "closed"
    billing_period.closed_at = billing_period.closed_at or utc_now()
    session.add(billing_period)
    session.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path", help="Path to the historical meter-readings CSV")
    parser.add_argument(
        "--mapping", required=True, help="Path to the csv_id,household_id mapping CSV"
    )
    parser.add_argument(
        "--period",
        help="YYYY-MM the usage belongs to, overriding the filename",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually write to the database (default: dry run)",
    )
    args = parser.parse_args()

    try:
        rows = parse_csv(args.csv_path)
        mapping = load_mapping(args.mapping)
    except CsvValidationError as exc:
        print("Aborting, invalid cells:", file=sys.stderr)
        for error in exc.errors:
            print(f"  {error}", file=sys.stderr)
        return 1
    except ImportValidationError as exc:
        print(f"Aborting: {exc}", file=sys.stderr)
        return 1

    period = args.period or get_period(args.csv_path)
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        print(f"Aborting: invalid --period {period!r}", file=sys.stderr)
        return 1
    if period > current_billing_period():
        # The import closes the period it writes, which is only right once
        # the period's readings are in.
        print(
            f"Aborting: {period} is in the future, so it can't be imported as billed history",
            file=sys.stderr,
        )
        return 1
    valid_household_ids = get_valid_household_ids()
    matched, unmatched = match_rows(rows, mapping, valid_household_ids)

    print(f"Period: {period}")
    print_match_report(matched, unmatched)

    if not args.apply:
        print("\nDry run: no changes written. Pass --apply to write.")
        return 0

    inserted, conflicts = insert_meter_history(matched, period)

    print(f"\nInserted {inserted} reading(s).")
    if conflicts:
        print("Conflicts (existing reading left unchanged, no charge written):")
        for row, household_id in conflicts:
            print(
                f"  row {row.row_num}: household {household_id} already has a {period} reading"
            )

    return 0


if __name__ == "__main__":
    sys.exit(main())
