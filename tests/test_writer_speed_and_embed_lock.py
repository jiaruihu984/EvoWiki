import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from evowiki.agent import dbos_app
from evowiki.agent.tools import ToolContext
from evowiki.bot.diffs import shown_body
from evowiki.deep.agent import _parallel_sections
from evowiki.deep.contracts import (
    AssetMeta,
    BlockLook,
    RefineDraft,
    RefinedSection,
    RenderCheck,
    embed_block,
)
from evowiki.deep.evoui import asset_fence
from evowiki.deep.evoui.contracts import EvoUIBlock
from evowiki.deep.tools import (
    FinishArgs,
    FinishTool,
    PlanPageArgs,
    Workspace,
    WriteSectionArgs,
    WriteSectionTool,
    without_interactives,
)
from evowiki.deep.visual import _SceneChecker
from evowiki.goals.reading_annotations import KeyQuote
from evowiki.llm.chat import ChatMessage, ChatRequest, ChatTurn, ToolCall, ToolDef
from evowiki.retrieval import embed
from evowiki.wikiapp.page_runs import milestone_frames, page_queue
from evowiki.wikiapp.refine_apply import _body, stored_images
from evowiki.wikiapp.teach_seed import exemplar_text
from evowiki.wikiapp.wiki_schemas import SectionDeltaEvent, WriterEvent
from tests.deep.test_contracts import PLAN, _ix, _sec

ARGS = {
    "section_id": "s",
    "heading": "h",
    "role": "explain",
    "depth": "quick",
    "cue": "c",
    "answer": "d",
    "body": "a\r\nb",
}


def test_one_write():
    args = WriteSectionArgs(
        **ARGS,
        keys=["a", "b"],
        simplifications=["old"],
        lecture=[{"narration": "a draft of the time the writer also wrote the lecture"}],
    )
    assert "simplifications" not in args.model_json_schema()["properties"]
    assert args.keys == [KeyQuote(quote="a"), KeyQuote(quote="b")]
    assert args.body == "a\nb"
    ws = Workspace(None)
    ws.plan = PLAN
    assert not WriteSectionTool(ws)._run(args).error
    check = {"options": ["A", "B", "C"], "answer": 1, "misconceptions": ["x", "y"]}
    plan = PlanPageArgs(
        plan={"one_at_a_time": ["h"], "spoken_answer": "yes", "practice": "none"},
        outline={"sections": [{"role": "check", "check": check}]},
    )
    assert plan.outline.sections[0].check.misconceptions == ("x", "", "y")


def test_placeholders():
    marker = "{{interactive:pair-builder}}"
    for body in ["x " + marker, marker + "\r\n" + marker]:
        with pytest.raises(ValidationError):
            RefineDraft(page_id="p", plan=PLAN, sections=[_sec(body=body)], interactives=[_ix()])
    draft = RefineDraft(
        page_id="p", plan=PLAN, sections=[_sec(body="x\r\n" + marker)], interactives=[_ix()]
    )
    assert draft.sections[0].body == "x\n" + marker
    legacy = draft.model_copy(update={"sections": (_sec(body="{{interactive:gone}} " + marker),)})
    assert without_interactives(legacy, {"gone"}).sections[0].body == marker


def test_assets():
    block = EvoUIBlock(
        type="evoui",
        title="t",
        question="q",
        state={},
        derived={},
        fallback="f",
        body={
            "kind": "stack",
            "children": [{"kind": "svg", "images": [{"id": "i", "asset": "d"}]}],
        },
    )
    assert (
        stored_images(block, {"d": "real"})["body"]["children"][0]["images"][0]["asset"] == "real"
    )
    meta = AssetMeta(
        asset_id="real",
        page_id="p",
        section_id="s",
        interactive_id="demo",
        title="t",
        height=800,
        sha256="0" * 64,
        check=RenderCheck(interactive_id="demo", ok=True),
    )
    fence = embed_block(meta, "old")
    assert fence == "```evoui\nasset: real\nkind: html\nid: demo\ntitle: t\nheight: 800\n```"
    assert (
        _body("{{interactive:demo}}", ("old",), {"demo": SimpleNamespace(meta=meta)}, {}) == fence
    )
    for text in [fence, "```embedded-html\ntitle: t\n```"]:
        assert shown_body(text, {}, lambda _: "t") == "〔互动：t〕"
        assert "交互" in exemplar_text(text) and "```" not in exemplar_text(text)


def test_a_picture_preference_is_reminded_once():
    ws = Workspace(None)
    ws.plan = PLAN
    ws.sections["s"] = RefinedSection(**ARGS)
    ws.memory_snapshot = "- 请配图"
    finish = FinishTool(ws, "p", None, {})
    assert "核心概念图" in finish._run(FinishArgs(self_check=[])).content
    assert not ws.finished
    finish._run(FinishArgs(self_check=[]))
    assert ws.finished
    check = RenderCheck(interactive_id="b", ok=True)
    checker = _SceneChecker(
        SimpleNamespace(
            check_block=lambda: check, look_block=lambda: BlockLook(shots=(("a", "b"),))
        )
    )
    checker.check_block()
    assert not checker.look_block().shots


def test_concurrent_sections():
    ready = Barrier(2, timeout=5)
    changed = []
    ws = Workspace(None, on_change=lambda _, sid: changed.append(sid))
    ws.plan = PLAN
    tool = WriteSectionTool(ws)
    req = ChatRequest(
        purpose="deep.write",
        prompt_version="v",
        subject="p",
        system="s",
        messages=(ChatMessage(role="user", text="write"),),
        tools=(ToolDef(name="write_section", description="write", parameters={}),),
    )

    def converse(role, request, account):
        ready.wait()
        sid = "s1" if "s1" in request.messages[-1].text else "s2"
        call = ToolCall(id=sid, name="write_section", args={**ARGS, "section_id": sid})
        return ChatTurn(tool_calls=(call,)), None

    gw = SimpleNamespace(converse=converse, durable_step=lambda name, account, run: run())
    _parallel_sections(
        ws, gw, None, req, [tool], ToolContext(user_id="u", session_id="s"), {"s1", "s2"}, [], None
    )
    assert sorted(changed) == ["s1", "s2"]


def test_queue_and_milestones(monkeypatch):
    monkeypatch.setattr(
        dbos_app, "queue", lambda name, partition_concurrency: partition_concurrency
    )
    monkeypatch.delenv("EVOWIKI_PAGE_CONCURRENCY", raising=False)
    assert page_queue() == 2
    for value, expected in [("3", 3), ("0", 1), ("bad", 2)]:
        monkeypatch.setenv("EVOWIKI_PAGE_CONCURRENCY", value)
        assert page_queue() == expected
    release = Event()

    def items():
        yield "outline", WriterEvent(model="m")
        yield "section_delta", SectionDeltaEvent(section_id="s", cue="c", body=asset_fence("a"))
        yield "writer", WriterEvent(model="m", fallback=True)
        release.wait(2)

    stages = []
    for name, data in milestone_frames(items(), "p", slow_after=0.05):
        if name == "stage":
            stages.append(data["stage"])
            assert data["page_id"] == "p"
            if data["stage"] == "slow_warning":
                release.set()
                assert data["section_id"] == "s" and data["attempt"] == 2
    assert stages == ["outline", "section_delta", "visual", "retrying", "slow_warning"]


def test_single_flight(monkeypatch):
    monkeypatch.setattr(embed, "_SHARED", {})
    loads = []

    class Model:
        @staticmethod
        def list_supported_models():
            return [{"model": "intfloat/multilingual-e5-small", "dim": 384}]

        def __init__(self, model_name, cache_dir):
            loads.append((model_name, cache_dir))

    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=Model))
    ready = Barrier(4, timeout=5)

    def get(_):
        ready.wait()
        return embed.embedder_from_env({})._load()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(get, range(4)))) == 1
    ((model, directory),) = loads
    assert model == "intfloat/multilingual-e5-small"
    assert "temp" not in Path(directory.lower()).parts
    assert Path(directory).name == "fastembed"


def test_embed_configuration(monkeypatch):
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert Path(embed.FastEmbedEmbedder().cache_dir) == Path.home() / ".cache" / "evowiki" / "fastembed"
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", "my-cache")
    assert embed.FastEmbedEmbedder().cache_dir == "my-cache"
    assert embed.embedder_from_env({"EVOWIKI_EMBED_MODEL": "other"}).id == "fastembed:other"


def test_fastembed_registration_without_download():
    pytest.importorskip("fastembed")
    model = embed.FastEmbedEmbedder()
    assert model.dim == 384
    assert model.model_version == "intfloat/multilingual-e5-small@d384"


def test_image_placement_errors():
    for body in ("x {{image:pic}}", "{{image:pic}}\r{{image:pic}}"):
        with pytest.raises(ValidationError, match="单独一行"):
            RefineDraft(page_id="p", plan=PLAN, sections=[_sec(body=body)])
