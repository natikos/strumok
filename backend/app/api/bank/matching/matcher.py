"""Find the plots a bank credit pays, from its purpose alone: the meter number,
checked against that plot's surname, or an `STR-<id>`. A surname without a number is
only a hint for the administrator. The payer's name, tax IDs and IBANs are never read:
one person often pays for several plots."""

import re
from difflib import SequenceMatcher
from dataclasses import dataclass
from typing import Iterable, Literal

from sqlmodel import Session, col, select

from app.db.models import BankTransaction, Household

REFERENCE_PREFIX = "STR"

_REFERENCE_RE = re.compile(rf"\b{REFERENCE_PREFIX}[\s-]?(\d{{1,9}})\b", re.IGNORECASE)

# "11 Костельна": a purpose may start with the bare number. "11.05.2026" is a date.
_LEADING_NUMBER_RE = re.compile(r"^\s*(\d{1,9})(?!\d|[.,/]\d)")
# "#11", "№ 11", "лічильник 11", "ліч. №11", "ділянка 11" (after `_FOLD`).
_MARKED_NUMBER_RE = re.compile(
    r"(?:[№#]|\b(?:ліч|діл)[а-яєіґ]*)[\s.:№#]*(\d{1,9})(?!\d|[.,/]\d)", re.IGNORECASE
)
# "по 11 лічильнику", but not the year in "2026 лічильник 11".
_NUMBER_BEFORE_RE = re.compile(
    r"(?<![\d.,/])(\d{1,9})\s+(?:ліч|діл)(?![а-яєіґ]*[\s.:№#]*\d)", re.IGNORECASE
)

Source = Literal["reference", "name"]


@dataclass(frozen=True)
class Suggestion:
    household_id: int
    source: Source


def household_reference(household_id: int) -> str:
    """The legacy `STR-<id>` token, still read from older payment purposes."""
    return f"{REFERENCE_PREFIX}-{household_id}"


# Banks write the Ukrainian "і" as a Latin "i"/"I" in these statements.
_FOLD = str.maketrans({"i": "і", "I": "І", "ї": "і", "'": "", "’": "", "ʼ": ""})
_WORD_RE = re.compile(r"[^\W\d_]+")
_MIN_STEM = 4
_SHORT = 4
_ENDINGS = "аеиіоуюя"
# A typo ("Петрнко" for "Петренко") is tolerated only in surnames long enough that
# a near match is not a coincidence, and only after exact matching found nothing.
_TYPO_MIN_LEN = 5
_TYPO_RATIO = 0.85


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text.translate(_FOLD).lower().translate(_FOLD))


def _is_form_of(word: str, surname: str) -> bool:
    """Whether `word` is the surname in some case. Long surnames lose up to two
    trailing letters so -ий/-а endings agree; short ones ("Бук", "Дуб") must match
    exactly or take one vowel, so "Дуб" never matches "дубль"."""
    if len(surname) <= _SHORT:
        return word == surname or (
            len(word) == len(surname) + 1
            and word.startswith(surname)
            and word[-1] in _ENDINGS
        )
    return word.startswith(surname[: max(_MIN_STEM, len(surname) - 2)])


def _is_typo_of(word: str, surname: str) -> bool:
    return (
        len(surname) >= _TYPO_MIN_LEN
        and len(word) >= _TYPO_MIN_LEN
        and SequenceMatcher(None, word, surname).ratio() >= _TYPO_RATIO
    )


@dataclass(frozen=True)
class _PlotName:
    surname: str
    initials: tuple[str, ...]
    aliases: tuple[str, ...]


def _plot_name(name: str) -> _PlotName | None:
    """ "Гончаренко І.(1)" is surname Гончаренко, initial і; the names in
    brackets ("Савчук (Гончаренко)", the previous holder, a relative) are
    only aliases."""
    head, _, rest = name.partition("(")
    words = _words(head)
    if not words:
        return None
    surname = next((w for w in words if len(w) > 1), None)
    if surname is None:
        return None
    initials = tuple(w for w in words if len(w) == 1)
    aliases = tuple(w for w in _words(rest) if len(w) >= _SHORT - 1)
    return _PlotName(surname, initials, aliases)


def _capitalized(text: str) -> list[tuple[str, bool]]:
    """Each word lowercased, with whether it was written with a capital: only
    those can be a first name or initial next to a surname."""
    return [
        (w.lower(), w[0].isupper()) for w in _WORD_RE.findall(text.translate(_FOLD))
    ]


def _next_to_surname(text: str, surname: str) -> list[str]:
    """Capitalised words right before or after the surname."""
    tokens = _capitalized(text)
    near: list[str] = []
    for index, (word, _) in enumerate(tokens):
        if not _is_form_of(word, surname):
            continue
        for other in (index - 1, index + 1):
            if 0 <= other < len(tokens):
                neighbour, capital = tokens[other]
                if capital and not _is_form_of(neighbour, surname):
                    near.append(neighbour)
    return near


def _narrow(found: list[tuple[int, _PlotName]], text: str) -> list[int]:
    """Several plots share the surname: keep those whose first initial starts
    the capitalised word next to it ("Мельник Андрій" is А. Д., not В. Д.).
    Ordinary words such as "оплата" never decide."""
    if len(found) > 1:
        initialed = [
            h
            for h, plot in found
            if plot.initials
            and any(
                w[0] == plot.initials[0] for w in _next_to_surname(text, plot.surname)
            )
        ]
        if initialed:
            return initialed
    return [h for h, _ in found]


def _by_name(text: str, households: list[Household]) -> list[int]:
    """Exact surname forms win; only when none matches are typos tried, so a
    misspelling never competes with a correctly spelled neighbour."""
    words = _words(text)
    plots = [(h.id, p) for h in households if (p := _plot_name(h.name))]
    for same in (_is_form_of, _is_typo_of):
        primary = [(h, p) for h, p in plots if any(same(w, p.surname) for w in words)]
        if primary:
            narrowed = _narrow(primary, text)
            return narrowed if len(narrowed) == 1 else []
    alias = [
        h for h, p in plots if any(_is_form_of(w, a) for a in p.aliases for w in words)
    ]
    return alias if len(alias) == 1 else []


def _has_surname_of(household: Household | None, words: list[str]) -> bool:
    plot = _plot_name(household.name) if household else None
    if plot is None:
        return False
    names = (plot.surname, *plot.aliases)
    return any(
        same(w, n) for same in (_is_form_of, _is_typo_of) for n in names for w in words
    )


def _by_number(purpose: str, active: dict[int, Household]) -> list[int] | None:
    """The plots whose meter number and surname are both in the purpose. None
    means it names no meter. An empty list means it does, but a number is
    unknown or its surname is missing: the two contradict, so nothing is
    suggested. A bare leading number counts only with its surname, because
    amounts also start purposes."""
    text = purpose.translate(_FOLD)
    words = _words(purpose)
    marked = [
        (m.start(1), int(m.group(1)))
        for pattern in (_MARKED_NUMBER_RE, _NUMBER_BEFORE_RE)
        for m in pattern.finditer(text)
    ]
    leading = _LEADING_NUMBER_RE.match(text)
    if leading and _has_surname_of(active.get(int(leading.group(1))), words):
        marked.append((leading.start(1), int(leading.group(1))))
    if not marked:
        return None
    numbers = list(dict.fromkeys(number for _, number in sorted(marked)))
    if all(_has_surname_of(active.get(number), words) for number in numbers):
        return numbers
    return []


def match(purpose: str, households: Iterable[Household]) -> list[Suggestion]:
    active = {h.id: h for h in households if h.is_active}

    referenced: list[int] = []
    for found in _REFERENCE_RE.finditer(purpose):
        household_id = int(found.group(1))
        if household_id in active and household_id not in referenced:
            referenced.append(household_id)
    if referenced:
        return [Suggestion(h, "reference") for h in referenced]

    numbered = _by_number(purpose, active)
    if numbered is not None:
        return [Suggestion(h, "reference") for h in numbered]

    return [Suggestion(h, "name") for h in _by_name(purpose, list(active.values()))]


def suggest_households(
    session: Session, transactions: list[BankTransaction]
) -> list[list[Suggestion]]:
    """One suggestion list per transaction, in order."""
    households = session.exec(select(Household).where(col(Household.is_active))).all()
    return [match(t.purpose, households) for t in transactions]
