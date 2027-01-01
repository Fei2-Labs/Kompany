"""SQLite database connection and schema management."""

from __future__ import annotations

import sqlite3
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from kompany.core.text import clean_value, register_sqlite_text_adapter
from .database_parts.schema import _SCHEMA, _RUN_ID_TABLES
from .database_parts.migrations import run_migrations

__all__ = ["Database", "ForkedDatabaseError", "_SCHEMA", "_RUN_ID_TABLES"]

# Bound strings are the last thing SQLite sees; this keeps a lone surrogate
# from failing a write even through direct ``conn.execute`` calls.
register_sqlite_text_adapter()


class Result:
    """Rows fetched eagerly under the connection lock; cursor-compatible surface."""

    __slots__ = ("_rows", "_pos", "rowcount", "lastrowid", "description")

    def __init__(self, rows: list[sqlite3.Row], rowcount: int, lastrowid: int | None, description: Any) -> None:
        self._rows = rows
        self._pos = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self.description = description

    def fetchone(self) -> sqlite3.Row | None:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self) -> list[sqlite3.Row]:
        rest = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rest

    def fetchmany(self, size: int = 1) -> list[sqlite3.Row]:
        chunk = self._rows[self._pos:self._pos + max(0, size)]
        self._pos += len(chunk)
        return chunk

    def __iter__(self) -> Iterator[sqlite3.Row]:
        while self._pos < len(self._rows):
            yield self.fetchone()  # type: ignore[misc]

    def close(self) -> None:
        self._pos = len(self._rows)


class Database:
    """SQLite database wrapper."""

    def __init__(self, data_dir: Path, *, filename: str = "kompany.db", shared: bool = True):
        """Open ``<data_dir>/<filename>``.

        ``shared`` (the default, for the folder's live database) registers
        this object with the folder's state (``core/data_folder.py``): the
        process holds the folder's shared lock from now until it ends, the
        object waits while a restore runs in another thread of this process,
        and a restore holds it still. ``shared=False`` is for private files
        such as a restore's temporary copy. Not usable in a child made by
        ``fork()`` (:class:`ForkedDatabaseError`).
        """
        if not data_dir.exists():
            from kompany.core.data_folder import create_data_folder

            create_data_folder(data_dir)  # a new data folder: owner only
        self.db_path = data_dir / filename
        if not self.db_path.exists():
            # A new database is readable only by its owner; existing ones are
            # left as they are (doctor shows the command to tighten them).
            try:
                os.close(os.open(str(self.db_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            except FileExistsError:
                pass
        self._conn: sqlite3.Connection | None = None
        self._folder = None
        # A connection must not be used in a child made by fork(): SQLite
        # locks belong to the process that opened it.
        self._pid = os.getpid()
        # check_same_thread=False lets FastAPI's threadpool reach the
        # connection, but sqlite3.Connection is NOT internally
        # thread-safe — concurrent execute/commit from two worker
        # threads corrupts the connection state and raises
        # InterfaceError: bad parameter or other API misuse, after
        # which every subsequent call hangs (the settings page would
        # load only the sections whose endpoints happened to win the
        # race). This lock serializes all access.
        self._lock = threading.RLock()
        # >0 while write_transaction() is open: store methods' own commit()
        # calls then do nothing, so their writes land in that transaction.
        self._tx_depth = 0
        if shared:
            from kompany.core.data_folder import data_folder
            from kompany.core.restore_cli import check_mark_at_start

            folder = data_folder(data_dir)
            folder.hold()
            folder.wait_for_restore()
            # A restore that is not checked yet is settled before anything opens
            # the database here (schema, migrations, reads): every opener passes this.
            check_mark_at_start(data_dir)
            folder.register(self)
            self._folder = folder
        self._init_schema()
        self._migrate()

    def _refuse_after_fork(self) -> None:
        """Checked before any lock is taken: a lock held in the parent would never be released here."""
        if self._pid != os.getpid():
            raise ForkedDatabaseError(
                "this Database was opened in another process before a fork; open the engine "
                "(or the Database) again in this process"
            )

    @property
    def conn(self) -> sqlite3.Connection:
        self._refuse_after_fork()
        if self._conn is None:
            # check_same_thread=False: FastAPI runs sync endpoints AND
            # BackgroundTasks in a worker threadpool, so the connection
            # is created on one thread but used from others (e.g. the
            # post-onboarding kickoff runs execute_project in a separate
            # thread). Without this, SQLite raises "objects created in a
            # thread can only be used in that same thread", which broke
            # the shared connection and made every subsequent /status,
            # /projects, /targets return 500 after onboarding completed.
            # busy_timeout lets concurrent writes wait instead of
            # immediately erroring with "database is locked"; WAL keeps
            # reads non-blocking against a writer.
            self._conn = sqlite3.connect(
                str(self.db_path), check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
        return self._conn

    def _init_schema(self) -> None:
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def _migrate(self) -> None:
        """Add columns to existing tables if missing."""
        run_migrations(self.conn)
        self.conn.commit()

    def execute(self, sql: str, params: tuple = ()) -> "Result":
        """Run one statement and return its rows *materialized under the lock*.

        A raw ``sqlite3.Cursor`` shares the connection's step state, so a
        caller doing ``.fetchone()`` after the lock was released raced with
        every other thread's ``execute`` (``InterfaceError: bad parameter or
        other API misuse``, seen as a CI flake and as a wedged remote
        settings page). :class:`Result` keeps the cursor API callers use —
        ``fetchone`` / ``fetchall`` / iteration / ``rowcount`` /
        ``lastrowid`` / ``description`` — but all SQLite work happens here,
        inside the lock.
        """
        self._refuse_after_fork()
        params = clean_value(params, where="database.execute")
        with self._lock:
            cur = self.conn.execute(sql, params)
            rows = cur.fetchall() if cur.description is not None else []
            return Result(rows, cur.rowcount, cur.lastrowid, cur.description)

    @contextmanager
    def locked(self) -> Iterator[None]:
        self._refuse_after_fork()
        with self._lock:
            yield

    def commit(self) -> None:
        self._refuse_after_fork()
        with self._lock:
            if self._tx_depth:
                return
            self.conn.commit()

    @contextmanager
    def write_transaction(self) -> Iterator[None]:
        """One write transaction, taken with BEGIN IMMEDIATE.

        Other connections (also other processes) wait for it, reads inside see
        the state the writes are based on, and everything commits or rolls
        back together. Nested use joins the outer transaction.
        """
        self._refuse_after_fork()
        with self._lock:
            if self._tx_depth:
                self._tx_depth += 1
                try:
                    yield
                finally:
                    self._tx_depth -= 1
                return
            conn = self.conn
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield
            except BaseException:
                self._tx_depth = 0
                conn.rollback()
                raise
            self._tx_depth = 0
            try:
                conn.commit()
            except BaseException:
                # A failed COMMIT leaves the transaction open; the next
                # write must not commit it by accident.
                conn.rollback()
                raise

    def close(self) -> None:
        self._refuse_after_fork()
        with self._lock:
            self._close_connection()

    def _close_connection(self) -> None:
        """Close the connection; the next use opens a fresh one. Call with ``_lock`` held."""
        if self._conn:
            self._conn.close()
            self._conn = None


class ForkedDatabaseError(RuntimeError):
    """A Database made before a fork() was used in the child process."""
