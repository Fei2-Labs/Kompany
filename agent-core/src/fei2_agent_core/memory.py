"""MemoryRecord and MemoryStore: scoped, attributed memory that never leaks across scopes."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import AbstractSet, Protocol, Sequence

from ._validation import require_text, require_utc


class ScopeKind(StrEnum):
    WORKSPACE = "workspace"
    PROJECT = "project"
    ROLE = "role"
    AGENT = "agent"


@dataclass(frozen=True, slots=True, kw_only=True)
class MemoryScope:
    """One memory bucket, e.g. project "p1". Hashable; scopes do not imply each other."""

    kind: ScopeKind
    key: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ScopeKind):
            raise ValueError("MemoryScope.kind must be a ScopeKind")
        require_text(self.key, "MemoryScope.key")


class Visibility(StrEnum):
    SHARED = "shared"  # readable by anyone holding the record's scope
    PRIVATE = "private"  # readable only by the author, even within the scope


@dataclass(frozen=True, slots=True, kw_only=True)
class Provenance:
    """Who recorded a memory, from what, and when."""

    author_id: str
    source: str
    recorded_at: datetime

    def __post_init__(self) -> None:
        require_text(self.author_id, "Provenance.author_id")
        require_text(self.source, "Provenance.source")
        require_utc(self.recorded_at, "Provenance.recorded_at")


@dataclass(frozen=True, slots=True, kw_only=True)
class MemoryRecord:
    """A remembered fact.

    Invariant: has exactly one scope, provenance and visibility, and an
    idempotency key; storing the same key twice keeps the first record.
    """

    id: str
    scope: MemoryScope
    content: str
    provenance: Provenance
    visibility: Visibility
    idempotency_key: str

    def __post_init__(self) -> None:
        require_text(self.id, "MemoryRecord.id")
        require_text(self.content, "MemoryRecord.content")
        require_text(self.idempotency_key, "MemoryRecord.idempotency_key")
        if not isinstance(self.scope, MemoryScope):
            raise ValueError("MemoryRecord.scope must be a MemoryScope")
        if not isinstance(self.provenance, Provenance):
            raise ValueError("MemoryRecord.provenance must be a Provenance")
        if not isinstance(self.visibility, Visibility):
            raise ValueError("MemoryRecord.visibility must be a Visibility")


class MemoryStore(Protocol):
    """Storage contract for memory.

    Rule: `recall` never returns a record outside `scopes` (the scopes the caller
    holds; none are implied), and never returns a PRIVATE record to anyone but its
    author. Empty `scopes` recalls nothing. `put` is idempotent by key.
    """

    def put(self, record: MemoryRecord) -> bool:
        """Store the record; False if its idempotency key was already stored."""

    def recall(
        self, *, scopes: AbstractSet[MemoryScope], reader_id: str, text: str = "", limit: int = 20
    ) -> Sequence[MemoryRecord]:
        """Newest first; `text` filters by case-insensitive substring."""


class InMemoryMemoryStore:
    """Reference `MemoryStore`: thread-safe, process-local."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, MemoryRecord] = {}  # idempotency key -> record

    def put(self, record: MemoryRecord) -> bool:
        with self._lock:
            if record.idempotency_key in self._records:
                return False
            self._records[record.idempotency_key] = record
            return True

    def recall(
        self, *, scopes: AbstractSet[MemoryScope], reader_id: str, text: str = "", limit: int = 20
    ) -> Sequence[MemoryRecord]:
        needle = text.lower()
        with self._lock:
            visible = [
                r
                for r in self._records.values()
                if r.scope in scopes
                and (r.visibility is Visibility.SHARED or r.provenance.author_id == reader_id)
                and needle in r.content.lower()
            ]
        visible.sort(key=lambda r: (r.provenance.recorded_at, r.id), reverse=True)
        return tuple(visible[: max(limit, 0)])
