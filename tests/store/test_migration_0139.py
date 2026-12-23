"""0139: settings of steps and tools that are gone leave the user's pack, so it reads again."""

import json

from evowiki.contracts.harness_keys import key_of
from evowiki.store.harness import load_pack
from evowiki.store.migrate import MIGRATIONS_DIR
from tests.runtime.helpers import T0, make_user

SQL = (MIGRATIONS_DIR / "0139_retire_harness_keys.sql").read_text(encoding="utf-8")
STORED = {"H1.card": "一张卡一个点", "H10.assistant.turn.tier": "good",
          "H3.assistant.remember_preference": False, "H1.write": "短一点"}


def test_retired_settings_leave_and_his_off_switch_for_remembering_stays(pool):
    make_user(pool, "u1")
    with pool.connection() as conn:
        for v, (key, value) in enumerate(STORED.items(), 1):
            conn.execute("insert into harness_version (user_id, version, key, before, after, source, why, created_at) "
                         "values ('u1', %s, %s, null, %s, 'user', 'x', %s)", (v, key, json.dumps(value), T0))
            conn.execute("insert into harness_value (user_id, key, value, source, version, updated_at) "
                         "values ('u1', %s, %s, 'user', %s, %s)", (key, json.dumps(value), v, T0))
        for _ in range(2):                                   # idempotent
            conn.execute(SQL)
            pack = load_pack(conn, "u1")
            assert dict(pack.values) == {"H1.write": "短一点", "H3.assistant.remember": False}
            assert all(key_of(k) for k in pack.values) and pack.flag("H3.assistant.remember", True) is False
        gone = conn.execute("select key, before from harness_version where user_id = 'u1' and after is null "
                            "order by key").fetchall()
        assert {r["key"]: r["before"] for r in gone} == {k: v for k, v in STORED.items() if k != "H1.write"}


def test_a_hook_step_with_a_tier_names_a_role_after_the_upgrade(pool):
    make_user(pool, "u1")
    step = {"at": "assistant.before_answer", "kind": "delegate", "instruction": "看看他的约定",
            "output_to": "context.notes", "max_tool_calls": 2}
    old = {"H9.assistant.before_answer": [{**step, "tier": "good", "tools": ["read_rules", "read_page"]},
                                          {**step, "tier": "fast", "tools": []}],
           "H9.deep.before_write": [{**step, "at": "deep.before_write", "tier": "deep", "tools": ["read_k"]}],
           "H11.deep.after_write": [{**step, "at": "deep.after_write", "kind": "self_check", "tier": "good", "tools": [],
                                    "output_to": "context.must_fix"}]}
    with pool.connection() as conn:
        for v, (key, value) in enumerate(old.items(), 1):
            conn.execute("insert into harness_value (user_id, key, value, source, version, updated_at) "
                         "values ('u1', %s, %s, 'user', %s, %s)", (key, json.dumps(value), v, T0))
        for _ in range(2):
            conn.execute(SQL)
            pack = load_pack(conn, "u1")
        a = pack.items("H9.assistant.before_answer")
        assert [(s["area"], list(s["tools"])) for s in a] == [("assistant", ["read_memory", "read_page"]), ("background", [])]
        assert [s["area"] for s in pack.items("H9.deep.before_write")] == ["page"]
        assert [s["area"] for s in pack.items("H11.deep.after_write")] == ["page"]
        assert conn.execute("select count(*) as n from harness_version where user_id = 'u1'").fetchone()["n"] == 3
