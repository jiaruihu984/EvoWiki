"""Card C5 regression tests: planner language handling, shared embedder &
web_search_fn wiring + hiding disabled web_search, and fenced/defused notes."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from evowiki.assistant.tools.actions.common import ActionDeps
from evowiki.assistant.tools.actions.registry import build_action_tools
from evowiki.goals.language import Language
from evowiki.llm.chat import ChatTurn
from evowiki.llm.gateway import Gateway, GatewayConfig
from evowiki.llm.models import ModelRef
from evowiki.llm.scripted import ScriptedChatProvider
from evowiki.nodes.model import NodeGraph, NodeRec
from evowiki.service.wiring.assistant_wiring import build_assistant
from evowiki.wikiapp.events import ConceptName, GraphSaved, LanguageSet, WikiEvent
from evowiki.wikiapp.repo import Commit, MemoryRepo
from tests.assistant.memory_ledger import MemoryLedger
from tests.runtime.llm_helpers import MemoryCallLog

TS = datetime(2026, 12, 22, 1, 0, tzinfo=UTC)


class _SpyEmbedder:
    """Deterministic embedder that records invocations so tests can assert reuse."""

    id = "spy-c5"
    model_version = "1"
    dim = 3

    def __init__(self) -> None:
        self.query_calls: list[str] = []
        self.doc_calls: list[list[str]] = []

    def embed_query(self, text: str) -> list[float]:
        self.query_calls.append(text)
        return [1.0, 0.0, 0.0] if "linear" in text.casefold() else [0.0, 1.0, 0.0]

    def embed_documents(self, texts):
        batch = list(texts)
        self.doc_calls.append(batch)
        return [
            [1.0, 0.0, 0.0] if "linear" in t.casefold() else [0.0, 1.0, 0.0]
            for t in batch
        ]


def _make_gateway(
    chat_handler: Any,
    *,
    complete_handler: Any | None = None,
) -> tuple[Gateway, ScriptedChatProvider]:
    provider = ScriptedChatProvider(
        "deepseek",
        chat=chat_handler,
        complete=complete_handler,
    )
    ref = ModelRef(provider="deepseek", model="deepseek-chat")
    gw = Gateway(
        GatewayConfig(generator=ref, verifier=ref, allow_single_provider=True),
        MemoryCallLog(),
        mode="record",
        clock=lambda: TS,
        providers={"deepseek": provider},
        record_max_attempts=1,
    )
    return gw, provider


def _seed_repo(language: Language = "zh") -> MemoryRepo:
    repo = MemoryRepo(["u1"])
    g = NodeGraph(nodes=(
        NodeRec(id="c1", name="Linear Algebra", definition="Vectors and matrices"),
    ))
    events = [
        WikiEvent(event_id="e1", ts=TS, body=GraphSaved(graph=g, action="goal_nodes")),
        WikiEvent(
            event_id="e2",
            ts=TS,
            body=ConceptName(concept_id="c1", name="Linear Algebra")
            if False
            else LanguageSet(language=language),
        ),
    ]
    repo.commit(repo.load("u1"), Commit(wiki=events))
    return repo


def _new_goal_tool(deps: ActionDeps):
    tools = {t.spec.name: t for t in build_action_tools(deps)}
    return tools["new_goal"]


# ---------------------------------------------------------------------------
# planner respects state.language (zh & en) from production entrypoints
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# shared embedder + web_search_fn wiring & hiding disabled web_search
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# build_planner_prompt fences and defuses user material `notes`
# ---------------------------------------------------------------------------


def test_f12_build_assistant_default_web_search_fn_executes_tavily_provider(
    monkeypatch: pytest.MonkeyPatch,
):
    """When `TAVILY_API_KEY` is configured, `build_assistant`'s wired `web_search_fn`
    delegates to `TavilyProvider` and returns formatted search results."""
    from evowiki.assistant.tools.web_search import SearchHit, TavilyProvider

    fake_pool = SimpleNamespace(connection=lambda: None)
    gw, _ = _make_gateway(lambda _m, _r: ChatTurn(text="ok"))
    shared_emb = _SpyEmbedder()
    ledger = MemoryLedger()
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    monkeypatch.setattr(
        TavilyProvider,
        "search",
        lambda self, query, limit: [
            SearchHit(title="Python 3.13", url="https://docs.python.org/3.13/", snippet="Release highlights")
        ],
    )
    svc = build_assistant(
        fake_pool,  # type: ignore[arg-type]
        gw,
        shared_emb,
        lambda: TS,
        ledger=ledger,
    )
    try:
        assert svc.planner_web_search is not None
        out = svc.planner_web_search("Python 3.13")
        assert "Python 3.13" in out
        assert "https://docs.python.org/3.13/" in out
    finally:
        svc.shutdown(wait=False)
