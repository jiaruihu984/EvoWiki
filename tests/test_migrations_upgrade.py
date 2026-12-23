import shutil

import psycopg
import pytest

from evowiki.store import migrate
from tests.pg import blank_database, drop_database


@pytest.fixture
def upgrade_db(pg_admin_url):
    # Older migrations explicitly reference public. Isolate that schema in a disposable DB.
    url, name = blank_database(pg_admin_url)
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            yield conn
    finally:
        drop_database(pg_admin_url, name)


def test_upgrade_from_legacy_data(upgrade_db, tmp_path, monkeypatch):
    conn = upgrade_db
    scripts = sorted(migrate.MIGRATIONS_DIR.glob("*.sql"))
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", tmp_path)

    def through(version):
        for path in scripts:
            if path.name[:4] <= version and not (tmp_path / path.name).exists():
                shutil.copy(path, tmp_path)
        assert migrate.migrate(conn)[-1][:4] == version

    def rerun(filename):
        conn.execute((tmp_path / filename).read_text(encoding="utf-8"))

    def tables():
        return {row[0] for row in conn.execute(
            "select table_name from information_schema.tables where table_schema = current_schema()"
        )}

    through("0099")
    conn.execute("""
        insert into app_user (user_id, background, condition, lang, created_at)
        values ('u', '', 'S0', 'zh', now()), ('v', '', 'S0', 'zh', now());
        insert into wiki_event (user_id, seq, event_id, occurred_at, type, payload)
        values ('u', 1, 'e1', now(), 'teaching_spec_saved',
                '{"spec":{"items":[{"origin":"import","id":1},{"origin":"user","id":2}]}}');
        insert into wiki_snapshot (user_id, wiki_seq, reducer, state)
        values ('u', 1, 'old', '{}'), ('v', 0, 'old', '{}');
        insert into harness_history_archive
        values ('harness_version', 'u', 'old', '{}', 'legacy', now());
        insert into harness_value_archive
        values ('u', 'old', '{}', 'user', 1, now(), 'legacy', now());
        insert into node_graph_backup (user_id, legacy) values ('u', '{}');
    """)
    through("0100")
    assert conn.execute("select payload from wiki_event where event_id = 'e1'").fetchone() == (
        {"spec": {"items": [{"origin": "user", "id": 1}, {"origin": "user", "id": 2}]}},
    )
    assert conn.execute("select user_id from wiki_snapshot").fetchall() == [("v",)]
    assert conn.execute(
        "select tgenabled from pg_trigger where tgrelid = 'wiki_event'::regclass "
        "and tgname = 'wiki_event_append_only'"
    ).fetchone() == ("O",)
    rerun("0100_retire_teach_import.sql")
    through("0121")
    assert tables().isdisjoint({"harness_history_archive", "harness_value_archive", "node_graph_backup"})
    rerun("0100_retire_teach_import.sql")
    rerun("0107_drop_dead_tables.sql")

    conn.execute("""
        insert into usage_settings (user_id, models, updated_at)
        values ('u', '{"reasoning":"high"}', now()),
               ('v', '{"assistant":"model-a","reasoning":"low"}', now())
    """)
    dead = {"content_active", "content_snapshot", "segment_embedding", "extractor_version"}
    assert dead <= tables()
    through("0128")
    models = dict(conn.execute("select user_id, models from usage_settings"))
    areas = ("page", "assistant", "background", "rsi")
    assert models["u"] == {f"{area}.reasoning": "high" for area in areas}
    assert models["v"] == {
        **{area: "model-a" for area in areas},
        **{f"{area}.reasoning": "low" for area in areas},
    }
    indexes = set(conn.execute(
        "select tablename, indexname from pg_indexes where schemaname = current_schema()"
    ))
    assert {
        ("llm_request", "llm_request_system_hash_idx"),
        ("llm_request", "llm_request_prompt_hash_idx"),
        ("agent_step", "agent_step_call_id_idx"),
        ("bot_suggestion", "bot_suggestion_trigger_id_idx"),
        ("agent_action", "agent_action_trigger_id_idx"),
        ("bot_run", "bot_run_trigger_id_idx"),
        ("wiki_event", "wiki_event_user_type_idx"),
        ("aspect_event", "aspect_event_user_type_idx"),
    } <= indexes
    assert tables().isdisjoint(dead)
    rerun("0128_indexes_and_cleanup.sql")
