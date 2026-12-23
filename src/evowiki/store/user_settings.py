"""Versioned namespace rows. Version zero denotes an absent row."""

from psycopg.types.json import Jsonb

from evowiki.store.db import StateConflict, fetch_all, fetch_one


def get_namespace(conn, user_id: str, namespace: str) -> dict | None:
    return fetch_one(conn, "select namespace,payload,version,updated_at from user_settings "
                           "where user_id=%s and namespace=%s", (user_id, namespace))


def get_all_namespaces(conn, user_id: str) -> dict[str, dict]:
    return {row["namespace"]: row for row in fetch_all(
        conn, "select namespace,payload,version,updated_at from user_settings where user_id=%s",
        (user_id,))}


def patch_namespace(conn, user_id: str, namespace: str, patch: dict,
                    expected_version: int | None = None) -> dict:
    """Merge one namespace atomically, including concurrent first writers."""
    args = (user_id, namespace, Jsonb(patch))
    if expected_version in (None, 0):
        row = fetch_one(conn, """
            insert into user_settings(user_id,namespace,payload) values (%s,%s,%s)
            on conflict do nothing returning namespace,payload,version,updated_at
        """, args)
        if row:
            return row
    row = fetch_one(conn, """
        update user_settings set payload=payload || %s,version=version+1,updated_at=now()
        where user_id=%s and namespace=%s and (%s::int is null or version=%s)
        returning namespace,payload,version,updated_at
    """, (Jsonb(patch), user_id, namespace, expected_version, expected_version))
    if not row:
        raise StateConflict("Settings version changed")
    return row
