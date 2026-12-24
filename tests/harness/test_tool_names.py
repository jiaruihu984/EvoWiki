"""contracts/tool_names.TOOLS is static (a pack is checked without importing an agent); this keeps it
equal to the tools and arguments the agents really build, with every optional tool present."""

from unittest.mock import MagicMock

from evowiki.assistant.tools import build_tools as assistant_tools
from evowiki.assistant.tools.actions.registry import build_action_tools
from evowiki.assistant.tools.check import AskCheckTool
from evowiki.assistant.tools.evidence import RecordEvidenceTool
from evowiki.assistant.tools.read_more import ReadDeps, build_read_tools
from evowiki.assistant.tools.rough import AskRoughTool, SkipDiagnosisTool
from evowiki.assistant.turn_skills import inert_tools
from evowiki.contracts.tool_names import TOOLS
from evowiki.deep.contracts import RefinePlan
from evowiki.deep.tools import Workspace, build_tools
from evowiki.wikiapp.refine_spec import TeachingSpec
from tests.deep.fakes import PLAN, FakeChecker
from tests.deep.test_series_prompt import _page


def _names(tools):
    return {t.spec.name: tuple(sorted(t.spec.parameters.get("properties") or {}))
            for t in tools}


def _deep():
    ws = Workspace(_page("p1", "学会 z-score", ("zscore",), ("zscore",)),
                   components={"c": MagicMock()},          # with components: place_component too
                   image_search=MagicMock())                # with an image search: find / place_image
    plan = RefinePlan(known="已知", observable=PLAN["observable"],
                      one_at_a_time=tuple(PLAN["one_at_a_time"]), contrast=PLAN["contrast"],
                      spoken_answer=PLAN["spoken_answer"])
    return build_tools(ws, user_id="u1", page_id="p1", title="t", kview=MagicMock(), names={},
                       teaching=TeachingSpec(version=1, items=()), checker=FakeChecker(),
                       known=plan.known, sources=MagicMock())   # with materials: the source tools too


def _assistant(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")
    more = [*build_read_tools(ReadDeps(MagicMock(), MagicMock())),
            *build_action_tools(MagicMock()),
            RecordEvidenceTool(MagicMock(), MagicMock(), MagicMock()),
            AskCheckTool(MagicMock(), MagicMock(), MagicMock(), MagicMock()),
            AskRoughTool(MagicMock(), MagicMock(), MagicMock(), MagicMock()),
            SkipDiagnosisTool(MagicMock(), MagicMock(), MagicMock(), MagicMock())]
    built = assistant_tools(pages=MagicMock(), kview=MagicMock(), more=more,
                            sources=MagicMock(), sandbox=MagicMock(),
                            memory=MagicMock()).values()  # + materials, run_python, memory
    # the Skill / confirmation tools the turn adds (assistant.turn_skills)
    s3 = inert_tools()
    return [*built, *s3]


def test_registry_matches_the_tools_the_agents_build(monkeypatch):
    # TOOLS still lists the Bot's old planner tools ("bot": suggest, no_action): harness/ is a
    # frozen dir and keys.py names them, but the Bot builds no tools any more
    assert {k: dict(v) for k, v in TOOLS.items() if k != "bot"} == {
        # plan_page is not in the frozen registry (harness/ is read-only): an H2 key for
        # it cannot be stored, and it has no H3 toggle (it is never off)
        "deep": {k: v for k, v in _names(_deep()).items() if k != "plan_page"},
        "assistant": _names(_assistant(monkeypatch)),
    }


def test_a_loaded_tool_tells_the_model_all_of_its_arguments(monkeypatch):
    """Loading a Skill on demand saves the tools he does not need, never the ones it loads: each
    comes with its whole description and, for every argument (inside lists too), what it is and the
    values it takes. A shortened line sent half the calls wrong."""
    from evowiki.agent.catalog import format_tool_signature

    def props(schema, defs, seen=()):
        for name, p in (schema.get("properties") or {}).items():
            yield name, p
            for s in (p, p.get("items") or {}, *(p.get("anyOf") or ())):
                for t in (s, s.get("items") or {}):
                    ref = str(t.get("$ref") or "").rsplit("/", 1)[-1]
                    if ref and ref not in seen:
                        yield from props(defs[ref], defs, (*seen, ref))
    for tool in _assistant(monkeypatch):
        text, params = format_tool_signature(tool), tool.spec.parameters
        assert " ".join(tool.spec.description.split()) in text, tool.spec.name
        for name, p in props(params, params.get("$defs") or {}):
            about = " ".join(str(p.get("description") or "").split())
            assert about, f"{tool.spec.name}.{name} has no description"
            assert f"- {name}（" in text and about in text, f"{tool.spec.name}.{name}"
            for value in p.get("enum") or ():
                assert str(value) in text, f"{tool.spec.name}.{name}: {value}"
