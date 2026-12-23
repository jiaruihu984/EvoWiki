from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from evowiki.store import pinned


@dataclass(frozen=True)
class UserTx:
    """A transaction holding the user's single-writer lock. Only user_writer makes one."""

    conn: psycopg.Connection
    user_id: str


# Every advisory lock goes through here: one 64-bit hash of a named key (`hashtextextended(key, 0)`,
# the SQL fences of migration 0126 use the same), one prefix per purpose (`bot:`, `memory:user:`...).
# Lock order where two are held together: `memory:user:<uid>` → `evowiki.user:<uid>` → learner_profile row → `trace:prune`.
_HASH = "hashtextextended(%s, 0)"
# Trace sinks hold its shared side until they commit, retention / forgetting the exclusive side.
TRACE_PRUNE = "trace:prune"


def _ok(row) -> bool:
    return bool(row["ok"] if isinstance(row, dict) else row[0])


def xact_lock(conn: psycopg.Connection, key: str, *, shared: bool = False) -> None:
    """Take the transaction-scoped advisory lock named `key` (released at commit or rollback)."""
    fn = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    conn.execute(f"select {fn}({_HASH})", (key,))


def try_xact_lock(conn: psycopg.Connection, key: str) -> bool:
    """Try the transaction-scoped advisory lock once; never waits."""
    return _ok(conn.execute(f"select pg_try_advisory_xact_lock({_HASH}) as ok", (key,)).fetchone())


def lock_connection(pool: ConnectionPool) -> psycopg.Connection:
    """A dedicated session for a long lock. A local connect costs milliseconds and leaves the
    pool available during model calls. Lock queries need only the pool's DSN and dict rows."""
    return psycopg.connect(pool.conninfo, autocommit=True, row_factory=dict_row)


@contextmanager
def held(conn: psycopg.Connection, key: str, *, shared: bool = False, wait: bool = True) -> Iterator[bool]:
    """A session-level advisory lock on `conn` (autocommit) for the block: yields whether it is held
    (always True when `wait`); released on exit."""
    sfx = "_shared" if shared else ""
    if wait:
        conn.execute(f"select pg_advisory_lock{sfx}({_HASH})", (key,))
        acquired = True
    else:
        acquired = _ok(conn.execute(f"select pg_try_advisory_lock{sfx}({_HASH}) as ok", (key,)).fetchone())
    try:
        yield acquired
    finally:
        if acquired:
            conn.execute(f"select pg_advisory_unlock{sfx}({_HASH})", (key,))


@contextmanager
def session_lock(pool: ConnectionPool, key: str) -> Iterator[bool]:
    """Try once on a dedicated session. A local connect is cheap beside a model call."""
    with lock_connection(pool) as conn, held(conn, key, wait=False) as acquired:
        yield acquired


@contextmanager
def user_writer(pool: ConnectionPool, user_id: str) -> Iterator[UserTx]:
    from evowiki.store.wiki import forget_language
    try:
        with pinned.wiki_connection(pool) as conn, pinned.track_commit(conn), conn.transaction():
            xact_lock(conn, f"evowiki.user:{user_id}")
            yield UserTx(conn, user_id)
    finally:
        forget_language(user_id)      # after the commit: a language_set takes effect at once
