"""Disposable Postgres backend for real Obsidian's learning-review walkthrough."""

import argparse
from pathlib import Path
from uuid import uuid4

import uvicorn
from fastapi.testclient import TestClient

from evowiki.actions.ledger import ActionLedger
from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.llm.gateway import Gateway
from evowiki.llm.log import CallLog
from evowiki.llm.models import GatewayConfig, ModelRef
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.retrieval.embed import HashingEmbedder
from evowiki.service.app import create_app
from evowiki.service.deps import Services, build_assistant
from evowiki.store.db import make_pool
from evowiki.store.rsi import PgRsiStore
from evowiki.teach.contracts import RsiSettings
from evowiki.wikiapp.page_run_store import PgPageRunStore
from evowiki.wikiapp.page_runs import InlinePageRuns
from evowiki.wikiapp.repo import PgRepo
from tests.pg import build_template, drop_database, fresh_database, start_admin_url
from tests.runtime.helpers import FixedClock, seed_runtime
from tests.service.conftest import H, Ids
from tests.service.test_wiki_api import organized_page
from tests.wikiapp.fake_writer import writing
from tests.wikiapp.script import Script

USER = "u1"  # organized_page creates this user.
SECTION = "s4"
EXPLANATION = "z 分数表示离均值有几个标准差。z=-1 就是比均值低一个标准差。"
REVIEW_PROMPT = "考考我这页"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8957)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    admin, _ = start_admin_url()
    build_template(admin)
    url, db = fresh_database(admin)
    pool = make_pool(url)
    try:
        serve(pool, args.port, args.out)
    finally:
        pool.close()
        drop_database(admin, db)


def serve(pool, port: int, out: Path):
    repo = PgRepo(pool)
    clock = FixedClock()
    script = Script()
    svc = Services(pool=pool, ctx=seed_runtime(pool), clock=clock, embedder=HashingEmbedder(),
                   gateway=script.gateway(), new_id=Ids(),
                   runs=InlinePageRuns(store=PgPageRunStore(pool)), page_writing=writing(repo))
    app = create_app(svc)
    client = TestClient(app, base_url="http://127.0.0.1")
    pid = organized_page((client, script))
    PgRsiStore(pool).put_settings(USER, RsiSettings(cycle="manual"))
    budget = client.patch("/usage/settings", headers=H(USER), json={"confirm_budget": True})
    budget.raise_for_status()
    explanations = []

    def explain(_model, request):
        last_user = max(i for i, m in enumerate(request.messages) if m.role == "user")
        if REVIEW_PROMPT not in request.messages[last_user].text:
            explanations.append(request)
            return ChatTurn(text=EXPLANATION)
        if any(m.role == "tool" for m in request.messages[last_user + 1:]):
            return ChatTurn(text="请在复习卡上答题。")
        return ChatTurn(tool_calls=(ToolCall(
            id="open-page-review", name="open_review", args={"this_page": True},
        ),))

    ref = ModelRef(provider="scripted", model="learning-journey")
    gateway = Gateway(GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
                      CallLog(out / f"calls-{uuid4().hex}.jsonl"), mode="record",
                      providers={"scripted": ScriptedChatProvider("scripted", explain)})
    svc.actions = ActionLedger(pool, clock, svc.new_id, executors={})
    svc.assistant = build_assistant(pool, gateway, svc.ctx.content, svc.embedder, clock, svc.new_id,
                                    ledger=svc.actions)
    page = repo.load(USER).state.pages[pid].page
    check = next(s.check for s in page.outline.sections if s.id == SECTION)
    assert check is not None

    @app.get("/test/learning-review")
    def state():
        learner = repo.load(USER)
        return {"user": USER, "page": pid, "section": SECTION, "cell": check.cell,
                "wrong": (check.answer + 1) % len(check.options), "key": check.answer,
                "stem": check.stem, "explanation": EXPLANATION, "review_prompt": REVIEW_PROMPT,
                "explanations": len(explanations),
                "aspect_seq": learner.aspect_seq, "mastery": learner.k.belief(check.cell, clock()).m,
                "last_tested": learner.k.memory(check.cell).last_tested}

    @app.post("/test/delay-learning-review")
    def advance():
        return {"now": clock.advance(days=63)}

    uvicorn.run(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
