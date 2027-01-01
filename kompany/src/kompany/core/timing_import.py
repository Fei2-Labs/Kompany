"""Parse a Markdown timing table into rows that may be stored.

Only one table shape is read: eight columns named ``date, who, type, size,
start, end, minutes, notes``. Every data row is first checked with the fixed
scan in :mod:`kompany.core.timing_scan`; a hit rejects the whole row. Rows
that pass are parsed into :class:`ImportedRow`, which keeps only normalised
values:

* ``who`` becomes one of the fixed role names; anything else is ``other``.
* ``type`` becomes one of the fixed task types; anything else is ``other``.
* ``size`` keeps one number and one fixed unit, or nothing.
* ``notes`` is never kept; only the "estimated" marker derived from it is.

Nothing here writes anywhere. The parse result and the preview carry line
numbers and counts only, never cell contents, and errors raised here never
include file content either.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Iterable, Iterator, Mapping

from kompany.core.timing_scan import scan_hits

COLUMNS: tuple[str, ...] = (
    "date",
    "who",
    "type",
    "size",
    "start",
    "end",
    "minutes",
    "notes",
)

ROLE_NAMES: frozenset[str] = frozenset(
    {"ceo", "cos", "cfo", "cto", "cmo", "cro", "ciso", "orca"}
)
OTHER = "other"

TASK_TYPES: tuple[str, ...] = (
    "doc-draft",
    "code-fix",
    "review",
    "test-run",
    "browser-login",
    "ledger-check",
    "investigation",
)

SIZE_UNITS: tuple[str, ...] = ("chars", "files", "tests", "lines", "rows", "items")

BASIS_MEASURED = "measured"
BASIS_ESTIMATED = "estimated"
BASIS_BOUND = "bound"
BASIS_UNMEASURED = "unmeasured"

# Words that mark a start, end or notes cell as not measured by the clock.
_APPROX_MARKERS = re.compile(
    r"~|约|\bapprox\w*\.?|\bestimated\b|\bnot kept\b|\bnot measured\b", re.IGNORECASE
)

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A full time needs a clock part: a bare date would read as midnight.
_DATE_AND_CLOCK = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_CLOCK = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
_MINUTES_NUMBER = re.compile(
    r"^(\d+(?:[.,]\d+)?)\s*(?:m|min|mins|minutes)?$", re.IGNORECASE
)
_MINUTES_BOUND = re.compile(r"^<\s*(\d+(?:[.,]\d+)?)\s*(?:m|min|mins|minutes)?$", re.IGNORECASE)
_MINUTES_APPROX = re.compile(
    r"^(?:~|约|approx\w*\.?|about|ca\.?)\s*(\d+(?:[.,]\d+)?)\s*(?:m|min|mins|minutes)?$",
    re.IGNORECASE,
)
_NOT_MEASURED = re.compile(r"^not measured$", re.IGNORECASE)
_EMPTY_TIME = {"", "-", "?", "n/a", "none"}
_SIZE = re.compile(
    r"(?<![\w.,/-])(\d+(?:\.\d+)?)\s*(char(?:acter)?|file|test|line|row|item)s?\b",
    re.IGNORECASE,
)
# A size with one of these is not read clearly: approximate, a bound, a range,
# a thousands separator (also a space), a fraction or a multiplier.
_SIZE_UNCLEAR = re.compile(
    r"~|约|<|>|\bapprox|\babout\b|\d[,.]\d{3}\b|\d\s*(?:[-–/+x×]|\bto\b|\bor\b|\s)\s*\d"
    r"|\d\s*[km]\b",
    re.IGNORECASE,
)
_SEPARATOR_CELL = re.compile(r"^:?-{1,}:?$")
_WHO_LEAD = re.compile(r"[a-z]+")


@dataclass(frozen=True)
class ImportedRow:
    """One timing row as it may be stored. Holds no free text."""

    date: str
    who_role: str
    task_type: str
    size_units: float | None
    size_unit_name: str | None
    started_at: str | None
    ended_at: str | None
    minutes: float | None
    basis: str
    date_inferred: bool
    import_key: str


@dataclass
class ParseReport:
    """Outcome of parsing one file. Line numbers and counts only."""

    rows: list[ImportedRow] = field(default_factory=list)
    rows_line_numbers: list[int] = field(default_factory=list)
    rejected_lines: list[int] = field(default_factory=list)
    unparseable_lines: list[int] = field(default_factory=list)
    outside_table_lines: list[int] = field(default_factory=list)
    who_other: int = 0
    type_other: int = 0
    size_not_parsed: int = 0
    repeated_in_file: int = 0
    tables_found: int = 0

    def basis_counts(self) -> Counter[str]:
        return Counter(r.basis for r in self.rows)


class TimingImportError(ValueError):
    """Raised for whole-file problems. The message never holds file content."""


# --------------------------------------------------------------------------
# Table discovery


def split_row(line: str) -> list[str] | None:
    """Split a Markdown table line into stripped cells, or ``None``.

    Only the text between the first and the last ``|`` counts, so a table
    line quoted inside other text is still read.
    """
    first = line.find("|")
    last = line.rfind("|")
    if first < 0 or last <= first:
        return None
    return [cell.strip() for cell in line[first + 1 : last].split("|")]


def is_header(cells: list[str] | None) -> bool:
    return cells is not None and tuple(c.lower() for c in cells) == COLUMNS


def is_separator(cells: list[str] | None) -> bool:
    return (
        cells is not None
        and len(cells) == len(COLUMNS)
        and all(_SEPARATOR_CELL.match(c.replace(" ", "")) for c in cells)
    )


def iter_table_rows(lines: Iterable[str]) -> Iterator[tuple[int, str, list[str] | None]]:
    """Yield ``(line_number, raw_line, cells)`` for every data row.

    A table starts at an eight-column header. Each following line that still
    looks like a table line belongs to it; ``cells`` is ``None`` when the
    line does not have exactly eight cells. A repeated header or a separator
    is skipped. The table ends at the first line with no ``|``; a broken line
    with a single ``|`` is still part of it, so the rows after it are read.
    """
    in_table = False
    for number, line in enumerate(lines, start=1):
        cells = split_row(line)
        if is_header(cells):
            in_table = True
            continue
        if not in_table:
            continue
        if "|" not in line:
            in_table = False
            continue
        if is_separator(cells):
            continue
        yield number, line, (cells if cells and len(cells) == len(COLUMNS) else None)


# --------------------------------------------------------------------------
# Cell parsers. Each returns a normalised value or raises _CellError, whose
# message is fixed text and never holds the cell.


class _CellError(Exception):
    pass


def map_who(text: str) -> str:
    """Map a ``who`` cell to a fixed role name; unknown is ``other``."""
    lead = _WHO_LEAD.match(text.strip().casefold())
    if lead and lead.group(0) in ROLE_NAMES:
        return lead.group(0)
    return OTHER


def map_type(text: str) -> str:
    value = text.strip().casefold()
    return value if value in TASK_TYPES else OTHER


def parse_size(text: str) -> tuple[float | None, str | None]:
    """Return one number and one fixed unit, or ``(None, None)``."""
    if _SIZE_UNCLEAR.search(text):
        return None, None
    found = _SIZE.findall(text)
    if len(found) != 1:
        return None, None
    number, unit = found[0]
    unit = unit.lower()
    if unit == "character":
        unit = "char"
    return _number(number), unit + "s"


def _number(text: str) -> float:
    return float(text.replace(",", "."))


def _parse_date(text: str) -> date:
    value = text.strip()
    if not _DATE.match(value):
        raise _CellError("date")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _CellError("date") from None


def _parse_time(text: str, day: date) -> tuple[datetime | None, bool, bool]:
    """Return ``(moment, date_inferred, approximate)`` for a start/end cell."""
    approximate = bool(_APPROX_MARKERS.search(text))
    value = _APPROX_MARKERS.sub(" ", text).strip()
    if value.lower() in _EMPTY_TIME:
        return None, False, approximate
    clock = _CLOCK.match(value)
    if clock:
        hour, minute, second = int(clock.group(1)), int(clock.group(2)), int(clock.group(3) or 0)
        try:
            moment = datetime.combine(day, time(hour, minute, second))
        except ValueError:
            raise _CellError("time") from None
        return moment, True, approximate
    if not _DATE_AND_CLOCK.match(value):
        raise _CellError("time")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise _CellError("time") from None
    return moment, False, approximate


def _ends_before(start: datetime | None, end: datetime | None) -> bool:
    """True when both are known and ``end`` is earlier.

    When only one has a UTC offset, the clock readings are compared.
    """
    if start is None or end is None:
        return False
    if (start.tzinfo is None) != (end.tzinfo is None):
        start, end = start.replace(tzinfo=None), end.replace(tzinfo=None)
    return end < start


def _parse_minutes(text: str) -> tuple[float | None, str]:
    """Return ``(minutes, basis)`` for a minutes cell."""
    value = text.strip()
    if not value or _NOT_MEASURED.match(value):
        return None, BASIS_UNMEASURED
    match = _MINUTES_BOUND.match(value)
    if match:
        return _number(match.group(1)), BASIS_BOUND
    match = _MINUTES_APPROX.match(value)
    if match:
        return _number(match.group(1)), BASIS_ESTIMATED
    match = _MINUTES_NUMBER.match(value)
    if match:
        return _number(match.group(1)), BASIS_MEASURED
    raise _CellError("minutes")


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _fmt_number(value: float | None) -> str:
    if value is None:
        return ""
    # 15 digits: large sizes that differ must not share one key.
    return format(value, ".15g")


def make_import_key(fields: tuple[str, ...], occurrence: int) -> str:
    """sha256 over the normalised stored values plus ``occurrence``.

    ``occurrence`` is the count of equal rows before this one in the same
    file, so two equal rows get two keys and the same file gives the same
    keys on every import.
    """
    payload = "|".join(fields + (str(occurrence),))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _key_fields(
    day: str,
    who: str,
    task_type: str,
    size_units: float | None,
    size_unit_name: str | None,
    started_at: str | None,
    ended_at: str | None,
    minutes: float | None,
) -> tuple[str, ...]:
    return (
        day,
        who,
        task_type,
        _fmt_number(size_units),
        size_unit_name or "",
        started_at or "",
        ended_at or "",
        _fmt_number(minutes),
    )


# --------------------------------------------------------------------------
# Whole file


def parse_timing_table(text: str) -> ParseReport:
    """Parse ``text`` and return rows plus counts. Writes nothing."""
    report = ParseReport()
    # Not splitlines(): it also breaks at characters that editors do not count
    # as line ends, which would cut a row in two and shift the line numbers.
    lines = re.split(r"\r\n|\n|\r", text)
    report.tables_found = sum(1 for line in lines if is_header(split_row(line)))
    seen: Counter[tuple[str, ...]] = Counter()

    in_table: set[int] = set()
    for number, raw, cells in iter_table_rows(lines):
        in_table.add(number)
        # Scan the raw line and every cell (notes included).
        if scan_hits(raw) or (cells and any(scan_hits(c) for c in cells)):
            report.rejected_lines.append(number)
            continue
        if cells is None:
            report.unparseable_lines.append(number)
            continue
        try:
            parsed = _parse_cells(cells)
        except (_CellError, ValueError, OverflowError, TypeError):
            # Broken input never raises; the line number is all that is kept.
            report.unparseable_lines.append(number)
            continue

        key_fields, values, flags = parsed
        occurrence = seen[key_fields]  # equal rows before this one
        seen[key_fields] += 1
        if occurrence > 0:
            report.repeated_in_file += 1
        if flags["who_other"]:
            report.who_other += 1
        if flags["type_other"]:
            report.type_other += 1
        if flags["size_not_parsed"]:
            report.size_not_parsed += 1
        report.rows.append(
            ImportedRow(**values, import_key=make_import_key(key_fields, occurrence))
        )
        report.rows_line_numbers.append(number)

    # Rows that a blank line or text cut off from the table are not read, but
    # they are reported, so that nothing goes missing silently.
    for number, line in enumerate(lines, start=1):
        cells = split_row(line)
        if (
            number not in in_table
            and cells is not None
            and len(cells) == len(COLUMNS)
            and not is_header(cells)
            and not is_separator(cells)
        ):
            report.outside_table_lines.append(number)
    return report


def _parse_cells(cells: list[str]) -> tuple[tuple[str, ...], dict, dict]:
    c_date, c_who, c_type, c_size, c_start, c_end, c_minutes, c_notes = cells
    day = _parse_date(c_date)
    who = map_who(c_who)
    task_type = map_type(c_type)
    size_units, size_unit_name = parse_size(c_size)
    start, start_inferred, start_approx = _parse_time(c_start, day)
    end, end_inferred, end_approx = _parse_time(c_end, day)
    if end_inferred and _ends_before(start, end):
        end += timedelta(days=1)
    if _ends_before(start, end):
        raise _CellError("time order")
    minutes, basis = _parse_minutes(c_minutes)
    if basis == BASIS_MEASURED and (
        start is None
        or end is None
        or start_approx
        or end_approx
        or _APPROX_MARKERS.search(c_notes)
    ):
        basis = BASIS_ESTIMATED

    started_at, ended_at = _iso(start), _iso(end)
    values = {
        "date": day.isoformat(),
        "who_role": who,
        "task_type": task_type,
        "size_units": size_units,
        "size_unit_name": size_unit_name,
        "started_at": started_at,
        "ended_at": ended_at,
        "minutes": minutes,
        "basis": basis,
        "date_inferred": start_inferred or end_inferred,
    }
    key_fields = _key_fields(
        values["date"], who, task_type, size_units, size_unit_name, started_at, ended_at, minutes
    )
    flags = {
        "who_other": who == OTHER,
        "type_other": task_type == OTHER and c_type.strip().casefold() != OTHER,
        "size_not_parsed": size_units is None and bool(c_size.strip()),
    }
    return key_fields, values, flags


def read_timing_file(path: str) -> ParseReport:
    """Read and parse a UTF-8 Markdown file. Errors name no content."""
    # Raised outside the ``except`` blocks: the original errors hold the path
    # and the file bytes, and must not travel along as exception context.
    data: bytes | None = None
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        pass
    if data is None:
        raise TimingImportError("cannot read the timing file")
    text: str | None = None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    del data
    if text is None:
        raise TimingImportError("the timing file is not UTF-8 text")
    from kompany.core.text import clean_text

    return parse_timing_table(clean_text(text, where="timing_import.read_file"))


def _line_list(numbers: list[int]) -> str:
    return ", ".join(str(n) for n in numbers) if numbers else "none"


_KNOWN_KEYS_CHUNK = 500


def read_known_import_bases(db_path: str | Path, keys: Iterable[str]) -> dict[str, str]:
    """Stored ``import_key -> basis`` map, read through a ``mode=ro`` URI.

    The connection is read-only and never creates the file or its tables.
    A missing ``timing_spans`` table counts as no stored keys.
    """
    wanted = [k for k in dict.fromkeys(keys) if k]
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.25)
    except sqlite3.Error:
        raise TimingImportError("cannot open the timing database read-only") from None
    try:
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='timing_spans'"
            ).fetchone()
        except sqlite3.Error:
            raise TimingImportError("cannot read the timing database") from None
        if not wanted or not has_table:
            return {}
        found: dict[str, str] = {}
        for i in range(0, len(wanted), _KNOWN_KEYS_CHUNK):
            chunk = wanted[i : i + _KNOWN_KEYS_CHUNK]
            marks = ",".join("?" for _ in chunk)
            try:
                rows = conn.execute(
                    f"SELECT import_key, basis FROM timing_spans "
                    f"WHERE import_key IN ({marks})",
                    chunk,
                ).fetchall()
            except sqlite3.Error:
                raise TimingImportError("cannot read the timing database") from None
            found.update({row[0]: row[1] or "" for row in rows if row[0]})
        return found
    finally:
        conn.close()


def read_known_import_keys(db_path: str | Path, keys: Iterable[str]) -> set[str]:
    """Stored import keys only, read through a ``file:...?mode=ro`` URI."""
    return set(read_known_import_bases(db_path, keys))


def preview_timing_file(path: str, db_path: str | Path) -> list[str]:
    """Parse ``path`` and compare with stored rows, reading the DB only."""
    report = read_timing_file(path)
    stored = read_known_import_bases(db_path, (r.import_key for r in report.rows))
    return preview_lines(report, set(stored), stored)


def preview_lines(
    report: ParseReport,
    known_keys: set[str] | frozenset[str],
    stored_bases: Mapping[str, str] | None = None,
) -> list[str]:
    """Plain-text preview: counts and line numbers only, never content."""
    new = [r for r in report.rows if r.import_key not in known_keys]
    skipped = len(report.rows) - len(new)
    basis = Counter(r.basis for r in new)
    different_basis = 0
    if stored_bases:
        different_basis = sum(
            1
            for r in report.rows
            if r.import_key in stored_bases and stored_bases[r.import_key] != r.basis
        )
    lines = [
        f"timing tables found: {report.tables_found}",
        f"would add {len(new)} rows, skip {skipped} rows already imported",
        (
            "of the new rows: "
            f"measured {basis[BASIS_MEASURED]}, estimated {basis[BASIS_ESTIMATED]}, "
            f"under a bound {basis[BASIS_BOUND]}, not measured {basis[BASIS_UNMEASURED]}"
        ),
        f"who mapped to other: {report.who_other} rows",
        f"type mapped to other: {report.type_other} rows",
        f"size not stored (no single number and unit): {report.size_not_parsed} rows",
        (
            f"rows equal to an earlier row in this file: {report.repeated_in_file} "
            "(kept apart by their occurrence number)"
        ),
        f"stored rows with the same fields and a different basis: {different_basis} rows",
        (
            f"rejected by the scan: {len(report.rejected_lines)} rows, "
            f"lines {_line_list(report.rejected_lines)}"
        ),
        (
            f"could not parse: {len(report.unparseable_lines)} rows, "
            f"lines {_line_list(report.unparseable_lines)}"
        ),
        (
            f"outside a timing table, not read: {len(report.outside_table_lines)} rows, "
            f"lines {_line_list(report.outside_table_lines)}"
        ),
    ]
    return lines
