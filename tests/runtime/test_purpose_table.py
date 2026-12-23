"""G2.1 purpose classification audit: every production LLM purpose must be explicitly classified
and exact matches must take precedence over prefix matches."""

from evowiki.assistant.compact import COMPACT_PURPOSE
from evowiki.assistant.loop.prompts import PURPOSE as ASSISTANT_TURN_PURPOSE
from evowiki.assistant.tools.rough import TYPED_PURPOSE
from evowiki.bot.card_stale import PURPOSE as CARD_STALE_PURPOSE
from evowiki.deep.scene import PURPOSE as DEEP_SCENE_PURPOSE
from evowiki.deep.visual import PURPOSE as DEEP_VISUAL_PURPOSE
from evowiki.deep.visual import RECHECK_PURPOSE
from evowiki.forge.coder import PURPOSE as FORGE_TOOL_PURPOSE
from evowiki.forge.patch.coder import PURPOSE as FORGE_PATCH_PURPOSE
from evowiki.forge.patch.replay import REPLAY_PURPOSE as FORGE_REPLAY_PURPOSE
from evowiki.forge.replay_entries import PROBE_PURPOSE as FORGE_PROBE_PURPOSE
from evowiki.goals.blocks import REPAIR_PURPOSE
from evowiki.goals.disambig import DISAMBIG_PURPOSE
from evowiki.goals.intake import ENTER_PURPOSE, OUTLINE_PURPOSE
from evowiki.goals.page_fit import (
    BACKFILL_PURPOSE as PAGE_FIT_BACKFILL_PURPOSE,
)
from evowiki.goals.page_fit import (
    COARSE_PURPOSE as PAGE_FIT_COARSE_PURPOSE,
)
from evowiki.goals.page_fit import (
    PREFETCH_PURPOSE as PAGE_FIT_PREFETCH_PURPOSE,
)
from evowiki.goals.page_fit import (
    PURPOSE as PAGE_FIT_PURPOSE,
)
from evowiki.goals.path import PURPOSE as PATH_PURPOSE
from evowiki.goals.reading_unit import PURPOSE as READING_UNIT_PURPOSE
from evowiki.harness.improver_prompt import PURPOSE as IMPROVER_PURPOSE
from evowiki.harness.judge_prompt import JUDGE_PURPOSE
from evowiki.harness.triage import PURPOSE as TRIAGE_PURPOSE
from evowiki.runtime import llm_calls
from evowiki.runtime.llm_calls import purpose_area, purpose_group
from evowiki.sources.vision_pages import PURPOSE as SOURCE_VISION_PURPOSE
from evowiki.teach.rule_judge import PURPOSE as RULE_JUDGE_PURPOSE
from evowiki.wikiapp.followup import PURPOSE as FOLLOWUP_PURPOSE
from evowiki.wikiapp.graph_groups import PURPOSE as GRAPH_GROUPS_PURPOSE
from evowiki.wikiapp.lecture import LECTURE_PURPOSE
from evowiki.wikiapp.llm import JSON_PROMPT_VERSION
from evowiki.wikiapp.understand import PURPOSE as FEEDBACK_PURPOSE

PRODUCTION_PURPOSES: tuple[str, ...] = (
    *JSON_PROMPT_VERSION.keys(),
    COMPACT_PURPOSE,
    ASSISTANT_TURN_PURPOSE,
    TYPED_PURPOSE,
    CARD_STALE_PURPOSE,
    "deep.write",
    DEEP_SCENE_PURPOSE,
    DEEP_VISUAL_PURPOSE,
    RECHECK_PURPOSE,
    "deep.visual.look",
    "assistant.vision",
    FORGE_TOOL_PURPOSE,
    FORGE_PATCH_PURPOSE,
    FORGE_REPLAY_PURPOSE,
    FORGE_PROBE_PURPOSE,
    REPAIR_PURPOSE,
    OUTLINE_PURPOSE,
    ENTER_PURPOSE,
    DISAMBIG_PURPOSE,
    PAGE_FIT_PURPOSE,
    PAGE_FIT_COARSE_PURPOSE,
    PAGE_FIT_PREFETCH_PURPOSE,
    PAGE_FIT_BACKFILL_PURPOSE,
    PATH_PURPOSE,
    READING_UNIT_PURPOSE,
    IMPROVER_PURPOSE,
    JUDGE_PURPOSE,
    TRIAGE_PURPOSE,
    "rsi.experience.digest",
    "memory.autodream",
    SOURCE_VISION_PURPOSE,
    RULE_JUDGE_PURPOSE,
    FOLLOWUP_PURPOSE,
    GRAPH_GROUPS_PURPOSE,
    LECTURE_PURPOSE,
    "reading.keys",
    FEEDBACK_PURPOSE,
    "hook.deep.before_write",
    "hook.deep.after_write",
    "hook.assistant.before_answer",
)


def test_every_production_purpose_is_explicitly_classified():
    prefixes = tuple(prefix for prefix, _ in llm_calls.PURPOSE_PREFIX_GROUPS)
    listed = {**llm_calls._SYSTEM_PURPOSE_GROUPS, **llm_calls.PURPOSE_GROUPS}
    unclassified = sorted({p for p in PRODUCTION_PURPOSES if p not in listed and not p.startswith(prefixes)})
    assert unclassified == []


def test_exact_before_prefix_and_six_role_area_mapping():
    # Planner (exact purposes)
    for p in ("goals.intake", "goals.enter", "goals.path",
              "goals.disambiguate", "goals.reading.unit", "goals.page_fit",
              "goals.page_fit.coarse", "goals.page_fit.prefetch",
              "graph.group_naming"):
        assert purpose_group(p) == "planner", p
        assert purpose_area(p) == "planner", p

    # Vision (exact match beats deep.* prefix!)
    for p in ("deep.visual.look", "source.vision", "assistant.vision"):
        assert purpose_group(p) == "vision", p
        assert purpose_area(p) == "vision", p

    # Page
    for p in ("deep.write", "deep.scene", "deep.visual",
              "deep.visual.recheck", "wiki.feedback_understand"):
        assert purpose_group(p) == "page", p
        assert purpose_area(p) == "page", p

    # Assistant
    assert purpose_group("assistant.turn") == "assistant"
    assert purpose_area("assistant.turn") == "assistant"

    # Background (via curator / diagnostic / review / other)
    for p in ("assistant.compact", "assistant.consolidate",
              "memory.conflicts", "memory.autodream", "memory_anchor",
              "goals.page_fit.backfill",
              "goals.reading.repair", "goals.rough_typed", "goals.check_typed",
              "review.card_stale", "review.followup_check",
              "sources.toc", "sources.summary", "sources.match", "sources.glossary",
              "sources.exam", "sources.exam_attach",
              "profile.fact_judge", "teach.rule_conflict"):
        assert purpose_area(p) == "background", p

    # RSI
    for p in ("rsi.h.improve", "rsi.h.judge", "rsi.h.triage", "rsi.experience.digest",
              "forge.tool", "forge.patch", "forge.replay", "forge.replay.probe"):
        assert purpose_group(p) == "rsi", p
        assert purpose_area(p) == "rsi", p
