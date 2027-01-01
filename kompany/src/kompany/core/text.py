"""UTF-16 surrogate cleaning and grapheme-safe text truncation.

Tool results, model output and imported text can carry lone UTF-16
surrogates (``\\ud800``-``\\udfff``), for example when JavaScript cut an
emoji by UTF-16 units. Python keeps them in strings, but UTF-8 encode and
SQLite reject them (``UnicodeEncodeError: surrogates not allowed``), which
used to fail a whole task. Clean text where it enters the engine and guard
the database and outbound request boundaries with this one helper.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import unicodedata
from typing import Any, Iterable

log = logging.getLogger(__name__)

REPLACEMENT_CHAR = "\ufffd"
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_ZWJ = "\u200d"
_VS16 = "\ufe0f"
_SKIN_TONE_RANGE = (0x1F3FB, 0x1F3FF)
_TAG_RANGE = (0xE0020, 0xE007F)
_RI_RANGE = (0x1F1E6, 0x1F1FF)


def _clean(text: str, where: str) -> str:
    """Join valid surrogate pairs, replace lone surrogates, log the location."""
    if not text or text.isascii() or _SURROGATE_RE.search(text) is None:
        return text
    out: list[str] = []
    joined = 0
    replaced = 0
    i = 0
    size = len(text)
    while i < size:
        ch = text[i]
        code = ord(ch)
        if 0xD800 <= code <= 0xDBFF:
            if i + 1 < size and 0xDC00 <= ord(text[i + 1]) <= 0xDFFF:
                low = ord(text[i + 1])
                out.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                joined += 1
                i += 2
                continue
            out.append(REPLACEMENT_CHAR)
            replaced += 1
        elif 0xDC00 <= code <= 0xDFFF:
            out.append(REPLACEMENT_CHAR)
            replaced += 1
        else:
            out.append(ch)
        i += 1
    if joined or replaced:
        log.warning(
            "text cleaned at %s: joined %d surrogate pair(s), replaced %d lone surrogate(s)",
            where, joined, replaced,
        )
    return "".join(out)


def clean_text(text: str, *, where: str = "unknown") -> str:
    """Return ``text`` as valid Unicode: join pairs, lone surrogates become U+FFFD."""
    if not isinstance(text, str):
        return text
    return _clean(text, where)


def clean_chunks(chunks: Iterable[str], *, sep: str = "", where: str = "unknown") -> str:
    """Join chunks first, then clean, so a pair split over two chunks survives."""
    return clean_text(sep.join(chunks), where=where)


def clean_value(value: Any, *, where: str = "unknown") -> Any:
    """Recursively clean strings in dicts, lists and tuples (for requests and params)."""
    if isinstance(value, str):
        return clean_text(value, where=where)
    if isinstance(value, dict):
        return {
            (clean_text(k, where=where) if isinstance(k, str) else k): clean_value(v, where=where)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [clean_value(v, where=where) for v in value]
    if isinstance(value, tuple):
        return tuple(clean_value(v, where=where) for v in value)
    return value


def _is_extend(ch: str) -> bool:
    code = ord(ch)
    if code == 0x200D or code == 0xFE0F:
        return True
    if _SKIN_TONE_RANGE[0] <= code <= _SKIN_TONE_RANGE[1]:
        return True
    if _TAG_RANGE[0] <= code <= _TAG_RANGE[1]:
        return True
    return unicodedata.category(ch) in ("Mn", "Mc", "Me")


def _is_regional_indicator(ch: str) -> bool:
    return _RI_RANGE[0] <= ord(ch) <= _RI_RANGE[1]


def _splits_cluster(text: str, index: int) -> bool:
    """True when cutting before ``text[index]`` would break a grapheme cluster."""
    left, right = text[index - 1], text[index]
    if left == _ZWJ or right == _ZWJ or _is_extend(right):
        return True
    if _is_regional_indicator(left) and _is_regional_indicator(right):
        run = 0
        pos = index - 1
        while pos >= 0 and _is_regional_indicator(text[pos]):
            run += 1
            pos -= 1
        return run % 2 == 1
    return False


def cut_text(text: str, limit: int, *, where: str = "unknown") -> str:
    """Clean ``text`` and keep at most ``limit`` code points, never inside a cluster."""
    cleaned = clean_text(text, where=where)
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned
    index = limit
    while index > 0 and _splits_cluster(cleaned, index):
        index -= 1
    return cleaned[:index]


def truncate_text(
    text: str, limit: int, *, suffix: str = "", where: str = "unknown"
) -> str:
    """Clean and grapheme-safe truncate; append ``suffix`` only when text is cut."""
    cleaned = clean_text(text, where=where)
    if len(cleaned) <= limit:
        return cleaned
    return cut_text(cleaned, limit, where=where) + suffix


def register_sqlite_text_adapter() -> None:
    """Last guard for every SQLite text bind, including direct connections."""
    sqlite3.register_adapter(str, _sqlite_text)


def _sqlite_text(value: str) -> str:
    return clean_text(value, where="sqlite.bind")


__all__ = [
    "REPLACEMENT_CHAR",
    "clean_chunks",
    "clean_text",
    "clean_value",
    "cut_text",
    "register_sqlite_text_adapter",
    "truncate_text",
]
