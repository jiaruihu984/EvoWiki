from evowiki.harness.experience import _object_publisher
from evowiki.memory.forget import generation_guard
from evowiki.store.db import make_pool
from evowiki.store.locks import session_lock


def test_long_locks_leave_the_only_pool_connection_available(app_db_url):
    with make_pool(app_db_url, max_size=1) as pool:
        with session_lock(pool, "goal-check") as acquired:
            assert acquired
            with pool.connection(timeout=0.5) as conn:
                assert not conn.execute("select pg_try_advisory_xact_lock(hashtextextended(%s, 0)) "
                                        "as ok", ("goal-check",)).fetchone()["ok"]
        with _object_publisher(pool, "u", "key") as acquired, generation_guard(pool, "u"):
            assert acquired
            with pool.connection(timeout=0.5) as conn:
                assert not conn.execute("select pg_try_advisory_xact_lock(hashtextextended(%s, 0)) as ok",
                                        ("memory:generation:u",)).fetchone()["ok"]
