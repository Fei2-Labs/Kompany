"""Standalone C-suite review records (issue #94). Additive and idempotent."""

from __future__ import annotations

import sqlite3


def run_migrations_reviews(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS review_records (
               id TEXT PRIMARY KEY,
               project_id TEXT,
               deliverable_class TEXT NOT NULL,
               surface TEXT NOT NULL,
               content_hash TEXT NOT NULL,
               verdict TEXT NOT NULL CHECK (verdict IN ('PASS', 'HOLD')),
               findings_json TEXT NOT NULL DEFAULT '[]',
               roles_json TEXT NOT NULL DEFAULT '[]',
               cost_usd REAL NOT NULL DEFAULT 0.0,
               errored INTEGER NOT NULL DEFAULT 0,
               created_at TEXT NOT NULL DEFAULT (datetime('now'))
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_review_records_hash "
        "ON review_records(content_hash)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_review_records_project "
        "ON review_records(project_id, created_at)"
    )
