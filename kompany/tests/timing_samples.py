"""Invented samples for the scan tests, at least one for each format.

Key-like strings are assembled from parts at run time, so that no key-like
literal stands in any file. All values are invented.
"""

from __future__ import annotations

_FILL = "Ab3Xy9Qz"  # short, harmless filler; repeated only at run time


def _join(*parts: str) -> str:
    return "".join(parts)


def key_like_samples() -> dict[str, str]:
    return {
        "tailnet key": _join("ts", "key-", "auth-", _FILL),
        "secret key": _join("s", "k-", _FILL),
        "hub token": _join("gh", "p_", _FILL),
        "chat token": _join("xo", "xb-", "12-", _FILL),
        "access key id": _join("AK", "IA", "EXAMPLE"),
        "pem header": _join("-" * 5, "BEGIN PRIVATE KEY", "-" * 5),
        "password": _join("pass", "word=", "x"),
        "token": _join("tok", "en=", "x"),
        "bearer": _join("Bear", "er ", "x"),
        "key name": _join("DB_", "KEY=", "x"),
        "pass name": _join("DEMO_", "PASS=", "x"),
    }


def tailnet_sample() -> str:
    return _join("node", ".example", ".ts", ".net")


def email_sample() -> str:
    return _join("someone", "@", "example", ".invalid")


def address_samples() -> dict[str, str]:
    return {
        "ipv4": _join("192.0", ".2.10"),
        "ipv4 port": _join("192.0", ".2.10", ":8080"),
        "ipv4 in a word": _join("ip:", "192.0", ".2.10"),
        "ipv4 after a slash": _join("x/", "192.0", ".2.10"),
        "ipv4 range": _join("192.0", ".2.10-", "192.0", ".2.12"),
        "ipv4 bold": _join("**", "192.0", ".2.10", "**"),
        "ipv6": _join("2001:", "db8:", ":1"),
        "ipv6 link local": _join("fe80:", ":1"),
        "ipv6 in a word": _join("addr:", "2001:", "db8:", ":1"),
        "tailnet": tailnet_sample(),
        "email": email_sample(),
        "http": _join("http", "://example.invalid"),
        "https": _join("https", "://example.invalid"),
    }


def local_path_samples() -> dict[str, str]:
    return {
        "home": _join("/ho", "me/", "x/file"),
        "users": _join("/Us", "ers/", "x/file"),
        "tilde": _join("~", "/notes"),
        "tilde after a word": _join("in~", "/notes"),
        "windows": _join("C:", "\\", "work"),
        "proc": _join("/pr", "oc/", "1/environ"),
        "var log": _join("/var/", "log/", "auth.log"),
    }


def env_file_samples() -> dict[str, str]:
    return {
        "env": _join(".en", "v"),
        "env local": _join(".en", "v", ".local"),
        "named env": _join("demo", ".en", "v"),
    }


def long_run_samples() -> dict[str, str]:
    return {
        "hex": "0123456789abcdef" * 2,
        "base64": _join(_FILL * 3, "+/=="),
        "url-safe": _join(_FILL * 2, "_-", _FILL),
    }


def money_samples() -> dict[str, str]:
    return {
        "euro sign": _join("€", "12"),
        "euro after": _join("12", " €"),
        "dollar": _join("$", "5"),
        "kr": _join("40", " kr"),
        "sek": _join("40", " SEK"),
        "sek two spaces": _join("40", "  SEK"),
        "thousands": _join("12k", " EUR"),
        "eur": _join("EUR", " 12"),
        "usd": _join("7", " USD"),
    }


def all_hit_samples() -> dict[str, str]:
    samples: dict[str, str] = {}
    for group in (
        key_like_samples(),
        address_samples(),
        local_path_samples(),
        env_file_samples(),
        long_run_samples(),
        money_samples(),
    ):
        samples.update(group)
    return samples
