"""T-11 assistant seams, real storage and scripted model calls."""
import json
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from PIL import Image

from evowiki.actions.ledger import ActionLedger
from evowiki.agent.tools import Reply
from evowiki.assistant.attachments import MAX_TURN_ATTACHMENT_BYTES, attachment_out, place
from evowiki.assistant.contracts import MessageIn, SessionCreateIn
from evowiki.assistant.loop.context import TurnDeps
from evowiki.assistant.loop.prompts import CORE_RULES
from evowiki.assistant.loop.resumes import resumes
from evowiki.assistant.loop.runner import run_turn
from evowiki.assistant.pending import ConfirmTool, proposal_op
from evowiki.assistant.service import AssistantService
from evowiki.assistant.tools.actions.common import card_of
from evowiki.assistant.tools.check import AskCheckTool
from evowiki.assistant.tools.rough import record_typed
from evowiki.assistant.turn_skills import TurnSkills
from evowiki.assistant.wiki import ApplyRefused, WikiApplier, WikiData, WikiPages
from evowiki.bot import executors_assistant as ex
from evowiki.bot.bot_schemas import ActionOut
from evowiki.bot.executors_graph import NodeSplitExecutor
from evowiki.bot.executors_prefs import PreferenceExecutor
from evowiki.bot.practice import PracticeDraft, fits
from evowiki.conversation.session import MemorySessionStore, fold
from evowiki.llm import live_models
from evowiki.service.deps import _sees, build_assistant
from evowiki.sources import store
from evowiki.sources.add_source import Unreadable, add_source
from evowiki.sources.images import check_image, prepare_image
from evowiki.sources.parse import parse_bytes
from evowiki.sources.parsed import ParseError
from evowiki.sources.uses import ask_only
from evowiki.wikiapp.page_version import section_fingerprint
from tests.assistant import test_rough as rough
from tests.assistant.attach_fakes import image, png, src
from tests.assistant.test_action_tools import INFO
from tests.assistant.test_attachments import run_plan
from tests.assistant.test_wiki_adapter import gateway
from tests.bot.test_actions_drafts import DraftExecutor, new_id, propose
from tests.runtime.helpers import make_user
from tests.service import conftest
from tests.service.conftest import H, signup
from tests.sources.test_cleanup import NOW, add

client = conftest.client
services = conftest.services


@pytest.mark.parametrize("data", [b"broken", png()[:-1], png()[:-20], b"RIFF1234WAVEbad", b"RIFF1234WEBPbad"])
def test_bad_upload(pool, data):
    make_user(pool, "u1")
    with pytest.raises(ParseError):
        check_image(data)
    with pytest.raises(ParseError):
        parse_bytes("image", data, title_hint="x")
    with pytest.raises(Unreadable):
        add_source(pool, None, "u1", fetcher=None, upload=NS(filename="x.webp", file=BytesIO(data)),
                   fields={}, use="ask", clock=lambda: NOW, new_id=new_id, source_added=None)


def test_exif():
    buf = BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (40, 20)).save(buf, "JPEG", exif=exif)
    media, out = prepare_image(buf.getvalue())
    with Image.open(BytesIO(out)) as im:
        assert im.size == (20, 40) and media == "image/jpeg"
        assert im.getexif().get(274, 1) == 1


@pytest.mark.parametrize("status,data", [("failed", png()), ("ready", b"bad"), ("ready", None)])
def test_carried(status, data):
    items = [(image("bad", status=status), data)]
    p = place([("old", ["bad"], False)], ("new", []), [])
    for sees in (True, False):
        result, _ = run_plan(p, items, sees=sees)
        assert not result.parts and not result.needs_eyes and result.reads["bad"].mode == "unseen"
    if data == b"bad":
        with pytest.raises(ParseError):
            run_plan(place([], ("new", ["bad"]), []), items, sees=True)


def test_orphan(pool):
    make_user(pool, "u1")
    add(pool, "temp", 31, ["ask"])
    add(pool, "manual", 31, [])
    with pool.connection() as conn:
        store.set_origin(conn, "u1", "temp", "chat_temp")
        conn.execute("delete from source_use where source_id='temp'")
        assert store.stale_ask_only(conn, before=NOW-timedelta(days=30)) == [("u1", "temp")]
        row = store.get_source(conn, "u1", "temp")
    assert ask_only([], origin=row.origin) and not ask_only([])
    assert not ask_only([{"use": "supplement"}], origin=row.origin)
    from evowiki.assistant.attachments import Attachment
    assert attachment_out(Attachment(row)).expires_at == NOW-timedelta(days=1)


def test_hints(tmp_path):
    cache = tmp_path / "models.json"
    cache.write_text(json.dumps({"models": {"gemini": ["future"]}, "prices": {},
                                 "hints": {"gemini/future": {"vision": True}}}))
    assert _sees(NS(spec=lambda _: NS(vision=False)), NS(provider="gemini", model="future"),
                 {live_models.ENV: str(cache)})


def test_providers(client, monkeypatch, tmp_path):
    signup(client)
    monkeypatch.setenv("EVOWIKI_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setenv("GEMINI_API_KEY", "fake-private-1234")
    url = "/wiki/setup/providers"
    rows = client.get(url, headers=H("u1")).json()["providers"]
    assert rows and all({"id", "provider_name", "configured", "key_tail", "status", "base_url"} <= r.keys() for r in rows)
    assert client.post(url, headers=H("u1"), json={"provider": "gemini", "remove": True}).status_code == 200
    rows = client.get(url, headers=H("u1")).json()["providers"]
    g = next(r for r in rows if r["id"] == "gemini")
    assert not g["configured"] and g["status"] == "unchecked"


def test_http_limits(services, client, tmp_path):
    signup(client)
    services.assistant = build_assistant(services.pool, gateway(tmp_path, [])[0], services.embedder,
                                         services.clock, services.new_id)
    headers = H("u1")
    sid = client.post("/assistant/sessions", headers=headers, json={}).json()["session_id"]
    url = f"/assistant/sessions/{sid}/messages"
    assert client.post(url, headers=headers, json={"attachments": [f"s{i}" for i in range(11)]}).status_code == 422
    with services.pool.connection() as conn:
        for i in range(2):
            row = src(f"s{i}", size=MAX_TURN_ATTACHMENT_BYTES//2+1)
            store.insert_source(conn, replace(row, sha256=str(i)), b"x", "application/pdf")
    r = client.post(url, headers=headers, json={"attachments": ["s0", "s1"]})
    assert r.status_code == 422 and "20 MB" in r.text


def test_closed():
    snap = NS(state=NS(drafts={"d": NS(map_id="m")}, closed_drafts={"d"}))
    repo = NS(load=lambda uid: snap)
    for name in ("ask_rough", "ask_check"):
        pend = NS(call=NS(name=name, args={"draft_id": "d"}), pause=NS(payload={}))
        assert resumes(NS(info=INFO, pending=pend), MessageIn(text="下一题"), WikiData(repo, lambda: NOW)) is None
    assert record_typed(repo, None, None, None, rough.CTX, "d", "新问题") is None
    tool = AskCheckTool(repo, None, None, None)
    args = {"pick_id": "d:1", "quiz": {"stem": "哪个选项？", "options": ["甲", "乙", "丙"], "answer": 0}}
    asked = NS(payload={"question": "哪个选项？", "options": ["甲", "乙", "丙"], "pick_id": "d:1"})
    assert "新问题" in tool.resume(args, rough.CTX, asked, Reply(text="新问题")).content


def test_grid(tmp_path):
    env = rough.MemoryRepo(["u1"]), rough.Script(), rough.Ids()
    rough.auto_probe(env[1])
    res, ids = rough.opened(env)
    sessions = MemorySessionStore()
    sessions.create(INFO)
    deps = TurnDeps(gateway=gateway(tmp_path, [])[0], tools=[rough.tool(env)], store=sessions,
                    data=WikiData(env[0], lambda: rough.NOW), new_id=env[2], clock=lambda: rough.NOW)
    list(run_turn(deps, INFO, MessageIn(text="开始", intent="diagnose", draft_id=res.draft.draft_id)))
    msg = MessageIn(text="不会", reply_data={"marks": dict.fromkeys(ids.values(), "dont")})
    events = list(run_turn(deps, INFO, msg))
    assert events[-1].type == "done", events
    assert events[-1].llm_calls == events[-1].cost_usd == 0
    text = "".join(e.text for e in events if hasattr(e, "at"))
    assert f"不会 {len(ids)} 个" in text and "已有一定了解" not in text
    assert "接下来先进入「认识黑壳虾」" in text
    assert fold(INFO, sessions.entries("s1")).turns[-1].answer == text



@pytest.mark.parametrize("kind,executor", [
    ("rule", PreferenceExecutor), ("goal_new", ex.GoalNewExecutor), ("page_split", ex.PageSplitExecutor),
    ("page_new", ex.PageNewExecutor), ("node_split", NodeSplitExecutor), ("path_edit", ex.PathEditExecutor)])
def test_draft(pool, kind, executor):
    make_user(pool, "u1")
    fake = DraftExecutor(pool)
    real = executor.__new__(executor)
    fake.revise, fake.summary_of = real.revise, real.summary_of
    ledger = ActionLedger(pool, lambda: NOW, new_id, {kind: fake})
    pages = [{"key": str(i), "title": f"题{i}"} for i in range(3)]
    content = {"pages": pages, "goal": "测试", "op": "postpone", "text": "旧规则",
               "blocks": [{"key": p["key"], "name": p["title"]} for p in pages]}
    row = propose(ledger, kind, level="ask", content=content)
    for n in (2, 1):
        draft = {"text": f"先举{n}个例子"} if kind == "rule" else {"pages": pages[:n]}
        fn = ledger.edit_draft if n == 2 else ledger.approve
        updated = fn("u1", row.action_id, draft=draft, expected_hash=row.content_hash)
        out = ActionOut.of(updated)
        assert out.draft_hash == out.content_hash != row.content_hash
        assert updated.summary != row.summary and out.summary == updated.summary
        row = updated
    assert row.status == "executed" and fake.executed_with == [row.content]


def test_skills_and_states():
    from evowiki.assistant.skills import skill_of_tools
    from tests.assistant.memory_ledger import MemoryLedger
    from tests.assistant.test_pending import _call_op

    op = _call_op({}).model_copy(update={"tool": "bot_settings"})
    ledger = MemoryLedger()
    row = propose(ledger, "page_revise", level="ask", content={"state": "failed"})
    state = NS(actions=[card_of(row)], quiet_actions=[], latest={}, proposals=[], skills=(), skill_refs=(),
               turns=[NS(message_id="prev", answer="ok", pending_ops=[op])])
    for resume in (None, "confirm"):
        sk = TurnSkills.of(NS(data=None, ledger=ledger), INFO, MessageIn(text="待确认"), state, "m", False, [], resume)
        owners = skill_of_tools(sk.lib)[op.tool]
        assert owners and set(owners) <= set(sk.act.preloaded)
        sk.ops.append(op)
        assert set(owners) <= set(sk.logged("a")["skills"]["carry"])
        sk.waiting_rows = [{"session_id": s, "title": s, "action_id": s} for s in ("s1", "s2")]
        lines = sk._ops_lines()
        assert "执行失败，没有生效" in lines
        assert "「s2」来自别的对话" in lines and lines.count("来自别的对话，") == 1




def test_undo_log():
    from evowiki.assistant.edit_executor import AssistantEditExecutor
    sessions = MemorySessionStore()
    sessions.create(INFO)
    sessions.append("s1", "e1", "user", {"message_id": "m", "text": "改"}, NOW)
    sessions.append("s1", "e2", "proposal", {"proposal_id": "p", "draft": {
        "kind": "rewrite_section", "page_id": "pg", "section_id": "s", "heading": "标题", "text": "文", "why": "修改"}}, NOW)
    executor = AssistantEditExecutor(Mock(), sessions, lambda: NOW, new_id)
    row = NS(content={"session_id": "s1", "proposal_id": "p"}, undo={"section_id": "s"})
    executor.mirror(row, "accepted")
    assert fold(INFO, sessions.entries("s1")).turns[0].edits
    executor.undo(None, "u1", row)
    state = fold(INFO, sessions.entries("s1"))
    assert state.decisions["p"] == state.latest["p"].status == "undone" and not state.turns[0].edits


def test_trashed(tmp_path):
    snap = NS(state=NS(trashed_pages={"p"}, pages={"p": object()}))
    repo = NS(load=lambda uid: snap)
    data = WikiData(repo, lambda: NOW)
    applier = WikiApplier(repo, lambda: NOW, new_id)
    assert WikiPages(repo).get("u1", "p") is data.page("u1", "p") is None
    assert data.page_version("u1", "p") is data.section_version("u1", "p", "s") is None
    with pytest.raises(ApplyRefused):
        applier._patched(snap, NS(page_id="p"), NOW)
    with pytest.raises(ApplyRefused):
        applier.undo_edit("u1", {"page_id": "p", "section_id": "s"})
    deps = TurnDeps(gateway=gateway(tmp_path, [])[0], tools=[], store=MemorySessionStore(),
                    data=data, clock=lambda: NOW, new_id=new_id)
    with pytest.raises(LookupError):
        AssistantService(deps, applier).create_session("u1", SessionCreateIn(page_id="p"))


def test_sections():
    from evowiki.actions.ledger import ActionRefused
    from evowiki.bot.practice import DeepPracticeWriter
    rec = NS(page=NS(outline=NS(sections=[NS(id=s, heading=s) for s in ("s1", "s2")]),
                     texts={"s1": NS(body="原文"), "s2": NS(body="另一节")},
                     state=lambda _sid: NS(pinned=False)), has_body=True)
    version = section_fingerprint(rec, "s1")
    draft = PracticeDraft.model_construct(page_id="p", section_id="s1", section_heading="s1", section_version=version)
    rec.page.texts["s2"].body = "变了"
    assert fits(rec, draft)
    rec.page.texts["s1"].body = "变了"
    assert not fits(rec, draft)
    repo = NS(load=lambda uid: NS(state=NS(pages={"p": rec})))
    with pytest.raises(ActionRefused) as exc:
        DeepPracticeWriter(repo, None, None, None, None).add("u1", draft, None, None)
    assert exc.value.stale


def test_routing_and_results():
    from evowiki.assistant.tools.actions.registry import build_action_tools
    from evowiki.assistant.tools.read_more import build_read_tools
    from tests.assistant.memory_ledger import MemoryLedger
    tools = {t.spec.name: t.spec.description for t in build_action_tools(Mock()) + build_read_tools(Mock())}
    # the whole route is a standing rule; each tool says only when it is the one to use
    assert all(x in CORE_RULES for x in ("交互练习卡", "make_cards", "open_review", "今天"))
    assert all(x in tools["open_review"] for x in ("交互练习卡", "make_cards", "今天"))
    assert "open_review" in tools["make_cards"] and "open_review" in tools["add_practice"]
    ledger = MemoryLedger()
    for kind in ("page_practice", "page_revise"):
        ledger.record("u1", kind=kind, key=kind, source="assistant", summary="生成", scope="page_body",
                      content={}, result={"block_id": "blk"})
        row = ledger.get_by_key(kind)
        assert ActionOut.of(row).result["block_id"] == card_of(row).result["block_id"] == "blk"


def test_restart(monkeypatch):
    from evowiki.service import deps
    ledger = Mock()
    svc = NS(actions=ledger, new_id=new_id)
    row = NS(status="proposed", content={"page_id": "p", "session_id": "s1",
             "illustration": {"section_id": "s", "request": "画图"}}, action_id="a",
             source="assistant", content_hash="h", summary="配图", why="图")
    monkeypatch.setattr(deps, "assistant_illustrate", Mock())
    ledger.propose_unless.return_value = (Mock(), True)
    deps.restart_revise(svc, "u1", row)
    assert ledger.propose_unless.call_args.kwargs["content"]["session_id"] == "s1"

    svc.pool, svc.runs, svc.clock = Mock(), Mock(), lambda: NOW
    row.content = {"page_id": "p", "session_id": "s1", "source_ids": ["src"]}
    monkeypatch.setattr(deps, "start_revise", Mock(return_value=(NS(action_id="new"), True)))
    deps.restart_revise(svc, "u1", row)
    ledger.set_content_keys.assert_called_once_with("u1", "new", {"session_id": "s1"})


def test_keep_after_upload(pool):
    from evowiki.wikiapp.source_events import source_added
    from tests.sources.test_uses import Runs
    make_user(pool, "u1")
    runs = Runs()

    def upload(use):
        return add_source(pool, runs, "u1", fetcher=None, upload=NS(filename="截图.png", file=BytesIO(png())),
                          fields={}, use=use, clock=lambda: NOW, new_id=new_id, source_added=source_added)

    row, created = upload("ask")
    assert created and row.origin == "chat_temp"
    with pool.connection() as conn:
        conn.execute("delete from source_use where source_id=%s", (row.source_id,))
    kept, created = upload(None)
    assert not created and kept.source_id == row.source_id
    with pool.connection() as conn:
        assert [r["use"] for r in store.uses_of(conn, "u1", row.source_id)] == ["supplement"]
    assert [j.mode for j in runs.started] == ["ask", "full"]


@pytest.mark.parametrize("language", ["zh", "en"])
def test_rough_mastered(monkeypatch, language):
    from evowiki.assistant.tools.rough import rough_reply
    from evowiki.wikiapp import progress
    monkeypatch.setattr(progress, "goal_step", lambda *a: NS(kind="none"))
    snap = NS(state=NS(language=language, maps={"m": object()}), kview=lambda now: None)
    text = rough_reply(snap, "m", {"a": "know", "b": "know"}, NOW)
    assert ("2 mastered" in text and "Start learning" in text if language == "en"
            else "掌握 2 个" in text and "左侧点开始学习" in text)




def test_bad_image_http(client):
    signup(client)
    r = client.post("/wiki/sources", headers=H("u1"), files={"file": ("截图.png", png()[:-1], "image/png")},
                    data={"use": "ask"})
    assert r.status_code == 422 and "无法打开该图片" in r.text


def test_carried_pdf_and_deleted():
    from tests.assistant.attach_fakes import doc

    def broken(data, pages):
        raise ParseError("损坏")

    items = [(doc("bad", ["图"], figures=(1,)), b"bad"), (image("gone", deleted=True), None)]
    p = place([("old", ["bad", "gone"], False)], ("new", []), [])
    result, _ = run_plan(p, items, sees=True, render=broken)
    assert result.reads["bad"].mode == "unseen" and not result.parts and not result.needs_eyes


def test_auto_proposal_confirm():
    from tests.assistant.memory_ledger import MemoryLedger, RecordingExecutor
    ledger = MemoryLedger({"assistant_edit": RecordingExecutor()})
    ledger.level = Mock(return_value="auto_undo")
    payload = {"proposal_id": "p", "page_title": "测试页面", "draft": {
        "kind": "rewrite_section", "page_id": "pg", "section_id": "s", "heading": "标题", "text": "文", "why": "修改"}}
    op = proposal_op("s1", payload, "改写")
    confirm = ConfirmTool(None, None, ledger, message_id=lambda: "m")
    result = confirm._execute(op, "好", rough.CTX)
    assert not result.error
    [row] = ledger.rows.values()
    assert row.level == "auto_undo" and row.status == "executed" and "测试页面" in row.summary
    ledger.level.assert_called_once_with("u1", "page_body")
