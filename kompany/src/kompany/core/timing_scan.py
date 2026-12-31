"""Fixed scan for imported timing rows.

Every cell that the importer would store, and the raw table line itself, go
through :func:`scan_hits`. Any hit rejects the whole row. The scan reports
only category names, never the matched text, so callers cannot print or log
what was found.

The list holds generic, publicly known formats only:

* key-like prefixes and markers (well-known token prefixes, PEM headers,
  password and token assignments, bearer headers);
* addresses: IPv4 and IPv6 (parsed with :mod:`ipaddress`, so clock times such
  as ``00:28:05`` are not mistaken for IPv6), tailnet host names, email
  addresses and http(s) URLs;
* local paths (home directories, ``~/`` and Windows drive paths);
* long opaque runs: 20 or more hex, base64 or url-safe characters in a row;
* money: a number next to a currency symbol or code.

It is deliberately broad: rejecting an innocent row is acceptable, storing a
sensitive one is not.
"""

from __future__ import annotations

import ipaddress
import re

# Category names. They describe the rule, never the matched text.
KEY_LIKE = "key_like"
IP_ADDRESS = "ip_address"
TAILNET_NAME = "tailnet_name"
EMAIL = "email"
URL = "url"
LOCAL_PATH = "local_path"
LONG_RUN = "long_run"
MONEY = "money"

ALL_CATEGORIES = frozenset(
    {KEY_LIKE, IP_ADDRESS, TAILNET_NAME, EMAIL, URL, LOCAL_PATH, LONG_RUN, MONEY}
)

# A prefix only counts at the start of a token, so ordinary words that
# happen to contain the letters (for example "task-") do not match.
_TOKEN_START = r"(?<![A-Za-z0-9])"

# The prefixes are assembled from parts so that this file holds no literal
# that a scanner (including this one) would flag.
_KEY_PATTERNS = (
    re.compile(_TOKEN_START + "ts" + "key-", re.IGNORECASE),
    re.compile(_TOKEN_START + "s" + "k-[A-Za-z0-9_-]"),
    re.compile(_TOKEN_START + "gh" + "[pousr]_[A-Za-z0-9]"),
    re.compile(_TOKEN_START + "xo" + "x", re.IGNORECASE),
    re.compile(_TOKEN_START + "A" + "[KS]IA"),
    re.compile("-" * 5 + r"\s*BEGIN", re.IGNORECASE),
    re.compile(r"(?:pass" + r"word|passwd|tok" + r"en|secret|api[_-]?key)\s*[=:]", re.IGNORECASE),
    re.compile(r"\bBearer\s", re.IGNORECASE),
    # A name ending in KEY or PASS carrying a value (for example DB_KEY=...).
    re.compile(
        r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9_.-]*(?:KEY|PASS(?:WORD|WD)?)\s*[=:]",
        re.IGNORECASE,
    ),
    # Environment file names such as .env or .env.local.
    re.compile(r"\.env\b", re.IGNORECASE),
)

_TAILNET = re.compile(r"[A-Za-z0-9-]+\.ts\.net\b", re.IGNORECASE)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_URL = re.compile(r"https?://", re.IGNORECASE)
_LOCAL_PATH = re.compile(r"/home/|/Users/|/proc/|/var/log/|~/|(?<![A-Za-z0-9])[A-Za-z]:\\")
_LONG_RUN = re.compile(r"[A-Za-z0-9+/=_-]{20,}")
_MONEY = re.compile(
    r"[€$£]\s*\d"
    r"|\d\s*[km]?\s*[€$£]"
    r"|\d\s*[km]?\s*(?:kr|sek|eur|usd)\b"
    r"|\b(?:kr|sek|eur|usd)[.:]?\s*\d",
    re.IGNORECASE,
)

# Tokens for the IP check: split on whitespace and common punctuation.
_IP_SPLIT = re.compile(r"[\s,;()\[\]{}<>|\"'`=]+")
_IPV4_WITH_PORT = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3}):\d{1,5}$")
# Address-shaped parts inside a longer word ("ip:...", "user@...", "**...**").
# These only pick candidates; ``ipaddress`` still decides.
_IPV4_PART = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d])")
_IPV6_PART = re.compile(r"[0-9A-Fa-f:.]+")


def _parses_as_ip(candidate: str) -> bool:
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return False
    return True


def _token_is_ip(token: str) -> bool:
    if not token or not any(ch.isdigit() or ch == ":" for ch in token):
        return False
    # Drop a CIDR suffix such as "/24".
    if "/" in token:
        token = token.split("/", 1)[0]
    candidates = {token, token.strip("."), token.rstrip(".:")}
    for candidate in list(candidates):
        port = _IPV4_WITH_PORT.match(candidate)
        if port:
            candidates.add(port.group(1))
    return any(c and _parses_as_ip(c) for c in candidates)


def _has_ip(text: str) -> bool:
    if any(_token_is_ip(tok) for tok in _IP_SPLIT.split(text)):
        return True
    if any(_parses_as_ip(part) for part in _IPV4_PART.findall(text)):
        return True
    return any(
        part.count(":") >= 2
        and any(ch.isdigit() for ch in part)
        and (_token_is_ip(part) or _parses_as_ip(part.removeprefix(":")))
        for part in _IPV6_PART.findall(text)
    )


def scan_hits(text: str) -> frozenset[str]:
    """Return the category names that ``text`` matches; empty when clean.

    Only names from :data:`ALL_CATEGORIES` are returned, never any part of
    ``text``.
    """
    if not text:
        return frozenset()
    hits: set[str] = set()
    if any(p.search(text) for p in _KEY_PATTERNS):
        hits.add(KEY_LIKE)
    if _has_ip(text):
        hits.add(IP_ADDRESS)
    if _TAILNET.search(text):
        hits.add(TAILNET_NAME)
    if _EMAIL.search(text):
        hits.add(EMAIL)
    if _URL.search(text):
        hits.add(URL)
    if _LOCAL_PATH.search(text):
        hits.add(LOCAL_PATH)
    if _LONG_RUN.search(text):
        hits.add(LONG_RUN)
    if _MONEY.search(text):
        hits.add(MONEY)
    return frozenset(hits)


def is_sensitive(*texts: str) -> bool:
    """True when any of ``texts`` matches the scan."""
    return any(scan_hits(t) for t in texts)
