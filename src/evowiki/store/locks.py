from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from evowiki.store import pinned


@dataclass(frozen=True)
class UserTx:
    """A transaction holding the user's single-writer lock (spec §5.7). Only user_writer makes one."""

    conn: psycopg.Connection
    user_id: str


def xact_lock(conn: psycopg.Connection, key: str) -> None:
    """Take the transaction-scoped advisory lock named `key` (released at commit or rollback).
    Different key strings are different locks: use one prefix per purpose (`bot:`, `undo:`...)."""
    conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


def lock_connection(pool: ConnectionPool) -> psycopg.Connection:
    """A dedicated session for a long lock. A local connect costs milliseconds and leaves the
    pool available during model calls. Lock queries need only the pool's DSN and dict rows."""
    return psycopg.connect(pool.conninfo, autocommit=True, row_factory=dict_row)


@contextmanager
def session_lock(pool: ConnectionPool, key: str) -> Iterator[bool]:
    """Try once on a dedicated session. A local connect is cheap beside a model call."""
    with lock_connection(pool) as conn:
        got = conn.execute("select pg_try_advisory_lock(hashtextextended(%s, 0))", (key,)).fetchone()
        acquired = bool(got["pg_try_advisory_lock"])
        try:
            yield acquired
        finally:
            if acquired:
                conn.execute("select pg_advisory_unlock(hashtextextended(%s, 0))", (key,))


@contextmanager
def user_writer(pool: ConnectionPool, user_id: str) -> Iterator[UserTx]:
    from evowiki.store.wiki import forget_language
    try:
        with pinned.wiki_connection(pool) as conn, conn.transaction():
            xact_lock(conn, f"evowiki.user:{user_id}")
            yield UserTx(conn, user_id)
    finally:
        forget_language(user_id)      # after the commit: a language_set takes effect at once
