"""Small projections updated in the same transaction as the immutable log."""

from psycopg.types.json import Jsonb

from evowiki.store.db import fetch_all


def domains(conn, user_id: str) -> dict[str, dict]:
    return {row["domain"]: row["payload"] for row in fetch_all(
        conn, "select domain,payload from wiki_state_domain where user_id=%s", (user_id,))}


def put_domain(conn, user_id: str, domain: str, payload: dict) -> None:
    # ON CONFLICT acquires the row lock only for this user/domain.
    conn.execute("""
        insert into wiki_state_domain(user_id,domain,payload) values (%s,%s,%s)
        on conflict (user_id,domain) do update set payload=excluded.payload,
            version=wiki_state_domain.version+1, updated_at=now()
    """, (user_id, domain, Jsonb(payload)))


def unprojected_events(conn, user_id: str, after_seq: int, excluded: set[str]):
    """Read the snapshot tail without transferring already materialized domain histories."""
    return fetch_all(conn, """
        select event_id, occurred_at, payload from wiki_event
        where user_id=%s and seq>%s and not (type=any(%s::text[])) order by seq
    """, (user_id, after_seq, sorted(excluded)))
