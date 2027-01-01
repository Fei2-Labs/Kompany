"""Keep real timing data out of this public repository (issue #211).

Two checks run over the repository:

* every Markdown timing table (the eight-column header), in any text file;
* every line of the timing feature's own tests and docs.

A date after 2000-12-31 or any hit of the fixed scan fails the test. Other
files are not checked: some of them hold example paths and addresses.
Findings name the file, the line and the category, never the text.
"""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from kompany.core.timing_import import iter_table_rows
from kompany.core.timing_scan import LONG_RUN, scan_hits
from tests import timing_samples as s

REPO_ROOT = Path(__file__).resolve().parents[2]
LAST_ALLOWED_DATE = date(2000, 12, 31)
LATE_DATE = "date_after_limit"
SKIPPED_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build", "target",
}
_DATE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_RUN = re.compile(r"[A-Za-z0-9+/=_-]{20,}")


@dataclass(frozen=True, order=True)
class Finding:
    """One problem: where it is and what kind. Holds no file content."""

    path: str
    line: int
    category: str


def _late_date(line: str) -> bool:
    for year, month, day in _DATE.findall(line):
        try:
            if date(int(year), int(month), int(day)) > LAST_ALLOWED_DATE:
                return True
        except ValueError:
            continue
    return False


def _categories(line: str) -> set[str]:
    found = set(scan_hits(line))
    if _late_date(line):
        found.add(LATE_DATE)
    return found


def check_tables(text: str, path: str = "") -> list[Finding]:
    """Findings for the timing tables in ``text``."""
    # A table in source code may stand in one string with written-out "\n".
    numbered = [
        (number, part)
        for number, line in enumerate(text.split("\n"), start=1)
        for part in line.split("\\n")
        if not line.strip() or part.strip(" \t\r\"'(),+")
    ]
    return [
        Finding(path, numbered[index - 1][0], category)
        for index, raw, _cells in iter_table_rows(part for _, part in numbered)
        for category in sorted(_categories(raw))
    ]


def check_own_file(text: str, path: str = "") -> list[Finding]:
    """Findings for every line of one of the feature's own files."""
    findings = []
    for number, line in enumerate(text.split("\n"), start=1):
        categories = _categories(line)
        # Long names without a digit are ordinary identifiers in code.
        if path.endswith(".py") and not any(
            any(ch.isdigit() for ch in run) for run in _RUN.findall(line)
        ):
            categories.discard(LONG_RUN)
        findings.extend(Finding(path, number, c) for c in sorted(categories))
    return findings


def is_own_file(path: str) -> bool:
    """Tests, test data and docs that carry ``timing`` in their path."""
    parts = Path(path).parts
    return ("tests" in parts or "docs" in parts) and "timing" in path.lower()


def check_folder(folder: str | Path) -> list[Finding]:
    findings: set[Finding] = set()
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in SKIPPED_DIRS]
        for name in files:
            full = os.path.join(root, name)
            path = os.path.relpath(full, folder)
            try:
                text = Path(full).read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue  # binary or unreadable
            findings.update(check_tables(text, path))
            if is_own_file(path):
                findings.update(check_own_file(text, path))
    return sorted(findings)


HEADER = (
    "| date | who | type | size | start | end | minutes | notes |\n"
    "|---|---|---|---|---|---|---|---|\n"
)
CLEAN = "| 2000-05-01 | cto | code-fix | 3 files | 10:00 | 10:30 | 30 | |\n"
LATE = "20" + "01-01-01"


class CheckTablesTest(unittest.TestCase):
    def test_clean_table(self):
        self.assertEqual(check_tables(HEADER + CLEAN), [])

    def test_late_date(self):
        text = HEADER + CLEAN.replace("2000-05-01", LATE)
        self.assertEqual(check_tables(text, "a.md"), [Finding("a.md", 3, LATE_DATE)])

    def test_late_date_inside_a_full_time(self):
        text = HEADER + CLEAN.replace("10:00", LATE + "T10:00:00+01:00")
        self.assertIn(LATE_DATE, {f.category for f in check_tables(text)})

    def test_last_allowed_date_is_fine(self):
        self.assertEqual(check_tables(HEADER + CLEAN.replace("2000-05-01", "2000-12-31")), [])

    def test_every_format_is_found_without_its_text(self):
        for name, value in s.all_hit_samples().items():
            with self.subTest(name=name):
                findings = check_tables(HEADER + CLEAN.replace("| |", f"| {value} |"))
                self.assertTrue(findings)
                self.assertEqual({f.line for f in findings}, {3})
                self.assertNotIn(value, repr(findings))

    def test_text_outside_timing_tables_is_ignored(self):
        text = f"{LATE} {s.email_sample()}\n| a | b |\n| {LATE} | x |\n"
        self.assertEqual(check_tables(text), [])

    def test_table_inside_source_code(self):
        bad = CLEAN.replace("2000-05-01", LATE)
        one_string = "X = " + repr(HEADER + bad)
        self.assertEqual(check_tables(one_string), [Finding("", 1, LATE_DATE)])
        many = "\n".join("    " + repr(line + "\n") for line in (HEADER + bad).splitlines())
        self.assertEqual(check_tables(many), [Finding("", 3, LATE_DATE)])


class CheckFolderTest(unittest.TestCase):
    def test_folder_walk(self):
        home = s.local_path_samples()["home"]
        files = {
            "clean.md": HEADER + CLEAN,
            "sub/bad.md": "intro\n\n" + HEADER + CLEAN.replace("| |", f"| {home} |"),
            "src/code.py": HEADER + CLEAN.replace("2000-05-01", LATE),
            "src/other.py": f"ROOT = '{home}'  # {LATE}\n",
            "tests/test_timing_x.py": f"\nROOT = '{home}'\n",
            "docs/timing.md": f"Since {LATE}\n",
            "node_modules/x.md": HEADER + CLEAN.replace("2000-05-01", LATE),
        }
        with tempfile.TemporaryDirectory() as folder:
            for name, text in files.items():
                target = Path(folder, name)
                target.parent.mkdir(exist_ok=True)
                target.write_text(text, encoding="utf-8")
            Path(folder, "binary.md").write_bytes(b"\xff\xfe")
            self.assertEqual(
                check_folder(folder),
                [
                    Finding("docs/timing.md", 1, LATE_DATE),
                    Finding("src/code.py", 3, LATE_DATE),
                    Finding("sub/bad.md", 5, "local_path"),
                    Finding("tests/test_timing_x.py", 2, "local_path"),
                ],
            )


class ThisRepositoryTest(unittest.TestCase):
    def test_this_repository_is_clean(self):
        # Guard against a wrong root, which would pass without checking.
        self.assertTrue((REPO_ROOT / "kompany" / "tests" / Path(__file__).name).is_file())
        self.assertEqual(check_folder(REPO_ROOT), [])


if __name__ == "__main__":
    unittest.main()
