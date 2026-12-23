"""deep.visual, deep.visual.look, deep.visual.recheck and deep.scene (the
visualization step behind draw_visual, `deep.visual.VisualStep` / `deep.scene.SceneStep`) offline
cases. Scripted gateways and fake render checkers only (the fakes of tests/deep/test_visual.py and
tests/deep/test_scene.py).

What each call carries and what its answer becomes: a drawing call (`deep.visual`) is told the page
title, goal, what the learner knows, the section and the writer's three answers (what is invisible,
what to draw, what to touch), and its program becomes an `app` block; the
optional read-only screenshot review (`deep.visual.look`) routes only through the user's explicit
`vision` role and fails open on errors so a valid drawing is never discarded; the scene call
(`deep.scene`) gets the same brief and its markup is compiled into a block, a bad reply goes back
once with the reason."""

import base64
import hashlib

from evowiki.deep.scene import SceneStep
from evowiki.deep.visual import (
    LOOK_PURPOSE,
    PURPOSE,
    VISION_LOOK_SYSTEM,
    _run_vision_look,
)
from evowiki.llm.chat import ChatTurn, ImagePart
from evowiki.llm.gateway import ProviderUnavailableError
from evowiki.llm.usage import Account
from tests.deep.test_scene import BRIEF as SCENE_BRIEF
from tests.deep.test_scene import GOOD, Checker, Gw
from tests.deep.test_visual import BRIEF, HTML, Eyes, Model, reply, step

PURPOSES = ("deep.visual", "deep.visual.look", "deep.visual.recheck", "deep.scene")


def _text(request) -> str:
    return "".join(m.text or "" for m in request.messages)


def test_the_drawing_call_carries_the_page_the_section_and_the_writers_three_answers():
    assert PURPOSE == "deep.visual"
    m = Model("说不清", "还是说不清", reply(), "<keep/>")   # the markup route fails, a program is drawn, the look keeps it
    got = step(m, Eyes()).draw(BRIEF)
    first = next(r for r in m.requests if r.purpose == "deep.visual")
    text = _text(first)
    for needed in ("度分布", "懂度", "刚开始学", BRIEF.heading, BRIEF.body,
                   BRIEF.invisible, BRIEF.draw, BRIEF.touch):
        assert needed in text
    assert got.block.block.body["kind"] == "app" and got.block.block.body["html"] == HTML


def test_the_scene_call_carries_the_brief_and_its_markup_becomes_a_block():
    gw = Gw([GOOD])
    got = SceneStep(gw=gw, account=None, checker=Checker(), page_id="p", title="度分布", goal="懂度",
                    known="刚开始学").draw(SCENE_BRIEF)
    request = gw.last
    assert request.purpose == "deep.scene"
    text = _text(request)
    for needed in ("度分布", "懂度", "刚开始学", SCENE_BRIEF.heading, SCENE_BRIEF.body,
                   SCENE_BRIEF.invisible, SCENE_BRIEF.draw, SCENE_BRIEF.touch):
        assert needed in text
    assert got.block.block.title == "短" and got.block.block.body["kind"] == "svg"


def test_vision_look_routes_through_explicit_vision_and_fails_open(monkeypatch):
    assert LOOK_PURPOSE == "deep.visual.look"
    raw_png = b"\x89PNG\r\n\x1a\n"
    shot = ImagePart(
        media_type="image/png",
        sha256=hashlib.sha256(raw_png).hexdigest(),
        data_b64=base64.b64encode(raw_png).decode(),
    )
    acct = Account(user_id="u1", group="page")

    # 1. No account -> skipped_no_vision with zero calls
    calls: list = []
    status, review, keep = _run_vision_look(
        object(), None, calls, page_id="p1", block_id="b1", language="zh",
        prompt_version="visual@v9", parts=(shot,), prompt_text="检查图示",
    )
    assert (status, review, keep) == ("skipped_no_vision", "", True) and not calls

    # 2. Explicit vision unconfigured -> skipped_no_vision with zero calls
    monkeypatch.setattr("evowiki.sources.vision_pages._explicit_vision_routable", lambda gw, uid: (False, ""))
    status, review, keep = _run_vision_look(
        object(), acct, calls, page_id="p1", block_id="b1", language="zh",
        prompt_version="visual@v9", parts=(shot,), prompt_text="检查图示",
    )
    assert (status, review, keep) == ("skipped_no_vision", "", True) and not calls

    # 3. Explicit vision configured -> sends deep.visual.look billed to group="vision"
    monkeypatch.setattr("evowiki.sources.vision_pages._explicit_vision_routable", lambda gw, uid: (True, "openai/gpt-5.4"))

    class _LookGw:
        def __init__(self, reply_or_exc):
            self.reply_or_exc = reply_or_exc
            self.seen: list[tuple[str, object, Account | None]] = []

        def converse(self, role, req, *, account=None):
            self.seen.append((role, req, account))
            if isinstance(self.reply_or_exc, Exception):
                raise self.reply_or_exc
            return ChatTurn(text=self.reply_or_exc), object()

    gw = _LookGw("<review>标签清晰无遮挡</review><keep/>")
    status, review, keep = _run_vision_look(
        gw, acct, calls, page_id="p1", block_id="b1", language="zh",
        prompt_version="visual@v9", parts=(shot,), prompt_text="检查图示",
    )
    assert (status, review, keep) == ("ran", "标签清晰无遮挡", True)
    assert len(calls) == 1 and len(gw.seen) == 1
    role, req, used_acct = gw.seen[0]
    assert role == "generator" and req.purpose == "deep.visual.look"
    assert req.system == VISION_LOOK_SYSTEM and used_acct == Account(user_id="u1", group="vision")

    # 4. Provider error fails open so a valid drawing is never discarded
    fail_gw = _LookGw(ProviderUnavailableError("timeout"))
    status, review, keep = _run_vision_look(
        fail_gw, acct, calls, page_id="p1", block_id="b1", language="zh",
        prompt_version="visual@v9", parts=(shot,), prompt_text="检查图示",
    )
    assert (status, review, keep) == ("failed", "", True)
