# #210 ledger reversals after 0.1.41: `state/merge_company.py` and `company.py`

**Must before release.** `kompany/src/kompany/state/merge_company.py` and
`kompany/src/kompany/core/engine_parts/company.py` belong to 0.1.41. The
0.1.41 branch edits the same files and does not carry `reverses_id` /
`rebooks_id`. When #210 lands after 0.1.41, apply the changes below on top of
the 0.1.41 versions and keep the tests `kompany/tests/test_merge_ledger_links.py`
and `kompany/tests/test_ledger_reversal_sums.py` (already added on
`clarezoe/0142-reversal`).

## 1. `state/merge_company.py`: reversal links follow their rows

Without the change, `_merge_logs` copies ledger rows by content and leaves
`reverses_id` / `rebooks_id` unchanged. Ids are per-machine, so after
`kompany merge` a reversal points at a foreign row or an unrelated local row.

The change:

- Uses one key for ledger rows (`LOG_TABLES["ledger"]`: timestamp, amount,
  description, category, run_id, project_id, external_id) for both ordinary
  row matching and link matching. Ordinary rows pair in id order, so rows on
  another project stay distinct and two identical rows keep their
  multiplicity.
- Maps every link (`reverses_id`, `rebooks_id`) from the source id to the
  merged id; a link whose row is not in the merge refuses with
  `MergeRefused`.
- Refuses when both sides reversed the same row beyond its amount.
- Remaps ledger ids (`ledger_id`, `rebooks_id`, `reversal_ledger_id`,
  `reversal_ledger_ids`, `rows[].id`) in approval cards from the source,
  pending, snoozed and resolved.

```diff
diff --git a/kompany/src/kompany/state/merge_company.py b/kompany/src/kompany/state/merge_company.py
index 9dcc0d4..fb388ff 100644
--- a/kompany/src/kompany/state/merge_company.py
+++ b/kompany/src/kompany/state/merge_company.py
@@ -15,7 +15,10 @@ deleted or rewritten):
   id.
 * **Ledger / audit**: append-only logs with autoincrement ids — rows are
   matched on their content tuple, not the id; after the union the ledger's
-  ``balance_after`` chain is recomputed in timestamp order.
+  ``balance_after`` chain is recomputed in timestamp order. Rows that point
+  at another ledger row (``reverses_id``, ``rebooks_id``) follow it to its
+  new id; a pointer without its row, or reversals that together exceed the
+  original, refuse the whole merge.
 * **Never merged**: ``credential_vault`` (different vault keys), lane
   leases, replay caches, agent status, per-machine caches. Listed in the
   report as skipped.
@@ -25,6 +28,7 @@ deleted or rewritten):
 
 from __future__ import annotations
 
+import json
 import shutil
 import sqlite3
 import tempfile
@@ -68,7 +72,12 @@ KEYED_TABLES: dict[str, str | None] = {
 }
 # Append-only logs with autoincrement ids: dedupe on these columns.
 LOG_TABLES: dict[str, tuple[str, ...]] = {
-    "ledger": ("timestamp", "amount", "description", "category", "run_id"),
+    # Ledger rows are matched on the same tuple ``_merge_ledger`` uses to map
+    # the ids that reversals and rebookings point at.
+    "ledger": (
+        "timestamp", "amount", "description", "category", "run_id",
+        "project_id", "external_id",
+    ),
     "audit_log": ("timestamp", "event_type", "action", "run_id", "agent_role"),
     "daemon_ticks": ("created_at", "run_id"),
     # INTEGER PRIMARY KEY tables: ids are per-machine counters, so match on
@@ -261,7 +270,11 @@ def _merge_memories(conn: sqlite3.Connection, report: MergeReport) -> None:
 
 
 def _merge_logs(conn: sqlite3.Connection, report: MergeReport) -> None:
+    if "ledger" in _tables(conn, "other") and "ledger" in _tables(conn, "main"):
+        _merge_ledger(conn, report)
     for table, key in LOG_TABLES.items():
+        if table == "ledger":
+            continue
         if table not in _tables(conn, "other") or table not in _tables(conn, "main"):
             continue
         cols = [c for c in _cols(conn, table, "other") if c in _cols(conn, table) and c != "id"]
@@ -277,6 +290,147 @@ def _merge_logs(conn: sqlite3.Connection, report: MergeReport) -> None:
             report.inserted[table] = cur.rowcount
 
 
+def _merge_ledger(conn: sqlite3.Connection, report: MergeReport) -> None:
+    """Insert the source's ledger rows, mapping the ids that link to them.
+
+    Ordinary rows are paired with local rows on the ledger key
+    (``LOG_TABLES["ledger"]``), in id order, and the extra source rows are
+    inserted. A link
+    (``reverses_id``, ``rebooks_id``) always points at an older row, so id
+    order resolves chains; a link without its row refuses the merge.
+    """
+    cols = [c for c in _cols(conn, "ledger", "other") if c in _cols(conn, "ledger") and c != "id"]
+    links = ("reverses_id", "rebooks_id")
+    key = [k for k in LOG_TABLES["ledger"] if k in cols]
+    ids: dict[int, int] = {}
+
+    def insert_row(values: dict[str, Any]) -> int:
+        return conn.execute(
+            f"INSERT INTO main.ledger ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
+            tuple(values[c] for c in cols),
+        ).lastrowid
+
+    # Ordinary rows: pair source rows with local rows of the same key in
+    # order; insert the rest. Two identical rows keep their multiplicity.
+    main_by_key: dict[tuple[Any, ...], list[int]] = {}
+    for row in conn.execute(
+        f"SELECT id, {', '.join(key)} FROM main.ledger "
+        "WHERE reverses_id IS NULL AND rebooks_id IS NULL ORDER BY id"
+    ).fetchall():
+        main_by_key.setdefault(tuple(row[k] for k in key), []).append(row["id"])
+    inserted = 0
+    for row in conn.execute(
+        f"SELECT id, {', '.join(cols)} FROM other.ledger "
+        "WHERE reverses_id IS NULL AND rebooks_id IS NULL ORDER BY id"
+    ).fetchall():
+        values = {c: row[c] for c in cols}
+        matches = main_by_key.get(tuple(values[k] for k in key))
+        if matches:
+            ids[row["id"]] = matches.pop(0)
+        else:
+            ids[row["id"]] = insert_row(values)
+            inserted += 1
+
+    def missing(target: int) -> MergeRefused:
+        return MergeRefused(
+            f"ledger row {target} of the source is reversed or booked again, "
+            "but the row itself is not in the merge"
+        )
+
+    # Linked rows: map their targets, dedupe, insert in id order.
+    pending = [
+        (row["id"], {c: row[c] for c in cols})
+        for row in conn.execute(
+            f"SELECT id, {', '.join(cols)} FROM other.ledger "
+            "WHERE reverses_id IS NOT NULL OR rebooks_id IS NOT NULL ORDER BY id"
+        ).fetchall()
+    ]
+    while pending:
+        still: list[tuple[int, dict[str, Any]]] = []
+        for source_id, values in pending:
+            targets = [values[k] for k in links if values[k] is not None]
+            if not all(t in ids for t in targets):
+                still.append((source_id, values))
+                continue
+            values = dict(values)
+            for link in links:
+                if values[link] is not None:
+                    values[link] = ids[values[link]]
+            mine = conn.execute(
+                "SELECT id FROM main.ledger WHERE reverses_id IS ? AND rebooks_id IS ? "
+                "AND external_id IS ?",
+                (values["reverses_id"], values["rebooks_id"], values["external_id"]),
+            ).fetchone()
+            if mine is None:
+                try:
+                    new_id = insert_row(values)
+                except sqlite3.IntegrityError as exc:
+                    raise MergeRefused(
+                        f"both sides booked the same receipt again: {exc}"
+                    ) from exc
+                inserted += 1
+                ids[source_id] = new_id
+            else:
+                ids[source_id] = mine["id"]
+        if len(still) == len(pending):
+            missing_id = next(
+                t for _, values in still for t in
+                (values[k] for k in links if values[k] is not None) if t not in ids
+            )
+            raise missing(missing_id)
+        pending = still
+    if inserted:
+        report.inserted["ledger"] = report.inserted.get("ledger", 0) + inserted
+    # Both sides may have reversed (or refunded) the same row.
+    over = conn.execute(
+        """SELECT m.id FROM main.ledger m WHERE m.reverses_id IS NULL AND ABS(m.amount) + 0.005 <
+             (SELECT COALESCE(SUM(ABS(r.amount)), 0) FROM main.ledger r WHERE r.reverses_id = m.id)
+             + CASE WHEN m.category = 'income' AND m.external_id IS NOT NULL THEN
+                 (SELECT COALESCE(SUM(-f.amount), 0) FROM main.ledger f
+                  LEFT JOIN main.ledger o ON o.id = f.reverses_id
+                  WHERE f.project_id = m.project_id
+                    AND COALESCE(o.refund_of, f.refund_of) = m.external_id) ELSE 0 END
+             AND EXISTS (SELECT 1 FROM main.ledger r WHERE r.reverses_id = m.id)"""
+    ).fetchone()
+    if over is not None:
+        raise MergeRefused(f"both sides reversed ledger row {over[0]}: together more than its amount")
+    # Cards that name source ledger ids: waiting ones must map, resolved ones
+    # map when their row is in the merge.
+    for card_id, status, raw in conn.execute(
+        "SELECT o.id, o.status, o.payload FROM other.approval_requests o "
+        "WHERE o.action_type IN ('ledger_reversal', 'paid_expense', 'founder_repayment') "
+        "AND o.payload IS NOT NULL"
+    ).fetchall():
+        payload = json.loads(raw or "{}")
+        strict = status in ("pending", "snoozed")
+
+        def remap(value: Any) -> Any:
+            if value in ids:
+                return ids[value]
+            if strict:
+                raise missing(value)
+            return value
+
+        changed = False
+        for key_name in ("ledger_id", "rebooks_id", "reversal_ledger_id"):
+            if payload.get(key_name) is not None:
+                payload[key_name] = remap(payload[key_name])
+                changed = True
+        if payload.get("reversal_ledger_ids"):
+            payload["reversal_ledger_ids"] = [remap(v) for v in payload["reversal_ledger_ids"]]
+            changed = True
+        for named in payload.get("rows") or []:
+            if named.get("id") is not None:
+                named["id"] = remap(named["id"])
+                changed = True
+        if changed:
+            # Only a card both sides hold unchanged, or that was just copied.
+            conn.execute(
+                "UPDATE main.approval_requests SET payload = ? WHERE id = ? AND payload IS ?",
+                (json.dumps(payload), card_id, raw),
+            )
+
+
 def _recompute_ledger(conn: sqlite3.Connection) -> int:
     """Rebuild balance_after in chronological order (ids from both sides interleave)."""
     rows = conn.execute("SELECT id, amount FROM main.ledger ORDER BY timestamp, id").fetchall()
```

If `rebooks_id` is not in the target branch's ledger schema, keep the
`reverses_id` half of the change and drop the `rebooks_id` conditions and
columns.

## 2. `core/engine_parts/company.py`: a refund after its reversal books again

`refund_revenue` returned `created: false` with the old reversed refund row
when its key was used again (the default `<order>:refund` key or a reused
`refund_id`). The refund became invisible.

The change walks the `rebooks_id` chain under the key: a standing refund row
(`open_amount > 0`) still makes the call idempotent; once the tail is
reversed to zero, the next refund books a new row keyed
`<key>:rebook:<tail id>` with `rebooks_id` pointing at the reversed row.

```diff
diff --git a/kompany/src/kompany/core/engine_parts/company.py b/kompany/src/kompany/core/engine_parts/company.py
index 4b28ee1..573a6b0 100644
--- a/kompany/src/kompany/core/engine_parts/company.py
+++ b/kompany/src/kompany/core/engine_parts/company.py
@@ -6,24 +6,29 @@ Extracted verbatim from core/engine.py (ADR-0003 split).
 from __future__ import annotations
 
 
-from datetime import UTC, datetime
+from datetime import UTC, datetime, timedelta
 
 from kompany.state.models import LedgerCategory
 
 
 def ledger_stamp(occurred_at: str | None) -> str | None:
-    """ISO 8601 time to the ledger's UTC ``timestamp`` format."""
+    """ISO 8601 time to the ledger's UTC ``timestamp`` format.
+
+    Money on the ledger has already moved, so a time in the future is
+    refused; one day is left for time zones."""
     if not occurred_at:
         return None
     try:
         parsed = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
-    except ValueError as exc:
+        if parsed.tzinfo is not None:
+            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
+    except (ValueError, OverflowError) as exc:
         raise ValueError(
             f"occurred_at {occurred_at!r} is not a valid ISO 8601 timestamp"
         ) from exc
-    if parsed.tzinfo is not None:
-        parsed = parsed.astimezone(UTC)
-    return parsed.strftime("%Y-%m-%d %H:%M:%S")
+    if parsed > datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1):
+        raise ValueError(f"occurred_at {occurred_at!r} is in the future")
+    return parsed.isoformat(sep=" ", timespec="seconds")
 
 
 class CompanyLifecycleMixin:
@@ -241,42 +246,62 @@ class CompanyLifecycleMixin:
         remaining un-refunded value of the order and may never exceed it.
         Idempotent per ``(project, refund key)`` where the key is
         ``<order>:refund`` or ``<order>:refund:<refund_id>`` (use
-        ``refund_id`` for partial refunds of one order).
+        ``refund_id`` for partial refunds of one order). Once a refund row
+        is reversed to zero, the next refund under the same key books a new
+        row that points at it with ``rebooks_id``.
         """
-        original = self.ledger.find_by_external_id(project_id, external_id)
-        if original is None or original["category"] != LedgerCategory.INCOME.value \
-                or original["amount"] <= 0:
-            raise ValueError(
-                f"No booked order {external_id!r} on project {project_id!r}"
-            )
-        key = f"{external_id}:refund" + (f":{refund_id}" if refund_id else "")
-        existing = self.ledger.find_by_external_id(project_id, key)
-        if existing:
-            return {"created": False, "entry": existing,
-                    "budget": self.project_budget(project_id)}
-        row = self.db.execute(
-            "SELECT COALESCE(SUM(-amount), 0.0) AS n FROM ledger "
-            "WHERE project_id = ? AND refund_of = ?",
-            (project_id, external_id),
-        ).fetchone()
-        remaining = float(original["amount"]) - float(row["n"] or 0.0)
-        value = remaining if amount is None else amount
-        if value <= 0:
-            raise ValueError("refund amount must be > 0 (order already fully refunded)")
-        if value > remaining + 0.005:
-            raise ValueError(
-                f"Refund €{value:.2f} exceeds the unrefunded €{remaining:.2f} "
-                f"of order {external_id}"
+        # Limit and booking in one transaction, so no other refund or reversal
+        # of this order lands in between.
+        with self.db.write_transaction():
+            original = self.ledger.find_by_external_id(project_id, external_id)
+            if original is None or original["category"] != LedgerCategory.INCOME.value \
+                    or original["amount"] <= 0:
+                raise ValueError(
+                    f"No booked order {external_id!r} on project {project_id!r}"
+                )
+            key = f"{external_id}:refund" + (f":{refund_id}" if refund_id else "")
+            tail = self._refund_tail(project_id, key)
+            if tail is not None and self.ledger.open_amount(tail) > 1e-9:
+                return {"created": False, "entry": tail,
+                        "budget": self.project_budget(project_id)}
+            # Less earlier refunds and reversals (#210) of this order.
+            remaining = self.ledger.open_amount(original)
+            value = remaining if amount is None else amount
+            if value > remaining + 0.005:
+                raise ValueError(
+                    f"Refund €{value:.2f} exceeds the unrefunded €{remaining:.2f} "
+                    f"of order {external_id}"
+                )
+            value = min(value, remaining)
+            if value <= 1e-9:
+                raise ValueError("refund amount must be > 0 (order already fully refunded or reversed)")
+            return self._book_income(
+                project_id, -abs(value), description or f"Refund of order {external_id}",
+                key if tail is None else f"{key}:rebook:{tail['id']}",
+                source, currency, original_amount, occurred_at,
+                refund_of=external_id,
+                rebooks_id=tail["id"] if tail else None,
             )
-        return self._book_income(
-            project_id, -abs(value), description or f"Refund of order {external_id}",
-            key, source, currency, original_amount, occurred_at,
-            refund_of=external_id,
-        )
+
+    def _refund_tail(self, project_id: str, key: str) -> dict | None:
+        """The last refund row booked under ``key``: the original row or its
+        latest rebooking after an earlier one was reversed."""
+        row = self.ledger.find_by_external_id(project_id, key)
+        if row is None:
+            return None
+        while True:
+            nxt = self.db.execute(
+                "SELECT * FROM ledger WHERE project_id = ? AND rebooks_id = ? "
+                "ORDER BY id LIMIT 1",
+                (project_id, row["id"]),
+            ).fetchone()
+            if nxt is None:
+                return row
+            row = dict(nxt)
 
     def _book_income(
         self, project_id, amount, description, external_id, source,
-        currency, original_amount, occurred_at, refund_of,
+        currency, original_amount, occurred_at, refund_of, rebooks_id=None,
     ) -> dict:
         if self.projects.get(project_id) is None:
             raise ValueError(f"Unknown project {project_id!r}")
@@ -301,6 +326,7 @@ class CompanyLifecycleMixin:
             original_amount=original_amount,
             refund_of=refund_of,
             timestamp=stamp,
+            rebooks_id=rebooks_id,
         )
         if created:
             self.audit.record(
```

Note: the refund limit / reversal-aware `open_amount` part of this diff is
also from #210; keep it together with the rebooking change.

## Tests

```sh
cd kompany && .venv/bin/python -m pytest tests/test_merge_ledger_links.py tests/test_ledger_reversal_sums.py -q
```

They are red on the 0.1.41 files without these changes and green with them.
