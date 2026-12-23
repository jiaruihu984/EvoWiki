"""Deleting a session races its background wrap-up (assistant/wrapup.py, memory/forget.py). Postgres
for the locks and the requests; the model is scripted, and each race is forced by opening the
delete request while the model call is in flight. DBOS tests at the end run the real queue."""

import time

import pytest

from evowiki.agent import dbos_app
from evowiki.memory import forget as forget_mod
from tests.memory.forget_world import build


@pytest.fixture
def w(pool, tmp_path, app_db_url):
    try:
        dbos_app.launch(app_db_url, app_version="wrapup-forget-test")
    finally:
        dbos_app.shutdown()             # the schema stays
    return build(pool, tmp_path)








def test_an_active_wrapup_of_the_user_holds_the_delete_until_it_ends(w, monkeypatch):
    monkeypatch.setattr(forget_mod, "WRAPUP_WAIT_S", 0.0)
    wid = "wrapup:u1:B:3:0"
    with w.pool.connection() as conn:
        conn.execute("insert into dbos.workflow_status (workflow_uuid, status, name, priority) "
                     "values (%s, 'PENDING', 'evowiki.assistant.wrapup', 0)", (wid,))
    out = w.service.forget_session("u1", "D", requested_by="test")
    assert out.state == "failed" and "ForgetBusy" in out.error
    with w.pool.connection() as conn:
        conn.execute("update dbos.workflow_status set status = 'SUCCESS' where workflow_uuid = %s",
                     (wid,))
    w.service.retry_user("u1")
    assert w.service.open_requests() == []
    assert w.count("select 1 from dbos.workflow_status where workflow_uuid = %s", wid) == 0




# ---- the real queue ----



def _wait(pred, s=20.0):
    end = time.monotonic() + s
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _workflows(w, sid="D"):
    with w.pool.connection() as conn:
        return forget_mod.dbos_workflows(conn, [], [f"wrapup:u1:{sid}:"])
