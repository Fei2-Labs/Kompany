"""Tests for the timing table parser (issue #211).

All rows are invented. Dates are in the year 2000. Key-like strings come from
:mod:`tests.timing_samples`, assembled at run time.
"""

import io
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from tests import timing_samples as s

from kompany.core.timing_import import (
    BASIS_BOUND,
    BASIS_ESTIMATED,
    BASIS_MEASURED,
    BASIS_UNMEASURED,
    ImportedRow,
    TimingImportError,
    map_type,
    map_who,
    parse_size,
    parse_timing_table,
    preview_lines,
    read_timing_file,
)

HEADER = "| date | who | type | size | start | end | minutes | notes |\n|---|---|---|---|---|---|---|---|\n"


def row(date="2000-01-01", who="cto", typ="code-fix", size="3 files",
        start="10:00", end="10:30", minutes="30", notes="") -> str:
    return f"| {date} | {who} | {typ} | {size} | {start} | {end} | {minutes} | {notes} |"


def table(*rows: str) -> str:
    return HEADER + "\n".join(rows) + "\n"


def one(**kwargs) -> ImportedRow:
    report = parse_timing_table(table(row(**kwargs)))
    assert len(report.rows) == 1, (report.rejected_lines, report.unparseable_lines)
    return report.rows[0]


class SizeTest(unittest.TestCase):
    def test_one_number_one_unit(self):
        for text, expected in (
            ("1200 chars", (1200.0, "chars")),
            ("3 files", (3.0, "files")),
            ("1 test", (1.0, "tests")),
            ("40 lines", (40.0, "lines")),
            ("12 rows", (12.0, "rows")),
            ("5 items", (5.0, "items")),
            ("900 characters", (900.0, "chars")),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_size(text), expected)

    def test_unclear_size_stores_nothing(self):
        for text in ("", "big", "3 files, 2 tests", "~1200 chars", "1,200 chars",
                     "1.2k chars", "3-4 files", "<5 files", "12 pages",
                     "12 000 chars", "3/5 files", "3 or 4 files", "About 5 files"):
            with self.subTest(text=text):
                self.assertEqual(parse_size(text), (None, None))

    def test_original_size_text_is_not_kept(self):
        r = one(size="3 files (draft section)")
        self.assertEqual((r.size_units, r.size_unit_name), (3.0, "files"))
        self.assertNotIn("draft section", repr(r))

    def test_size_not_parsed_is_counted(self):
        report = parse_timing_table(table(row(size="quite a lot")))
        self.assertEqual(report.size_not_parsed, 1)
        self.assertIsNone(report.rows[0].size_units)


class WhoTest(unittest.TestCase):
    def test_roles(self):
        for role in ("ceo", "cos", "cfo", "cto", "cmo", "cro", "ciso", "orca"):
            with self.subTest(role=role):
                self.assertEqual(map_who(role.upper()), role)
        self.assertEqual(map_who("cto (helper)"), "cto")

    def test_unknown_is_other_and_counted_without_text(self):
        report = parse_timing_table(table(row(who="Invented Person"), row(who="ceo")))
        self.assertEqual([r.who_role for r in report.rows], ["other", "ceo"])
        self.assertEqual(report.who_other, 1)
        preview = "\n".join(preview_lines(report, set()))
        self.assertIn("who mapped to other: 1 rows", preview)
        self.assertNotIn("Invented", preview)
        self.assertNotIn("Invented", repr(report))


class TypeTest(unittest.TestCase):
    def test_types(self):
        for typ in ("doc-draft", "code-fix", "review", "test-run", "browser-login",
                    "ledger-check", "investigation"):
            with self.subTest(typ=typ):
                self.assertEqual(map_type(typ), typ)
        self.assertEqual(map_type("gardening"), "other")
        self.assertEqual(map_type("other"), "other")

    def test_other_type_counted(self):
        report = parse_timing_table(table(row(typ="gardening"), row(typ="other")))
        self.assertEqual(report.type_other, 1)


class MinutesTest(unittest.TestCase):
    def test_measured(self):
        r = one(start="10:00:00", end="10:04:12", minutes="4.2")
        self.assertEqual((r.minutes, r.basis), (4.2, BASIS_MEASURED))

    def test_estimated(self):
        for text in ("~30", "约30"):
            with self.subTest(text=text):
                r = one(minutes=text)
                self.assertEqual((r.minutes, r.basis), (30.0, BASIS_ESTIMATED))

    def test_not_measured(self):
        r = one(minutes="not measured")
        self.assertEqual((r.minutes, r.basis), (None, BASIS_UNMEASURED))

    def test_bound(self):
        r = one(minutes="<1")
        self.assertEqual((r.minutes, r.basis), (1.0, BASIS_BOUND))

    def test_approximate_start_or_end_makes_estimated(self):
        for start, end in (("~10:00", "10:30"), ("10:00", "approx 10:30"),
                           ("estimated 10:00", "10:30"), ("not kept", "10:30")):
            with self.subTest(start=start, end=end):
                self.assertEqual(one(start=start, end=end).basis, BASIS_ESTIMATED)

    def test_notes_words_make_estimated(self):
        for notes in ("~", "approx", "estimated later", "start not kept"):
            with self.subTest(notes=notes):
                self.assertEqual(one(notes=notes).basis, BASIS_ESTIMATED)

    def test_empty_start_or_end_makes_estimated(self):
        for start, end in (("", "10:30"), ("10:00", ""), ("", ""), ("-", "10:30"), ("10:00", "n/a")):
            with self.subTest(start=start, end=end):
                r = one(start=start, end=end, minutes="30")
                self.assertEqual((r.minutes, r.basis), (30.0, BASIS_ESTIMATED))

    def test_empty_start_keeps_bound_and_not_measured(self):
        self.assertEqual(one(start="", minutes="<1").basis, BASIS_BOUND)
        self.assertEqual(one(start="", minutes="not measured").basis, BASIS_UNMEASURED)

    def test_bad_minutes_cannot_be_read(self):
        report = parse_timing_table(table(row(minutes="a while")))
        self.assertEqual(report.unparseable_lines, [3])


class TimesTest(unittest.TestCase):
    def test_full_iso(self):
        r = one(start="2000-01-01T00:28:05+01:00", end="2000-01-01T00:58:05+01:00")
        self.assertEqual(r.started_at, "2000-01-01T00:28:05+01:00")
        self.assertFalse(r.date_inferred)

    def test_clock_takes_date_column(self):
        r = one(date="2000-03-04", start="09:15", end="09:45")
        self.assertEqual((r.started_at, r.ended_at), ("2000-03-04T09:15:00", "2000-03-04T09:45:00"))
        self.assertTrue(r.date_inferred)

    def test_end_before_start_is_next_day(self):
        r = one(date="2000-12-30", start="23:50", end="00:20")
        self.assertEqual(r.ended_at, "2000-12-31T00:20:00")
        self.assertTrue(r.date_inferred)

    def test_clock_end_after_full_start_is_next_day(self):
        for offset in ("", "+01:00"):
            with self.subTest(offset=offset):
                r = one(date="2000-03-04", start="2000-03-04T23:50" + offset, end="00:20")
                self.assertEqual(r.ended_at, "2000-03-05T00:20:00")

    def test_date_without_clock_is_not_midnight(self):
        report = parse_timing_table(table(row(start="2000-01-01")))
        self.assertEqual(report.unparseable_lines, [3])

    def test_bad_time_cannot_be_read(self):
        report = parse_timing_table(table(row(start="25:99")))
        self.assertEqual(report.unparseable_lines, [3])


class NotesTest(unittest.TestCase):
    def test_notes_are_never_stored(self):
        report = parse_timing_table(table(row(notes="private remark estimated")))
        r = report.rows[0]
        self.assertEqual(r.basis, BASIS_ESTIMATED)
        self.assertNotIn("private remark", repr(report))
        self.assertNotIn("private remark", "\n".join(preview_lines(report, set())))


class ScanRejectsRowTest(unittest.TestCase):
    def test_one_hit_in_any_cell_rejects_the_row(self):
        for name, text in s.all_hit_samples().items():
            for column in ("who", "typ", "size", "notes"):
                with self.subTest(name=name, column=column):
                    report = parse_timing_table(table(row(**{column: text})))
                    self.assertEqual(report.rows, [])
                    self.assertEqual(report.rejected_lines, [3])

    def test_hit_on_unreadable_line_is_rejected(self):
        report = parse_timing_table(HEADER + "| 2000-01-01 | " + s.email_sample() + " |\n")
        self.assertEqual(report.rejected_lines, [3])

    def test_time_and_ipv6(self):
        ok = parse_timing_table(table(row(start="00:28:37", end="00:58:37",
                                          notes="2000-01-01T00:28:05+01:00")))
        self.assertEqual(len(ok.rows), 1)
        bad = parse_timing_table(table(row(notes="via " + s.address_samples()["ipv6"])))
        self.assertEqual(bad.rejected_lines, [3])

    def test_nothing_of_the_content_leaks(self):
        samples = s.all_hit_samples()
        text = table(*(row(notes=v) for v in samples.values()),
                     "| 2000-01-01 | " + s.email_sample() + " |")
        log = io.StringIO()
        handler = logging.StreamHandler(log)
        root = logging.getLogger()
        root.addHandler(handler)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                report = parse_timing_table(text)
                preview = "\n".join(preview_lines(report, set()))
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        self.assertEqual(len(report.rejected_lines), len(samples) + 1)
        output = "\n".join([repr(report), preview, out.getvalue(), err.getvalue(), log.getvalue()])
        for name, value in samples.items():
            with self.subTest(name=name):
                self.assertNotIn(value, output)


class ImportKeyTest(unittest.TestCase):
    def test_equal_rows_stay_two_and_reimport_adds_none(self):
        text = table(row(), row(), row(who="ceo"))
        first = parse_timing_table(text)
        keys = [r.import_key for r in first.rows]
        self.assertEqual(len(keys), 3)
        self.assertEqual(len(set(keys)), 3)
        self.assertEqual(first.repeated_in_file, 1)
        self.assertIn("would add 3 rows, skip 0", preview_lines(first, set())[1])
        second = parse_timing_table(text)
        self.assertEqual([r.import_key for r in second.rows], keys)
        self.assertIn("would add 0 rows, skip 3", preview_lines(second, set(keys))[1])

    def test_notes_do_not_change_the_key(self):
        a = one(notes="first remark")
        b = one(notes="second remark")
        self.assertEqual(a.import_key, b.import_key)

    def test_stored_values_change_the_key(self):
        self.assertNotEqual(one(minutes="30").import_key, one(minutes="31").import_key)

    def test_large_sizes_that_differ_have_different_keys(self):
        self.assertNotEqual(one(size="1234567 chars").import_key, one(size="1234568 chars").import_key)

    def test_key_is_a_hash(self):
        key = one().import_key
        self.assertEqual(len(key), 64)
        int(key, 16)


class BrokenInputTest(unittest.TestCase):
    def test_wrong_column_count_is_counted_with_line_number(self):
        text = table(row(), "| 2000-01-01 | cto | code-fix |", row(), "| a | b | c | d | e | f | g | h | i |")
        report = parse_timing_table(text)
        self.assertEqual(len(report.rows), 2)
        self.assertEqual(report.unparseable_lines, [4, 6])
        preview = "\n".join(preview_lines(report, set()))
        self.assertIn("could not parse: 2 rows, lines 4, 6", preview)

    def test_odd_input_never_raises(self):
        for text in ("", "no table here", HEADER, HEADER + "|||\n", HEADER + "|\n",
                     table(row(date="2000-13-40")), table(row(date="99" + "99-12-31", start="23:00", end="01:00")),
                     table(row(start="2000-01-01T10:00:00+01:00", end="10:30")),
                     table(row(start="2000-01-01T11:00", end="2000-01-01T10:00")),
                     "\x00\ufeff| date |", table(row(minutes="1,2,3"))):
            with self.subTest(text=text[:20]):
                report = parse_timing_table(text)
                preview_lines(report, set())

    def test_table_ends_at_line_without_pipe(self):
        report = parse_timing_table(table(row()) + "text\n| not | a | row |\n")
        self.assertEqual(len(report.rows), 1)
        self.assertEqual(report.unparseable_lines, [])

    def test_broken_line_does_not_end_the_table(self):
        report = parse_timing_table(table(row(), "2000-01-01 | cto", row()))
        self.assertEqual(len(report.rows), 2)
        self.assertEqual(report.unparseable_lines, [4])

    def test_rows_cut_off_from_the_table_are_reported(self):
        report = parse_timing_table(table(row(), "", row()))
        self.assertEqual(len(report.rows), 1)
        self.assertEqual(report.outside_table_lines, [5])
        self.assertIn("not read: 1 rows, lines 5", preview_lines(report, set())[-1])

    def test_unusual_line_break_does_not_hide_a_row(self):
        report = parse_timing_table(table(row(notes="a\u2028b"), row()))
        self.assertEqual(report.rows_line_numbers, [3, 4])

    def test_file_errors_name_no_content(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = os.path.join(folder, "missing.md")
            with self.assertRaises(TimingImportError) as ctx:
                read_timing_file(missing)
            self.assertNotIn("missing", str(ctx.exception))
            bad = os.path.join(folder, "bad.md")
            with open(bad, "wb") as handle:
                handle.write(b"\xff\xfe secret words")
            with self.assertRaises(TimingImportError) as ctx:
                read_timing_file(bad)
            self.assertNotIn("secret", str(ctx.exception))
            self.assertIsNone(ctx.exception.__context__)
            good = os.path.join(folder, "good.md")
            with open(good, "w", encoding="utf-8") as handle:
                handle.write(table(row()))
            self.assertEqual(len(read_timing_file(good).rows), 1)


if __name__ == "__main__":
    unittest.main()
