"""Exactly-once database side effects on top of at-least-once DBOS steps.

`apply_once` runs inside the caller's transaction: it looks the key up with `select … for update`.
A key that is already there with the same payload hash returns the recorded result and never calls
`fn`; the same key with a different payload is a conflict (fail closed — never a silent success).
`fn`'s writes and the key row commit or roll back together. Two transactions racing on a brand-new
key: the second insert raises UniqueViolation and rolls back; the caller rereads the winner."""

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


class EffectConflict(RuntimeError):
    """The idempotency key was already used for a different payload."""


def payload_hash(payload: Mapping[str, Any]) -> str:
    text = json.dumps(payload, allow_nan=False, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def apply_once(conn: psycopg.Connection, key: str, payload: Mapping[str, Any],
               fn: Callable[[], Mapping[str, Any]]) -> dict[str, Any]:
    h = payload_hash(payload)
    if conn.info.transaction_status != psycopg.pq.TransactionStatus.INTRANS:
        raise RuntimeError("apply_once requires an active transaction")

    def lookup():
        with conn.cursor(row_factory=dict_row) as cur:
            return cur.execute("select payload_hash, result from effect_applied where key = %s "
                               "for update", (key,)).fetchone()

    def recorded(row):
        if row["payload_hash"] != h:
            raise EffectConflict(f"idempotency key {key!r} was used for a different payload")
        return dict(row["result"])
    if (row := lookup()) is not None:
        return recorded(row)
    try:
        with conn.transaction():
            result = dict(fn())
            conn.execute("insert into effect_applied (key, payload_hash, result) values (%s, %s, %s)",
                         (key, h, Jsonb(result)))
            return result
    except psycopg.errors.UniqueViolation:
        if (row := lookup()) is None:
            raise
        return recorded(row)
