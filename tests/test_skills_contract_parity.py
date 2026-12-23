"""The skill texts (src/evowiki/skills) stay true to the code they describe (no LLM, no network):
the tools they name exist, their `tools:` lists do not repeat CORE, every `read_ref` pair the
EvoUI index recommends fits one result, and the official EvoUI templates and the markup example
pass the validator the writer's tools use."""

import re
from pathlib import Path

import pytest

from evowiki.agent.catalog import load_skill_dir
from evowiki.agent.skills import READ_REF_CHARS, ROOT, load_skill
from evowiki.agent.tools import ToolContext
from evowiki.assistant.skills import ASSISTANT_SKILLS, CORE, library, registry
from evowiki.contracts.tool_names import TOOLS
from evowiki.deep import skill as page_skill
from evowiki.deep.evoui import GROUPS, spec_text, templates, validate
from evowiki.deep.evoui.markup import compile_markup
from evowiki.deep.tools import _draws_a_picture

CTX = ToolContext(user_id="u", session_id="s", page_id="p")
DIRS = sorted(p for p in ROOT.iterdir() if p.is_dir())
# the page writer's tools: the registry's deep list lacks plan_page (deep.tools.PlanPageTool)
KNOWN_TOOLS = registry() | frozenset(TOOLS["deep"]) | {"plan_page"}
# a word shaped like a tool call in the text (verb_noun); fields and settings of other shapes are not checked
TOOL_WORD = re.compile(r"\b(?:read|write|set|plan|place|find|add|edit|fix|drop|make|split|merge|move|reorder|resolve|"
                       r"forget|cancel|remember|restyle|illustrate|revise|propose|mark|list|search|fetch|ask|skip|"
                       r"open|pause|postpone|record|draw|render|load|cheat)_[a-z]+(?:_[a-z]+)*\b")
# words of that shape that are fields or enum values, not tools
NOT_TOOLS: frozenset[str] = frozenset()


def skill_files() -> list[Path]:
    return sorted(p for d in DIRS for p in d.rglob("*.md"))


def test_every_skill_directory_loads_with_its_loader():
    for d in DIRS:
        if d.name in ASSISTANT_SKILLS:
            assert load_skill_dir(d, registry()).key == d.name
        else:
            assert load_skill(d.name).name == d.name
    assert {s.key for s in library().skills} == set(ASSISTANT_SKILLS)


def test_declared_tools_are_registered_and_core_tools_are_not_repeated():
    for s in library().skills:
        named = [*s.tools, *(t for r in s.refs.values() for t in r.tools)]
        assert set(named) <= registry(), (s.key, sorted(set(named) - registry()))
        assert not set(named) & set(CORE), (s.key, sorted(set(named) & set(CORE)))


@pytest.mark.parametrize("path", skill_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_tool_names_in_the_text_exist(path):
    text = path.read_text(encoding="utf-8")
    assert not (set(TOOL_WORD.findall(text)) - KNOWN_TOOLS - NOT_TOOLS), path


def test_a_tool_a_skill_text_asks_for_is_offered_with_it():
    """remember skill exposes only the unified `remember` cold tool (`read_memory` is in CORE)
    and never exposes retired legacy memory tools."""
    remember = next(s for s in library().skills if s.key == "remember")
    assert remember.tools == ("remember",)
    assert "read_memory" in CORE
    retired = {"remember_about_me", "remember_preference", "forget_about_me", "read_rules"}
    for s in library().skills:
        assert not (set(s.tools) & retired), (s.key, set(s.tools) & retired)


def test_every_reference_alone_and_the_core_pairs_fit_one_read():
    tool = page_skill.read_ref_tool()
    for name in page_skill.skill().refs:
        assert len(page_skill.ref(name)) < READ_REF_CHARS, name

    def read(*names: str) -> str:
        return tool.run({"names": list(names)}, CTX).content

    assert "太长" not in read("evoui/core")
    for g in GROUPS:
        got = read("evoui/core", f"evoui/{g}")
        assert "太长" not in got and READ_REF_CHARS - len(got) >= 50, (g, len(got))


def test_the_evoui_text_is_one_whole_with_every_group():
    whole = spec_text()
    for g in GROUPS:
        assert page_skill.ref(f"evoui/{g}").splitlines()[0] in whole


@pytest.mark.parametrize("t", templates(), ids=lambda t: t["name"])
def test_official_evoui_templates_pass_the_validator(t):
    assert validate(t["block"]) == []


@pytest.mark.parametrize("t", templates(), ids=lambda t: t["name"])
def test_official_templates_can_be_written_with_write_block_by_default(t):
    """write_block refuses chart / plot while a visualization step exists (visual_first, the default)."""
    assert not _draws_a_picture(t["block"].get("body"))


def test_the_markup_example_compiles_and_validates():
    text = (ROOT / "interact" / "references" / "evoui.md").read_text(encoding="utf-8")
    source = re.search(r"```\n(\{@state.*?)\n```", text, re.DOTALL)
    assert source, "the example block is gone"
    block = compile_markup(source.group(1), title="示例", question="示例问题", fallback="示例文字")
    assert validate(block) == []


def test_the_narrow_width_and_cdns_the_texts_give_are_the_gates():
    from evowiki.deep.evoui.contracts import APP_CDN_ALLOWLIST
    visual = (ROOT / "draw-visual" / "SKILL.md").read_text(encoding="utf-8")
    app = page_skill.ref("evoui/app")
    for cdn in APP_CDN_ALLOWLIST:
        assert cdn.rstrip("/") in visual and cdn.rstrip("/") in app, cdn
    assert "238" in visual and "238" in app


# ---- cross-track handoffs (verified green after Track A T-11 + Track B M-08 merge) ----
