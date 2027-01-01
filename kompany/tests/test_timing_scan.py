"""Tests for the fixed scan of imported timing rows.

Key-like strings are assembled at run time, so no key-like literal stands in
this file.
"""

import unittest

from tests import timing_samples as s

from kompany.core.timing_scan import (
    ALL_CATEGORIES,
    EMAIL,
    IP_ADDRESS,
    KEY_LIKE,
    LOCAL_PATH,
    LONG_RUN,
    MONEY,
    TAILNET_NAME,
    URL,
    is_sensitive,
    scan_hits,
)


class KeyLikeTest(unittest.TestCase):
    def test_each_key_format_hits(self):
        for name, text in s.key_like_samples().items():
            with self.subTest(name=name):
                self.assertIn(KEY_LIKE, scan_hits(text))

    def test_ordinary_words_do_not_hit(self):
        for text in ("task-run", "disk-check", "the boxes", "a token was rotated", "bearer"):
            with self.subTest(text=text):
                self.assertNotIn(KEY_LIKE, scan_hits(text))

    def test_env_file_names_hit(self):
        for name, text in s.env_file_samples().items():
            with self.subTest(name=name):
                self.assertIn(KEY_LIKE, scan_hits(text))


class AddressTest(unittest.TestCase):
    def test_ip_addresses(self):
        for name, text in s.address_samples().items():
            if name.startswith("ipv"):
                with self.subTest(name=name):
                    self.assertIn(IP_ADDRESS, scan_hits("host " + text + " down"))

    def test_times_are_not_addresses(self):
        for text in ("00:28:37", "00:28:05", "at:00:28:05", "12:30", "2000-01-01T00:28:05+01:00", "10:00-11:30", "4.2"):
            with self.subTest(text=text):
                self.assertNotIn(IP_ADDRESS, scan_hits(text))

    def test_tailnet_name(self):
        self.assertIn(TAILNET_NAME, scan_hits(s.tailnet_sample()))

    def test_email(self):
        self.assertIn(EMAIL, scan_hits(s.email_sample()))

    def test_urls(self):
        for scheme in ("http", "https"):
            with self.subTest(scheme=scheme):
                self.assertIn(URL, scan_hits(scheme + "://example.invalid/x"))


class OtherCategoriesTest(unittest.TestCase):
    def test_local_paths(self):
        for name, text in s.local_path_samples().items():
            with self.subTest(name=name):
                self.assertIn(LOCAL_PATH, scan_hits(text))

    def test_long_runs(self):
        for name, text in s.long_run_samples().items():
            with self.subTest(name=name):
                self.assertIn(LONG_RUN, scan_hits(text))

    def test_nineteen_characters_do_not_hit(self):
        self.assertNotIn(LONG_RUN, scan_hits("a" * 19))

    def test_money(self):
        for name, text in s.money_samples().items():
            with self.subTest(name=name):
                self.assertIn(MONEY, scan_hits(text))

    def test_numbers_without_currency_are_not_money(self):
        for text in ("1200 chars", "30 min", "4 kraken", "3 files"):
            with self.subTest(text=text):
                self.assertNotIn(MONEY, scan_hits(text))


class ResultShapeTest(unittest.TestCase):
    def test_clean_text_has_no_hits(self):
        self.assertEqual(scan_hits("2000-01-01 cto code-fix 3 files 10:00 10:30 30"), frozenset())
        self.assertEqual(scan_hits(""), frozenset())
        self.assertFalse(is_sensitive("plain", "words"))

    def test_only_category_names_are_returned(self):
        for text in s.all_hit_samples().values():
            hits = scan_hits(text)
            self.assertTrue(hits)
            self.assertLessEqual(hits, ALL_CATEGORIES)
            self.assertTrue(is_sensitive("clean", text))


if __name__ == "__main__":
    unittest.main()
