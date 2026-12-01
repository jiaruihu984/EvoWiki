"""Postgres row locks and entry insertion shared by conversation writers."""

from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

from evowiki.conversation.session import Entry, EntryConflict, EntryType, same_entry
from evowiki.store.db import fetch_one

_ENTRY_COLS = "session_id, seq, entry_id, type, payload, occurred_at as at"


def lock_consolidation(conn, session_id: str) -> None:
    """What a background write about a session and a forget request of it serialise on (inside the
    caller's transaction): whichever comes second sees the other's commit."""
    conn.execute("select pg_advisory_xact_lock(hashtext('consolidate:' || %s))", (session_id,))


def lock_session(conn, session_id: str) -> dict:
    """The session row lock (inside the caller's transaction): it serialises appenders, so
    max(seq) + 1 stays dense."""
    locked = fetch_one(conn, "select user_id from assistant_session "
                             "where session_id = %s for update", (session_id,))
    if locked is None:
        raise LookupError(f"unknown assistant session {session_id}")
    return locked


def insert_entry(conn, session_id: str, entry_id: str, type: EntryType, payload: dict[str, Any],
                 at: datetime) -> tuple[Entry, bool]:
    """Insert one entry at seq = last + 1, under the session row lock the caller holds; (entry,
    True) when stored now, (the stored entry, False) for a retry of the same entry. Raises
    EntryConflict for the same id with other content. Shared by `PgSessionStore.append` and the
    memory consolidation commit (memory/store.py)."""
    r = fetch_one(
        conn,
        "insert into assistant_entry (session_id, seq, entry_id, type, payload, "
        "occurred_at) select %s, coalesce(max(seq), 0) + 1, %s, %s, %s, %s "
        "from assistant_entry where session_id = %s "
        f"on conflict (entry_id) do nothing returning {_ENTRY_COLS}",
        (session_id, entry_id, type, Jsonb(payload), at, session_id))
    if r is not None:
        return Entry.model_validate(r), True
    r = fetch_one(conn, f"select {_ENTRY_COLS} from assistant_entry where entry_id = %s",
                  (entry_id,))
    stored = Entry.model_validate(r)
    if not same_entry(stored, session_id, type, payload):
        raise EntryConflict(f"entry id {entry_id} is already stored with other content")
    return stored, False
