"""The connection pool of the main database, and its two kinds of transaction.

``connect`` commits when its block ends. Inside ``read_snapshot`` and
``write_snapshot`` every ``connect`` of the same thread is that one connection.
``Database.__init__`` sets the attributes used here.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from tankarr.database_common import _search_text, _title_order


class DatabaseConnections:
    """Hands out the connections of ``Database`` and holds its transactions."""

    # Idle connections kept open between operations. Opening one costs about
    # a millisecond (the file, four pragmas, the custom function) against a
    # few microseconds for a warm one, which also keeps its page cache; every
    # read model, job update and revision check used to open its own.
    POOL_SIZE = 8

    def _open(self) -> sqlite3.Connection:
        # A pooled connection is handed to whichever thread asks next, one at
        # a time; sqlite3's same-thread check would refuse that hand-over.
        connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        from tankarr.source_circuit import source_gate_key

        connection.create_function(
            "source_gate_key", 3, source_gate_key, deterministic=True
        )
        connection.create_function("search_text", 1, _search_text, deterministic=True)
        connection.create_function("title_order", 1, _title_order, deterministic=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        # In WAL mode NORMAL is safe from corruption and durable against an
        # application crash; only an OS crash or a power cut can lose the last
        # transactions, which the nightly backup covers. FULL fsyncs the WAL on
        # every commit, which dominates import time on a hard disk or a NAS.
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA temp_store=MEMORY")
        return connection

    def _acquire(self) -> sqlite3.Connection:
        with self._pool_lock:
            if self._idle:
                return self._idle.pop()
        return self._open()

    def _release(self, connection: sqlite3.Connection, *, discard: bool) -> None:
        if not discard:
            with self._pool_lock:
                if len(self._idle) < self.POOL_SIZE:
                    self._idle.append(connection)
                    return
        try:
            connection.close()
        except sqlite3.Error:
            pass

    def close(self) -> None:
        """Close the idle connections: at shutdown, or before the file moves."""

        with self._pool_lock:
            idle, self._idle = self._idle, []
        for connection in idle:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def connect(self):
        snapshot = getattr(self._read_snapshot, "connection", None)
        if snapshot is not None:
            yield snapshot
            return
        connection = self._acquire()
        discard = False
        try:
            yield connection
            connection.commit()
        except BaseException:
            try:
                connection.rollback()
            except sqlite3.Error:
                discard = True
            raise
        finally:
            # Only a connection with no transaction left goes back to the pool.
            try:
                discard = discard or connection.in_transaction
            except sqlite3.ProgrammingError:
                discard = True
            self._release(connection, discard=discard)

    @contextmanager
    def read_snapshot(self):
        """Keep nested read helpers on one transaction and one connection.

        SQLite's default deferred transactions do not begin for SELECTs. A
        connection alone therefore does not make a multi-query read coherent.
        The explicit BEGIN pins the inputs and their cache revisions together
        while WAL still lets the downloader commit independently.
        """

        if getattr(self._read_snapshot, "connection", None) is not None:
            yield
            return
        with self.connect() as connection:
            connection.execute("BEGIN")
            self._read_snapshot.connection = connection
            try:
                yield
            finally:
                del self._read_snapshot.connection

    @contextmanager
    def write_snapshot(self):
        """Revalidate and change one operator decision in a single transaction."""

        if getattr(self._read_snapshot, "connection", None) is not None:
            raise RuntimeError("A write snapshot cannot upgrade a read transaction")
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._read_snapshot.connection = connection
            try:
                yield
            finally:
                del self._read_snapshot.connection
