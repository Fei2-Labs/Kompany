"""Tests for the read-only timing import preview (issue #211).

All rows, names and databases are invented; temporary folders only.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import typer
from typer.testing import CliRunner

from kompany.core.timing_import import (
    TimingImportError,
    parse_timing_table,
    preview_timing_file,
    read_known_import_bases,
    read_known_import_keys,
)
from kompany.interfaces.cli_parts.timing import timing_app

HEADER = "| date | who | type | size | start | end | minutes | notes |\n|---|---|---|---|---|---|---|---|\n"
ROW = "| 2000-01-01 | cto | code-fix | 3 files | 10:00 | 10:30 | 30 | |"
OTHER = "| 2000-01-01 | ceo | doc-draft | 2 rows | 11:00 | 11:30 | 30 | |"


def _file(folder: str, text: str) -> str:
    path = os.path.join(folder, "in.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def _db(
    folder: str,
    keys: tuple[str, ...] = (),
    *,
    table: bool = True,
    name: str = "db.sqlite",
    stored_basis: str = "measured",
    basis_by_import: dict[str, str] | None = None,
) -> str:
    path = os.path.join(folder, name)
    conn = sqlite3.connect(path)
    if table:
        conn.execute("CREATE TABLE timing_spans (import_key TEXT UNIQUE, basis TEXT)")
        conn.executemany(
            "INSERT INTO timing_spans (import_key, basis) VALUES (?, ?)",
            [
                (k, (basis_by_import or {}).get(k, stored_basis))
                for k in keys
            ],
        )
    conn.commit()
    conn.close()
    return path


def _sha(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _app() -> typer.Typer:
    app = typer.Typer()
    app.add_typer(timing_app, name="timing")
    return app


class ReadKnownKeysTest(unittest.TestCase):
    def test_reads_only_the_stored_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            report = parse_timing_table(HEADER + ROW + "\n" + OTHER + "\n")
            keys = [r.import_key for r in report.rows]
            db = _db(folder, (keys[0],))
            self.assertEqual(read_known_import_keys(db, keys), {keys[0]})

    def test_does_not_write_and_works_on_a_read_only_file(self):
        with tempfile.TemporaryDirectory() as folder:
            report = parse_timing_table(HEADER + ROW + "\n")
            db = _db(folder, (report.rows[0].import_key,))
            before = _sha(db)
            os.chmod(db, 0o444)
            try:
                self.assertEqual(
                    read_known_import_keys(db, [report.rows[0].import_key]),
                    {report.rows[0].import_key},
                )
            finally:
                os.chmod(db, 0o644)
            self.assertEqual(_sha(db), before)

    def test_missing_table_counts_as_no_stored_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            db = _db(folder, table=False)
            before = _sha(db)
            key = parse_timing_table(HEADER + ROW + "\n").rows[0].import_key
            self.assertEqual(read_known_import_keys(db, [key]), set())
            conn = sqlite3.connect(db)
            try:
                names = [
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                ]
            finally:
                conn.close()
            self.assertEqual(names, [])
            self.assertEqual(_sha(db), before)

    def test_missing_database_is_an_error_and_is_not_created(self):
        with tempfile.TemporaryDirectory() as folder:
            db = os.path.join(folder, "missing.sqlite")
            with self.assertRaises(TimingImportError):
                read_known_import_keys(db, ["x"])
            self.assertFalse(os.path.exists(db))


class PreviewFileTest(unittest.TestCase):
    def test_preview_skips_stored_keys_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            md = _file(folder, HEADER + ROW + "\n" + OTHER + "\n")
            report = parse_timing_table(HEADER + ROW + "\n" + OTHER + "\n")
            db = _db(folder, (report.rows[0].import_key,))
            before = _sha(db)
            lines = preview_timing_file(md, db)
            self.assertIn("would add 1 rows, skip 1 rows already imported", lines[1])
            self.assertEqual(_sha(db), before)

    def test_counts_stored_rows_that_differ_only_in_basis(self):
        with tempfile.TemporaryDirectory() as folder:
            md = _file(folder, HEADER + ROW + "\n" + OTHER + "\n")
            report = parse_timing_table(HEADER + ROW + "\n" + OTHER + "\n")
            key = report.rows[0].import_key
            db = _db(folder, (key,), basis_by_import={key: "estimated"})
            self.assertEqual(
                read_known_import_bases(db, [key]), {key: "estimated"}
            )
            before = _sha(db)
            lines = preview_timing_file(md, db)
            self.assertIn(
                "stored rows with the same fields and a different basis: 1 rows", lines
            )
            self.assertIn("would add 1 rows, skip 1 rows already imported", lines[1])
            self.assertEqual(_sha(db), before)

    def test_same_basis_is_not_counted(self):
        with tempfile.TemporaryDirectory() as folder:
            md = _file(folder, HEADER + ROW + "\n")
            key = parse_timing_table(HEADER + ROW + "\n").rows[0].import_key
            db = _db(folder, (key,), stored_basis="measured")
            lines = preview_timing_file(md, db)
            self.assertIn(
                "stored rows with the same fields and a different basis: 0 rows", lines
            )


class ImportCommandTest(unittest.TestCase):
    def test_preview_command_prints_counts_only(self):
        with tempfile.TemporaryDirectory() as folder:
            md = _file(folder, HEADER + ROW + "\n" + OTHER + "\n")
            db = _db(folder)
            before = _sha(db)
            result = CliRunner().invoke(_app(), ["timing", "import", md, "--db", db, "--dry-run"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("would add 2 rows, skip 0 rows already imported", result.output)
            self.assertNotIn("cto", result.output)
            self.assertNotIn("doc-draft", result.output)
            self.assertEqual(_sha(db), before)

    def test_preview_command_skips_stored_row(self):
        with tempfile.TemporaryDirectory() as folder:
            md = _file(folder, HEADER + ROW + "\n" + OTHER + "\n")
            report = parse_timing_table(HEADER + ROW + "\n" + OTHER + "\n")
            db = _db(folder, (report.rows[1].import_key,))
            result = CliRunner().invoke(_app(), ["timing", "import", md, "--db", db])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("would add 1 rows, skip 1 rows already imported", result.output)

    def test_default_database_comes_from_the_data_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            md = _file(folder, HEADER + ROW + "\n")
            key = parse_timing_table(HEADER + ROW + "\n").rows[0].import_key
            data_dir = Path(folder, "data")
            data_dir.mkdir()
            _db(str(data_dir), (key,), name="kompany.db")
            with mock.patch.dict(os.environ, {"KOMPANY_DATA_DIR": str(data_dir)}):
                result = CliRunner().invoke(_app(), ["timing", "import", md])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("would add 0 rows, skip 1 rows already imported", result.output)

    def test_missing_database_fails_without_creating_it(self):
        with tempfile.TemporaryDirectory() as folder:
            md = _file(folder, HEADER + ROW + "\n")
            db = os.path.join(folder, "missing.sqlite")
            result = CliRunner().invoke(_app(), ["timing", "import", md, "--db", db])
            self.assertEqual(result.exit_code, 1)
            self.assertIn("cannot open the timing database read-only", result.output)
            self.assertFalse(os.path.exists(db))

    def test_writing_is_not_enabled_yet(self):
        with tempfile.TemporaryDirectory() as folder:
            md = _file(folder, HEADER + ROW + "\n")
            db = _db(folder)
            before = _sha(db)
            result = CliRunner().invoke(
                _app(), ["timing", "import", md, "--db", db, "--no-dry-run"]
            )
            self.assertEqual(result.exit_code, 2)
            self.assertIn("Writing is not enabled yet", result.output)
            self.assertEqual(_sha(db), before)


if __name__ == "__main__":
    unittest.main()
