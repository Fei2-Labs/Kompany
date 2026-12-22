"""Contract checks for `MemoryStore` implementations.

Each check takes a zero-argument factory returning a fresh, empty `MemoryStore`.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Callable

from ..memory import MemoryRecord, MemoryScope, MemoryStore, Provenance, ScopeKind, Visibility
from ._fixtures import T0, check

MemoryStoreFactory = Callable[[], MemoryStore]

WORKSPACE = MemoryScope(kind=ScopeKind.WORKSPACE, key="w1")
PROJECT = MemoryScope(kind=ScopeKind.PROJECT, key="p1")
OTHER_PROJECT = MemoryScope(kind=ScopeKind.PROJECT, key="p2")
ROLE = MemoryScope(kind=ScopeKind.ROLE, key="cfo")
AGENT = MemoryScope(kind=ScopeKind.AGENT, key="a1")


def _record(key: str, scope: MemoryScope, *, author: str = "a1", visibility=Visibility.SHARED,
            content: str = "") -> MemoryRecord:
    return MemoryRecord(
        id=f"m-{key}", scope=scope, content=content or f"fact {key}",
        provenance=Provenance(author_id=author, source="contract-kit", recorded_at=T0),
        visibility=visibility, idempotency_key=key,
    )


def _ids(records) -> set[str]:
    return {r.id for r in records}


def check_put_is_idempotent(factory: MemoryStoreFactory) -> None:
    store = factory()
    check(store.put(_record("k1", PROJECT)) is True, "first put must be stored")
    check(store.put(_record("k1", PROJECT, content="changed")) is False, "same key must not store twice")
    found = store.recall(scopes={PROJECT}, reader_id="a1")
    check(len(found) == 1 and found[0].content == "fact k1", "the first record for a key wins")


def check_out_of_scope_memory_is_never_returned(factory: MemoryStoreFactory) -> None:
    store = factory()
    every_scope = (WORKSPACE, PROJECT, OTHER_PROJECT, ROLE, AGENT)
    for n, scope in enumerate(every_scope):
        store.put(_record(f"k{n}", scope, content="budget"))
    for held in every_scope:
        found = store.recall(scopes={held}, reader_id="a1", text="budget")
        check(_ids(found) == {f"m-k{every_scope.index(held)}"}, f"holding {held} must recall only {held} records")
    check(len(store.recall(scopes=set(), reader_id="a1")) == 0, "no scopes recalls nothing")
    pair = store.recall(scopes={PROJECT, ROLE}, reader_id="a1")
    check(_ids(pair) == {"m-k1", "m-k3"}, "a scope held implies no other scope, not even a parent")
    same_key_other_kind = MemoryScope(kind=ScopeKind.ROLE, key="p1")
    check(len(store.recall(scopes={same_key_other_kind}, reader_id="a1")) == 0,
          "scope kind is part of the scope: role 'p1' is not project 'p1'")


def check_private_memory_is_author_only(factory: MemoryStoreFactory) -> None:
    store = factory()
    store.put(_record("shared", PROJECT))
    store.put(_record("mine", PROJECT, author="a1", visibility=Visibility.PRIVATE))
    check(_ids(store.recall(scopes={PROJECT}, reader_id="a1")) == {"m-shared", "m-mine"}, "the author sees it")
    check(_ids(store.recall(scopes={PROJECT}, reader_id="a2")) == {"m-shared"},
          "a private record is hidden from other readers even inside its scope")


def check_private_memory_never_leaks_across_scopes(factory: MemoryStoreFactory) -> None:
    store = factory()
    for n, scope in enumerate((WORKSPACE, PROJECT, OTHER_PROJECT, ROLE, AGENT)):
        store.put(_record(f"priv{n}", scope, author="a1", visibility=Visibility.PRIVATE))
    for n, held in enumerate((WORKSPACE, PROJECT, OTHER_PROJECT, ROLE, AGENT)):
        found = store.recall(scopes={held}, reader_id="a1")
        check(_ids(found) == {f"m-priv{n}"},
              f"being the author does not widen scope: holding {held} must recall only its own records")
    check(len(store.recall(scopes=set(), reader_id="a1")) == 0, "an author with no scopes recalls nothing, not even their own")
    check(_ids(store.recall(scopes={PROJECT}, reader_id="a2")) == set(), "other readers see no private records")


def check_recall_filters_orders_and_limits(factory: MemoryStoreFactory) -> None:
    store = factory()
    for n in range(5):
        record = MemoryRecord(
            id=f"m{n}", scope=PROJECT, content=f"Note {n}{' Pricing' if n % 2 else ''}",
            provenance=Provenance(author_id="a1", source="contract-kit", recorded_at=T0 + timedelta(minutes=n)),
            visibility=Visibility.SHARED, idempotency_key=f"k{n}",
        )
        store.put(record)
    newest = store.recall(scopes={PROJECT}, reader_id="a1", limit=2)
    check([r.id for r in newest] == ["m4", "m3"], "recall is newest first and honours the limit")
    found = store.recall(scopes={PROJECT}, reader_id="a1", text="pricing")
    check(_ids(found) == {"m1", "m3"}, "text filter is a case-insensitive substring match")


MEMORY_STORE_CHECKS: dict[str, Callable[[MemoryStoreFactory], None]] = {
    fn.__name__.removeprefix("check_"): fn
    for fn in (
        check_put_is_idempotent,
        check_out_of_scope_memory_is_never_returned,
        check_private_memory_is_author_only,
        check_private_memory_never_leaks_across_scopes,
        check_recall_filters_orders_and_limits,
    )
}
