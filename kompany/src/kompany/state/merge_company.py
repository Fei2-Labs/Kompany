"""``kompany merge`` — fold a diverged copy of the SAME company into this one (#46).

Scenario: the company ran on a laptop and on a server; both kept working.
``import`` replaces; ``merge`` unions. Rules (all additive — nothing local is
deleted or rewritten):

* **Identity gate.** Both databases must carry the same ``company_name`` in
  ``company_config``; otherwise refuse. ``--force`` only overrides an
  *empty* name on either side, never a different one (mission integrity).
* **Keyed tables** (projects, tasks, approvals, documents, artifacts, …):
  rows whose primary key is absent locally are inserted. When both sides
  have the row and the table carries ``updated_at``, the newer row wins;
  otherwise the local row stays. Every such collision is reported.
* **Memories**: union by ``(agent_role, pattern_key)``; unkeyed memories by
  id.
* **Ledger / audit**: append-only logs with autoincrement ids — rows are
  matched on their content tuple, not the id; after the union the ledger's
  ``balance_after`` chain is recomputed in timestamp order. Rows that point
  at another ledger row (``reverses_id``, ``rebooks_id``) follow it to its
  new id; a pointer without its row, or reversals that together exceed the
  original, refuse the whole merge.
* **Never merged**: ``credential_vault`` (different vault keys), lane
  leases, replay caches, agent status, per-machine caches. Listed in the
  report as skipped.
* **Safety**: a verified backup is taken first; the whole merge runs in one
  transaction; ``dry_run`` rolls back and only reports.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kompany.state.database import Database


class MergeRefused(RuntimeError):
    """Preflight failed (different company, unreadable source)."""


# Tables merged by primary key. ``newer`` = column deciding a collision.
KEYED_TABLES: dict[str, str | None] = {
    "projects": "updated_at",
    "tasks": "updated_at",
    "approval_requests": None,
    "approval_comments": None,
    "decisions": None,
    "debates": None,
    "delegations": "updated_at",
    "channel_sessions": "updated_at",
    "channel_turns": None,
    "channel_handoffs": None,
    "channel_outbox": None,
    "health_events": None,
    "project_documents": None,
    "artifacts": None,
    "artifact_dependencies": None,
    "self_update_proposals": None,
    "project_episodes": "updated_at",
    "credential_approval_consumptions": None,
    "tool_authorizations": None,
    "anima_diary": None,
    # Occurrence claims (#164): composite key (schedule_id, occurrence_utc).
    # Without them, the merged copy could run an occurrence the other copy
    # already ran. A row both sides have keeps the local copy.
    "scheduled_workflow_runs": None,
}
# Append-only logs with autoincrement ids: dedupe on these columns.
LOG_TABLES: dict[str, tuple[str, ...]] = {
    # Ledger rows are matched on the same tuple ``_merge_ledger`` uses to map
    # the ids that reversals and rebookings point at.
    "ledger": (
        "timestamp", "amount", "description", "category", "run_id",
        "project_id", "external_id",
    ),
    "audit_log": ("timestamp", "event_type", "action", "run_id", "agent_role"),
    "daemon_ticks": ("created_at", "run_id"),
    # INTEGER PRIMARY KEY tables: ids are per-machine counters, so match on
    # content and let autoincrement assign new ids.
    "agent_skills": ("agent_role", "name"),
    "checkpoints": ("project_id", "task_id", "step_index", "created_at"),
    "intake_work_items": ("project_id", "task_id", "enqueued_at"),
    "shadow_costs": ("run_id", "model", "created_at", "shadow_value_usd"),
}
SKIPPED_TABLES: tuple[str, ...] = (
    "credential_vault", "lane_leases", "lanes", "remote_command_replays", "agent_status",
    "channel_email_seen", "channel_session_map", "channel_progress_messages", "anima_state",
    "outward_action_policies", "company_config", "sqlite_sequence",
)


@dataclass
class MergeReport:
    source: str
    company: str
    dry_run: bool
    backup_id: str | None = None
    inserted: dict[str, int] = field(default_factory=dict)
    updated: dict[str, int] = field(default_factory=dict)
    collisions: dict[str, int] = field(default_factory=dict)
    skipped_tables: list[str] = field(default_factory=list)
    missing_tables: list[str] = field(default_factory=list)
    config_diffs: dict[str, dict[str, Any]] = field(default_factory=dict)
    ledger_recomputed_rows: int = 0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        d = self.__dict__.copy()
        d["total_inserted"] = sum(self.inserted.values())
        d["total_updated"] = sum(self.updated.values())
        return d


def _cols(conn: sqlite3.Connection, table: str, schema: str = "main") -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA {schema}.table_info({table})").fetchall()]


def _pk(conn: sqlite3.Connection, table: str, schema: str = "main") -> list[str]:
    rows = conn.execute(f"PRAGMA {schema}.table_info({table})").fetchall()
    return [r[1] for r in sorted((r for r in rows if r[5]), key=lambda r: r[5])]


def _tables(conn: sqlite3.Connection, schema: str) -> set[str]:
    return {r[0] for r in conn.execute(f"SELECT name FROM {schema}.sqlite_master WHERE type='table'")}


def prepare_source(path: Path, passphrase: str | None, workdir: Path) -> Path:
    """Materialise the other side as a migrated ``kompany.db`` inside ``workdir``."""
    path = Path(path).expanduser()
    if not path.exists():
        raise MergeRefused(f"source not found: {path}")
    other_dir = workdir / "other"
    other_dir.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".kmp" or path.name.endswith(".kmp"):
        if not passphrase:
            raise MergeRefused("a .kmp bundle needs --passphrase")
        from kompany.state.export_bundle import import_bundle

        import_bundle(path, passphrase, other_dir, force=True, check_keys=False)
        db_path = other_dir / "kompany.db"
    else:
        db_path = other_dir / "kompany.db"
        shutil.copy2(path, db_path)
    # Opening through Database applies this build's migrations so both sides
    # share one schema before ATTACH.
    Database(other_dir).close()
    return db_path


def merge_company(
    local_db: Database,
    source: Path,
    *,
    passphrase: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    backups: Any = None,
) -> MergeReport:
    workdir = Path(tempfile.mkdtemp(prefix="kompany-merge-"))
    try:
        other_path = prepare_source(source, passphrase, workdir)
        report = MergeReport(source=str(source), company="", dry_run=dry_run)
        with local_db.locked():
            conn = local_db.conn  # taken under the lock: a restore may have closed the last one
            conn.execute("ATTACH DATABASE ? AS other", (str(other_path),))
            try:
                _preflight(conn, report, force)
                if not dry_run and backups is not None:
                    report.backup_id = backups.create_backup(label="pre-merge", kind="manual")["id"]
                conn.execute("BEGIN")
                try:
                    _merge_keyed(conn, report)
                    _merge_memories(conn, report)
                    _merge_logs(conn, report)
                    report.ledger_recomputed_rows = _recompute_ledger(conn)
                    if dry_run:
                        conn.execute("ROLLBACK")
                        report.notes.append("dry run — nothing written")
                    else:
                        conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.execute("DETACH DATABASE other")
        return report
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _config(conn: sqlite3.Connection, schema: str) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute(f"SELECT key, value FROM {schema}.company_config")}


def _preflight(conn: sqlite3.Connection, report: MergeReport, force: bool) -> None:
    mine, theirs = _config(conn, "main"), _config(conn, "other")
    my_name, their_name = (mine.get("company_name") or "").strip(), (theirs.get("company_name") or "").strip()
    if my_name and their_name and my_name != their_name:
        raise MergeRefused(f"different companies: local '{my_name}' vs source '{their_name}' — merge only unites forks of one company")
    if (not my_name or not their_name) and not force:
        raise MergeRefused("one side has no company_name; pass --force if you are sure both are the same company")
    report.company = my_name or their_name
    for k in sorted(set(mine) | set(theirs)):
        if mine.get(k) != theirs.get(k):
            report.config_diffs[k] = {"local": mine.get(k), "source": theirs.get(k)}
    report.skipped_tables = [t for t in SKIPPED_TABLES if t in _tables(conn, "other")]
    if report.config_diffs:
        report.notes.append("company_config differs on: " + ", ".join(report.config_diffs) + " (local kept)")


def _merge_keyed(conn: sqlite3.Connection, report: MergeReport) -> None:
    other_tables = _tables(conn, "other")
    for table, newer in KEYED_TABLES.items():
        if table not in other_tables or table not in _tables(conn, "main"):
            if table in KEYED_TABLES:
                report.missing_tables.append(table)
            continue
        cols = [c for c in _cols(conn, table, "other") if c in _cols(conn, table)]
        pk = _pk(conn, table)
        if not pk or not cols:
            continue
        collist = ", ".join(cols)
        join = " AND ".join(f"m.{k} = o.{k}" for k in pk)
        # collisions = rows both sides already have (count BEFORE inserting)
        n_coll = conn.execute(f"SELECT COUNT(*) FROM other.{table} o JOIN main.{table} m ON {join}").fetchone()[0]
        if n_coll:
            report.collisions[table] = n_coll
        # rows absent locally
        cur = conn.execute(
            f"INSERT INTO main.{table} ({collist}) SELECT {', '.join('o.' + c for c in cols)} "
            f"FROM other.{table} o WHERE NOT EXISTS (SELECT 1 FROM main.{table} m WHERE {join})"
        )
        if cur.rowcount:
            report.inserted[table] = cur.rowcount
        if newer and newer in cols and n_coll:
            sets = ", ".join(f"{c} = (SELECT o.{c} FROM other.{table} o WHERE {join})" for c in cols if c not in pk)
            where_newer = (f"EXISTS (SELECT 1 FROM other.{table} o WHERE {join} AND o.{newer} > m.{newer})")
            cur = conn.execute(f"UPDATE main.{table} AS m SET {sets} WHERE {where_newer}")
            if cur.rowcount:
                report.updated[table] = cur.rowcount


def _merge_memories(conn: sqlite3.Connection, report: MergeReport) -> None:
    """agent_memories has an autoincrement id: match keyed rows on
    (agent_role, pattern_key), unkeyed rows on (agent_role, content, created_at)."""
    if "agent_memories" not in _tables(conn, "other"):
        report.missing_tables.append("agent_memories"); return
    cols = [c for c in _cols(conn, "agent_memories", "other") if c in _cols(conn, "agent_memories") and c != "id"]
    collist = ", ".join(cols); sel = ", ".join("o." + c for c in cols)
    dup = conn.execute(
        "SELECT COUNT(*) FROM other.agent_memories o WHERE o.pattern_key IS NOT NULL AND EXISTS ("
        "SELECT 1 FROM main.agent_memories m WHERE m.agent_role = o.agent_role AND m.pattern_key = o.pattern_key)"
    ).fetchone()[0]
    cur = conn.execute(
        f"INSERT INTO main.agent_memories ({collist}) SELECT {sel} FROM other.agent_memories o WHERE "
        "(o.pattern_key IS NOT NULL AND NOT EXISTS (SELECT 1 FROM main.agent_memories m "
        "  WHERE m.agent_role = o.agent_role AND m.pattern_key = o.pattern_key)) "
        "OR (o.pattern_key IS NULL AND NOT EXISTS (SELECT 1 FROM main.agent_memories m "
        "  WHERE m.agent_role = o.agent_role AND m.content = o.content AND m.created_at IS o.created_at))"
    )
    if cur.rowcount:
        report.inserted["agent_memories"] = cur.rowcount
    if dup:
        report.collisions["agent_memories(pattern_key)"] = dup


def _merge_logs(conn: sqlite3.Connection, report: MergeReport) -> None:
    if "ledger" in _tables(conn, "other") and "ledger" in _tables(conn, "main"):
        _merge_ledger(conn, report)
    for table, key in LOG_TABLES.items():
        if table == "ledger":
            continue
        if table not in _tables(conn, "other") or table not in _tables(conn, "main"):
            continue
        cols = [c for c in _cols(conn, table, "other") if c in _cols(conn, table) and c != "id"]
        keycols = [k for k in key if k in cols]
        if not keycols:
            continue
        match = " AND ".join(f"m.{k} IS o.{k}" for k in keycols)
        cur = conn.execute(
            f"INSERT INTO main.{table} ({', '.join(cols)}) SELECT {', '.join('o.' + c for c in cols)} "
            f"FROM other.{table} o WHERE NOT EXISTS (SELECT 1 FROM main.{table} m WHERE {match})"
        )
        if cur.rowcount:
            report.inserted[table] = cur.rowcount


def _merge_ledger(conn: sqlite3.Connection, report: MergeReport) -> None:
    """Insert the source's ledger rows, mapping the ids that link to them.

    Ordinary rows are paired with local rows on the ledger key
    (``LOG_TABLES["ledger"]``), in id order, and the extra source rows are
    inserted. A link
    (``reverses_id``, ``rebooks_id``) always points at an older row, so id
    order resolves chains; a link without its row refuses the merge.
    """
    cols = [c for c in _cols(conn, "ledger", "other") if c in _cols(conn, "ledger") and c != "id"]
    links = ("reverses_id", "rebooks_id")
    key = [k for k in LOG_TABLES["ledger"] if k in cols]
    ids: dict[int, int] = {}

    def insert_row(values: dict[str, Any]) -> int:
        return conn.execute(
            f"INSERT INTO main.ledger ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            tuple(values[c] for c in cols),
        ).lastrowid

    # Ordinary rows: pair source rows with local rows of the same key in
    # order; insert the rest. Two identical rows keep their multiplicity.
    main_by_key: dict[tuple[Any, ...], list[int]] = {}
    for row in conn.execute(
        f"SELECT id, {', '.join(key)} FROM main.ledger "
        "WHERE reverses_id IS NULL AND rebooks_id IS NULL ORDER BY id"
    ).fetchall():
        main_by_key.setdefault(tuple(row[k] for k in key), []).append(row["id"])
    inserted = 0
    for row in conn.execute(
        f"SELECT id, {', '.join(cols)} FROM other.ledger "
        "WHERE reverses_id IS NULL AND rebooks_id IS NULL ORDER BY id"
    ).fetchall():
        values = {c: row[c] for c in cols}
        matches = main_by_key.get(tuple(values[k] for k in key))
        if matches:
            ids[row["id"]] = matches.pop(0)
        else:
            ids[row["id"]] = insert_row(values)
            inserted += 1

    def missing(target: int) -> MergeRefused:
        return MergeRefused(
            f"ledger row {target} of the source is reversed or booked again, "
            "but the row itself is not in the merge"
        )

    # Linked rows: map their targets, dedupe, insert in id order.
    pending = [
        (row["id"], {c: row[c] for c in cols})
        for row in conn.execute(
            f"SELECT id, {', '.join(cols)} FROM other.ledger "
            "WHERE reverses_id IS NOT NULL OR rebooks_id IS NOT NULL ORDER BY id"
        ).fetchall()
    ]
    while pending:
        still: list[tuple[int, dict[str, Any]]] = []
        for source_id, values in pending:
            targets = [values[k] for k in links if values[k] is not None]
            if not all(t in ids for t in targets):
                still.append((source_id, values))
                continue
            values = dict(values)
            for link in links:
                if values[link] is not None:
                    values[link] = ids[values[link]]
            mine = conn.execute(
                "SELECT id FROM main.ledger WHERE reverses_id IS ? AND rebooks_id IS ? "
                "AND external_id IS ?",
                (values["reverses_id"], values["rebooks_id"], values["external_id"]),
            ).fetchone()
            if mine is None:
                try:
                    new_id = insert_row(values)
                except sqlite3.IntegrityError as exc:
                    raise MergeRefused(
                        f"both sides booked the same receipt again: {exc}"
                    ) from exc
                inserted += 1
                ids[source_id] = new_id
            else:
                ids[source_id] = mine["id"]
        if len(still) == len(pending):
            missing_id = next(
                t for _, values in still for t in
                (values[k] for k in links if values[k] is not None) if t not in ids
            )
            raise missing(missing_id)
        pending = still
    if inserted:
        report.inserted["ledger"] = report.inserted.get("ledger", 0) + inserted
    # Both sides may have reversed (or refunded) the same row.
    over = conn.execute(
        """SELECT m.id FROM main.ledger m WHERE m.reverses_id IS NULL AND ABS(m.amount) + 0.005 <
             (SELECT COALESCE(SUM(ABS(r.amount)), 0) FROM main.ledger r WHERE r.reverses_id = m.id)
             + CASE WHEN m.category = 'income' AND m.external_id IS NOT NULL THEN
                 (SELECT COALESCE(SUM(-f.amount), 0) FROM main.ledger f
                  LEFT JOIN main.ledger o ON o.id = f.reverses_id
                  WHERE f.project_id = m.project_id
                    AND COALESCE(o.refund_of, f.refund_of) = m.external_id) ELSE 0 END
             AND EXISTS (SELECT 1 FROM main.ledger r WHERE r.reverses_id = m.id)"""
    ).fetchone()
    if over is not None:
        raise MergeRefused(f"both sides reversed ledger row {over[0]}: together more than its amount")
    # Cards that name source ledger ids: waiting ones must map, resolved ones
    # map when their row is in the merge.
    for card_id, status, raw in conn.execute(
        "SELECT o.id, o.status, o.payload FROM other.approval_requests o "
        "WHERE o.action_type IN ('ledger_reversal', 'paid_expense', 'founder_repayment') "
        "AND o.payload IS NOT NULL"
    ).fetchall():
        payload = json.loads(raw or "{}")
        strict = status in ("pending", "snoozed")

        def remap(value: Any) -> Any:
            if value in ids:
                return ids[value]
            if strict:
                raise missing(value)
            return value

        changed = False
        for key_name in ("ledger_id", "rebooks_id", "reversal_ledger_id"):
            if payload.get(key_name) is not None:
                payload[key_name] = remap(payload[key_name])
                changed = True
        if payload.get("reversal_ledger_ids"):
            payload["reversal_ledger_ids"] = [remap(v) for v in payload["reversal_ledger_ids"]]
            changed = True
        for named in payload.get("rows") or []:
            if named.get("id") is not None:
                named["id"] = remap(named["id"])
                changed = True
        if changed:
            # Only a card both sides hold unchanged, or that was just copied.
            conn.execute(
                "UPDATE main.approval_requests SET payload = ? WHERE id = ? AND payload IS ?",
                (json.dumps(payload), card_id, raw),
            )


def _recompute_ledger(conn: sqlite3.Connection) -> int:
    """Rebuild balance_after in chronological order (ids from both sides interleave)."""
    rows = conn.execute("SELECT id, amount FROM main.ledger ORDER BY timestamp, id").fetchall()
    balance = 0.0
    for rid, amount in rows:
        balance += float(amount or 0.0)
        conn.execute("UPDATE main.ledger SET balance_after = ? WHERE id = ?", (round(balance, 6), rid))
    return len(rows)


__all__ = ["KEYED_TABLES", "LOG_TABLES", "MergeRefused", "MergeReport", "SKIPPED_TABLES", "merge_company", "prepare_source"]
