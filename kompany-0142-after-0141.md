# #210 ledger reversals after 0.1.41: `state/merge_company.py`

**Must before release.** `kompany/src/kompany/state/merge_company.py` belongs to
0.1.41. The 0.1.41 branch (release-prep, items) edits the same file and does not
carry `reverses_id` / `rebooks_id`. When #210 lands after 0.1.41, apply the
change below on top of the 0.1.41 version of `state/merge_company.py` and keep
its test `kompany/tests/test_merge_ledger_links.py` (already added on
`clarezoe/0142-reversal`).

## What is wrong without it

`_merge_logs` copies ledger rows by content and leaves `reverses_id` unchanged.
Ids are per-machine, so after `kompany merge` a reversal can point at a row that
belongs to the source (`other`) database or to an unrelated local row. Its
original is then not reduced, and the reversal is lost from every sum.

## Exact change

Map every link (`reverses_id`, `rebooks_id`) from the source id to the id the
row has in the merged ledger. A reversal (or rebooking) whose original is not in
the merge refuses the whole merge with `MergeRefused`. Waiting approval cards
that name source row ids are mapped too. Both sides reversing the same row
together more than its amount also refuses.

Apply this diff to `kompany/src/kompany/state/merge_company.py` (on top of the
0.1.41 file; adjust line offsets, the hunks after `import json` and inside
`_merge_logs` do not overlap 0.1.41's `prepare_source` / `merge_company`
changes):

```diff
diff --git a/kompany/src/kompany/state/merge_company.py b/kompany/src/kompany/state/merge_company.py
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
@@ -269,12 +273,101 @@ def _merge_logs(conn: sqlite3.Connection, report: MergeReport) -> None:
         if not keycols:
             continue
         match = " AND ".join(f"m.{k} IS o.{k}" for k in keycols)
+        if table == "ledger":
+            # Ids in link columns are per-machine: _merge_ledger_links maps them.
+            match = f"{match}) AND (o.reverses_id IS NULL AND o.rebooks_id IS NULL"
         cur = conn.execute(
             f"INSERT INTO main.{table} ({', '.join(cols)}) SELECT {', '.join('o.' + c for c in cols)} "
             f"FROM other.{table} o WHERE NOT EXISTS (SELECT 1 FROM main.{table} m WHERE {match})"
         )
         if cur.rowcount:
             report.inserted[table] = cur.rowcount
+        if table == "ledger":
+            _merge_ledger_links(conn, report, cols)
+
+
+def _merge_ledger_links(conn: sqlite3.Connection, report: MergeReport, cols: list[str]) -> None:
+    """Insert the source's reversals and rebookings with mapped ids (#210)."""
+    same = ("timestamp", "amount", "description", "category", "run_id", "project_id", "external_id")
+    links = ("reverses_id", "rebooks_id")
+    ids: dict[int, int] = {}
+
+    def local_id(source_id: int) -> int:
+        """Where a row of the source is in the merged ledger."""
+        if source_id in ids:
+            return ids[source_id]
+        row = conn.execute(
+            f"SELECT {', '.join(same)} FROM other.ledger WHERE id = ? "
+            "AND reverses_id IS NULL AND rebooks_id IS NULL", (source_id,)
+        ).fetchone()
+        found = []
+        if row is not None:
+            where = " AND ".join(f"{c} IS ?" for c in same)
+            sql = "SELECT id FROM {}.ledger WHERE " + where + " AND reverses_id IS NULL AND rebooks_id IS NULL ORDER BY id"
+            # Rows equal in every column pair up in their order.
+            nth = [r[0] for r in conn.execute(sql.format("other"), tuple(row))].index(source_id)
+            found = [r[0] for r in conn.execute(sql.format("main"), tuple(row))][nth:]
+        if not found:
+            raise MergeRefused(
+                f"ledger row {source_id} of the source is reversed or booked again, "
+                "but the row itself is not in the merge"
+            )
+        ids[source_id] = found[0]
+        return found[0]
+
+    inserted = 0
+    # A link always points at an older row, so id order resolves chains.
+    for row in conn.execute(
+        f"SELECT id, {', '.join(cols)} FROM other.ledger "
+        "WHERE reverses_id IS NOT NULL OR rebooks_id IS NOT NULL ORDER BY id"
+    ).fetchall():
+        values = dict(zip(cols, tuple(row)[1:], strict=True))
+        for link in links:
+            if values[link] is not None:
+                values[link] = local_id(values[link])
+        mine = conn.execute(
+            "SELECT id FROM main.ledger WHERE reverses_id IS ? AND rebooks_id IS ? AND external_id IS ?",
+            (values["reverses_id"], values["rebooks_id"], values["external_id"]),
+        ).fetchone()
+        if mine is None:
+            try:
+                new_id = conn.execute(
+                    f"INSERT INTO main.ledger ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
+                    tuple(values.values()),
+                ).lastrowid
+            except sqlite3.IntegrityError as exc:
+                raise MergeRefused(f"both sides booked the same receipt again: {exc}") from exc
+            inserted += 1
+        ids[row[0]] = mine[0] if mine else new_id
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
+    # Waiting cards that came from the source name its ids too.
+    for card_id, raw in conn.execute(
+        "SELECT o.id, o.payload FROM other.approval_requests o "
+        "WHERE o.action_type IN ('ledger_reversal', 'paid_expense') AND o.status IN ('pending', 'snoozed')"
+    ).fetchall():
+        payload = json.loads(raw or "{}")
+        for key in ("ledger_id", "rebooks_id"):
+            if payload.get(key) is not None:
+                payload[key] = local_id(payload[key])
+        for named in payload.get("rows") or []:
+            named["id"] = local_id(named["id"])
+        # Only a card both sides hold unchanged, or that was just copied.
+        conn.execute("UPDATE main.approval_requests SET payload = ? WHERE id = ? AND payload IS ?",
+                     (json.dumps(payload), card_id, raw))
 
 
 def _recompute_ledger(conn: sqlite3.Connection) -> int:
```

If `rebooks_id` (from the rebook-after-reversal part of #210) is not in the
target branch's ledger schema, keep the `reverses_id` half of the change and
drop the `rebooks_id` conditions and columns.

## Test

`kompany/tests/test_merge_ledger_links.py` covers: a reversal following its row
across merge, merging twice adding nothing, twin rows keeping their own
reversals, a rebooked receipt and its reversal, a reversal without its original
refusing, both sides reversing the same row, and a waiting card naming the new
ids. Run:

```sh
cd kompany && .venv/bin/python -m pytest tests/test_merge_ledger_links.py -q
```

It is red on the 0.1.41 file without this change and green with it.
