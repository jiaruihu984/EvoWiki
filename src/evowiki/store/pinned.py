"""One pinned connection per (thread, pool), shared by every store on that pool.

`transaction(pool)` opens one connection and one transaction and pins it to the current thread for
that pool; every `connection(pool)` call on the same thread and pool inside the block gets the
pinned connection, so writes of different store classes (`PgRsiStore` /
`PgLayer2Store`) commit or roll back together. Nested `transaction(pool)` blocks become
savepoints. Outside a block, `connection(pool)` is a plain pooled connection (committed on clean
exit, rolled back on error)."""

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import psycopg
from psycopg_pool import ConnectionPool

_local = threading.local()


def _held(pool: ConnectionPool) -> psycopg.Connection | None:
    pinned: dict[int, psycopg.Connection] = getattr(_local, "pinned", None) or {}
    return pinned.get(id(pool))


@contextmanager
def transaction(pool: ConnectionPool) -> Iterator[psycopg.Connection]:
    held = _held(pool)
    if held is not None:
        callbacks = _local.callbacks[id(pool)]
        start = len(callbacks)
        try:
            with held.transaction():
                yield held
        except BaseException:
            del callbacks[start:]
            raise
        return
    if getattr(_local, "pinned", None) is None:
        _local.pinned = {}
        _local.callbacks = {}
    callbacks: list[Callable[[], None]] = []
    with pool.connection() as conn, conn.transaction():
        _local.callbacks[id(pool)] = callbacks
        _local.pinned[id(pool)] = conn
        try:
            yield conn
        finally:
            _local.pinned.pop(id(pool), None)
            _local.callbacks.pop(id(pool), None)
    for callback in callbacks:
        callback()


@contextmanager
def wiki_transaction(pool: ConnectionPool) -> Iterator[psycopg.Connection]:
    """Ledger undo enlists the wiki repo as well as native RSI stores."""
    previous = getattr(_local, "wiki_pool", None)
    with transaction(pool) as conn:
        _local.wiki_pool = pool
        try:
            yield conn
        finally:
            _local.wiki_pool = previous


def wiki_is_pinned(pool: ConnectionPool) -> bool:
    return getattr(_local, "wiki_pool", None) is pool


def wiki_connection(pool: ConnectionPool):
    return connection(pool) if wiki_is_pinned(pool) else pool.connection()


def after_commit(callback: Callable[[], None], *, pool: ConnectionPool | None = None) -> None:
    """External notifications and workflow cancellation must see the committed wiki state."""
    pool = pool or getattr(_local, "wiki_pool", None)
    if pool is not None and wiki_is_pinned(pool):
        _local.callbacks[id(pool)].append(callback)
    else:
        callback()


@contextmanager
def connection(pool: ConnectionPool) -> Iterator[psycopg.Connection]:
    held = _held(pool)
    if held is not None:
        yield held
        return
    with pool.connection() as conn:
        yield conn


def is_pinned(pool: ConnectionPool) -> bool:
    """Whether this thread is inside a `transaction(pool)` block (so `connection(pool)` joins it)."""
    return _held(pool) is not None
