"""Wave 3 backend tests for C20 (MEMORY.md/topics rubric anchoring), C22 (service user-rejected
FailedMutation writes), C25 (strong vs weak implicit signal classification), and C26."""

from datetime import timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from evowiki.actions.ledger import ActionLedger
from evowiki.bot.executors import RsiExecutor
from evowiki.llm.chat import ChatTurn
from evowiki.memory.files_store import InMemoryMemoryFileStore, PgMemoryFileStore
from evowiki.memory.markdown import render_memory_doc, tag_entry_session
from evowiki.service import rsi_runs
from evowiki.service.app import create_app
from evowiki.store import harness_rsi
from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore
from evowiki.teach.approval import METHOD_KIND, RSI
from evowiki.teach.contracts import ChangeOut
from tests.runtime.helpers import T0
from tests.service.conftest import H, signup
from tests.service.test_assistant_api import service as make_assistant_service
from tests.service.test_files_api import live_run
from tests.service.test_wiki_api import new_page, script_page, wiki  # noqa: F401

# ---- Rubric memory_items anchored to MEMORY.md + topics/*.md ----


def test_c20_memory_items_reads_markdown_memory_prioritizing_user_pinned():
    store = InMemoryMemoryFileStore()
    uid = "u_mem"
    mem_doc = render_memory_doc(
        "全局记忆",
        user_pinned="\n".join([
            tag_entry_session("- 讲公式前先给生活类比", "sess_1"),
            "- 金融工程背景，熟悉概率论",
        ]),
        auto_dreamed="- 近期偏好短段落总结 <!-- sid:sess_2 -->",
    )
    store.put(uid, "MEMORY", mem_doc, kind="index", title="全局记忆", actor="user", now=T0)

    older_topic = render_memory_doc(
        "线性代数",
        user_pinned="- 矩阵变换优先用几何直觉解释",
        auto_dreamed="- 已掌握特征值定义",
    )
    store.put(
        uid, "linear-algebra", older_topic, kind="topic", title="线性代数",
        actor="user", now=T0 - timedelta(days=2),
    )

    newer_topic = render_memory_doc(
        "贝叶斯推断",
        user_pinned="- 推导贝叶斯公式时附上具体数值示例",
        auto_dreamed="- 对共轭先验感兴趣",
    )
    store.put(
        uid, "bayesian", newer_topic, kind="topic", title="贝叶斯推断",
        actor="user", now=T0,
    )

    # Legacy conflicts attribute is ignored even if present
    class LegacyConflicts:
        def library(self, _uid):
            return [SimpleNamespace(text="LEGACY_CONFLICT_SHOULD_NOT_APPEAR")]

    svc = SimpleNamespace(memory_files=store, pool=None, conflicts=LegacyConflicts())
    items = rsi_runs._memory_items(svc, uid)

    assert items == [
        "讲公式前先给生活类比",
        "金融工程背景，熟悉概率论",
        "推导贝叶斯公式时附上具体数值示例",
        "矩阵变换优先用几何直觉解释",
        "近期偏好短段落总结",
        "对共轭先验感兴趣",
        "已掌握特征值定义",
    ]
    assert all("LEGACY_CONFLICT" not in it for it in items)
    assert all("<!--" not in it for it in items)
    assert all(not it.startswith("- ") for it in items)


def test_c20_memory_items_reads_the_memory_files_and_bounds_items(client, services):
    uid = "u_pg_mem"
    signup(client, uid)
    pg_files = PgMemoryFileStore(services.pool)
    pg_files.put(
        uid,
        "MEMORY",
        render_memory_doc("全局记忆", user_pinned="- 先讲例子再给形式定义\n- 不要大段客套"),
        kind="index",
        title="全局记忆",
        actor="user",
        now=T0,
    )
    svc = SimpleNamespace(pool=services.pool, memory_files=pg_files, deep=None, gateway=None, actions=None,
                          clock=services.clock, new_id=services.new_id)
    items = rsi_runs._memory_items(svc, uid, max_items=1)
    assert items == ["先讲例子再给形式定义"]

    rounds = rsi_runs._harness(svc)
    assert isinstance(rounds.deps.rsi_ledger, PgHarnessRsiStore)
    assert rounds.deps.memory_items(uid) == ["先讲例子再给形式定义", "不要大段客套"]


# ---- Service rejection & discard write user_rejected FailedMutation ----


def test_c22_bot_action_reject_and_patch_discard_record_failed_mutation(client, services):
    signup(client, "u1")
    ledger = ActionLedger(services.pool, services.clock, services.new_id, {})
    ledger.register(
        METHOD_KIND,
        RsiExecutor(services.pool, lambda uid, lock: rsi_runs.rsi_decider(services, uid, lock), services.clock),
    )
    services.actions = ledger

    # Seed an asked harness_change + matching action ledger proposal
    with services.pool.connection() as conn:
        rid = harness_rsi.start_round(conn, "u1", finding="回答太长", now=T0)
        harness_rsi.finish_round(
            conn, rid, "asked", reason="等待批准", signal_ids=[], cases=[],
            candidates=[], comparisons=[], decision={}, diff={}, cost=0.0,
            improver_run_id=None, now=T0,
        )
        bare_cid = harness_rsi.record_change(
            conn, "u1", rid, {"keys": [{"key": "H1.write", "after": "更简洁"}]},
            "asked", reason="缩短回答长度", now=T0,
        )
    cid = f"h_{bare_cid}"
    action = ledger.propose(
        "u1",
        kind=METHOD_KIND,
        scope=RSI,
        key=f"harness:u1:{bare_cid}",
        summary="缩短回答长度",
        why="回答偏长",
        content={"change_id": cid, "kind": "H"},
        source="bot",
    )

    # User clicks「不要」 via POST /wiki/bot/actions/{id}/reject
    r = client.post(f"/wiki/bot/actions/{action.action_id}/reject", headers=H("u1"))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "rejected"

    # Visible via GET /wiki/harness/failed-mutations (end-to-end)
    fm = client.get("/wiki/harness/failed-mutations", headers=H("u1"))
    assert fm.status_code == 200, fm.text
    rows = fm.json()
    assert len(rows) == 1
    assert rows[0]["failed_stage"] == "user_rejected"
    assert bare_cid in rows[0]["mutation_id"] or bare_cid in rows[0]["summary"]

    # Also test POST /wiki/rsi/patches/{id}/discard for L2 code patch review
    class FakePatchSource:
        prefix = "forgep:"

        def list(self, user_id):
            return []

        def undo(self, user_id, change_id, *, now):
            raise ValueError("not applied")

        def discard(self, user_id, change_id, *, now):
            return ChangeOut(
                patch_id=change_id,
                track="H",
                status="rejected",
                summary="放弃的代码补丁",
                why="用户不需要此改动",
                signals=(),
                at=now,
                can_undo=False,
            )

    services.change_sources = (FakePatchSource(),)
    rd = client.post("/wiki/rsi/patches/forgep:cand1/discard", headers=H("u1"))
    assert rd.status_code == 200, rd.text
    rows_after = client.get("/wiki/harness/failed-mutations", headers=H("u1")).json()
    ids = {row["mutation_id"] for row in rows_after}
    assert "rej_forgep:cand1" in ids
    discarded = next(row for row in rows_after if row["mutation_id"] == "rej_forgep:cand1")
    assert discarded["failed_stage"] == "user_rejected"
    assert discarded["scope"] == "forge_patch"


# ---- Thumbs-down is strong (not weak); stop / cancel / immediate rewrite are weak ----


def test_c25_thumbs_down_does_not_write_weak_signal_but_stop_does(tmp_path, services):
    assistant = make_assistant_service(tmp_path, [ChatTurn(text="测试回答")])
    services.assistant = assistant
    services.enable_lab = True
    c = TestClient(create_app(services), base_url="http://127.0.0.1")
    signup(c, "u1")

    sid = c.post("/assistant/sessions", json={"page_id": "p1"}, headers=H("u1")).json()["session_id"]
    resp = c.post(f"/assistant/sessions/{sid}/messages", json={"text": "解释一下"}, headers=H("u1"))
    assert resp.status_code == 200
    msgs = c.get(f"/assistant/sessions/{sid}", headers=H("u1")).json()["messages"]
    answer_id = msgs[1]["message_id"]

    # Explicit thumbs-down: strong signal recorded on session, ZERO weak signals written
    r_down = c.post(
        f"/assistant/sessions/{sid}/messages/{answer_id}/rating",
        json={"value": "down", "chips": ["太啰嗦"], "note": "回答太长了"},
        headers=H("u1"),
    )
    assert r_down.status_code == 200, r_down.text
    assert r_down.json()["value"] == "down"

    rsi_store = PgHarnessRsiStore(services.pool)
    assert rsi_store.list_weak_signals("u1") == []

    # Interrupting assistant generation via POST /assistant/sessions/{sid}/stop DOES write a weak signal
    stopped = []

    def fake_stop(uid: str, session_id: str) -> None:
        stopped.append((uid, session_id))

    assistant.stop = fake_stop  # type: ignore[method-assign]
    r_stop = c.post(f"/assistant/sessions/{sid}/stop", headers=H("u1"))
    assert r_stop.status_code == 204
    assert stopped == [("u1", sid)]

    weak = rsi_store.list_weak_signals("u1")
    assert len(weak) == 1
    assert weak[0].kind == "interrupted_generation"
    assert weak[0].failure_class == "assistant.interrupted_generation"
    assert weak[0].session_id == sid


def test_c25_page_run_cancel_writes_weak_signal(wiki, services):  # noqa: F811
    client, _ = wiki
    pid = new_page(wiki)
    rsi_store = PgHarnessRsiStore(services.pool)

    # 404 cancel writes no weak signal
    assert client.post(f"/wiki/pages/{pid}/run/cancel", headers=H("u1")).status_code == 404
    assert rsi_store.list_weak_signals("u1") == []

    # Cancelling an active write run writes interrupted_generation weak signal
    run_id, _ = live_run(services, pid)
    r_cancel = client.post(f"/wiki/pages/{pid}/run/cancel", headers=H("u1"))
    assert r_cancel.status_code == 204, r_cancel.text

    weak = rsi_store.list_weak_signals("u1")
    assert len(weak) == 1
    assert weak[0].kind == "interrupted_generation"
    assert weak[0].failure_class == "page.interrupted_generation"
    assert weak[0].session_id == f"page_run:{run_id}"


def test_c25_immediate_page_rewrite_writes_weak_signal(wiki, services):  # noqa: F811
    client, script = wiki
    pid = new_page(wiki)
    rsi_store = PgHarnessRsiStore(services.pool)

    # Initial page organize (fresh=false) does NOT write immediate_rewrite
    script_page(script)
    r_first = client.post(f"/wiki/pages/{pid}/organize", headers=H("u1"))
    assert r_first.status_code == 200
    assert rsi_store.list_weak_signals("u1") == []

    # Immediate rewrite on a written page (fresh=true) DOES write immediate_rewrite weak signal
    script_page(script)
    r_fresh = client.post(f"/wiki/pages/{pid}/organize?fresh=true", headers=H("u1"))
    assert r_fresh.status_code == 200
    weak = rsi_store.list_weak_signals("u1")
    assert len(weak) == 1
    assert weak[0].kind == "immediate_rewrite"
    assert weak[0].failure_class == "page.immediate_rewrite"
    assert pid in weak[0].summary
