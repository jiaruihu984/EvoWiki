"""Product LLM purposes, information-flow rules and offline regression cases."""

from typing import NamedTuple


class Entry(NamedTuple):
    site: str
    rules: tuple[str, ...]
    offline: str


def _e(site: str, rules: tuple[str, ...], name: str) -> Entry:
    return Entry(site, rules, f"tests/llm_cases/test_{name}_cases.py")


INVENTORY: dict[str, Entry] = {
    # diagnosis
    "goals.intake": _e("src/evowiki/goals/intake.py", ("CREATE",), "intake"),
    # S2: entering a block splits it and estimates from his own words (one call, enter@v3); the
    # 细分 entrances (看不懂 / 答题有对有错 / asked to split, wikiapp/node_split.py) make the same
    # call: their cases are in test_split_cases.py / live/test_live_split.py
    "goals.enter": _e("src/evowiki/goals/intake.py", ("CREATE", "OWN_WORDS"), "intake"),
    "goals.disambiguate": _e("src/evowiki/goals/disambig.py", (), "disambig"),
    "goals.page_fit": _e("src/evowiki/goals/page_fit.py", (), "page_fit"),
    "goals.page_fit.coarse": _e("src/evowiki/goals/page_fit.py", (), "page_fit"),
    "goals.page_fit.prefetch": _e("src/evowiki/goals/page_fit.py", (), "page_fit"),
    "goals.page_fit.backfill": _e("src/evowiki/goals/page_fit.py", (), "page_fit"),
    "goals.rough_typed": _e("src/evowiki/assistant/tools/rough.py", (), "rough_typed"),
    "goals.check_typed": _e("src/evowiki/assistant/tools/rough.py", (), "rough_typed"),
    "review.card_stale": _e("src/evowiki/bot/card_stale.py", (), "card_stale"),
    "goals.reading.unit": _e("src/evowiki/goals/reading_unit.py", ("CREATE",), "reading_unit"),
    "goals.reading.repair": _e("src/evowiki/goals/blocks.py", (), "intake"),
    # planning and pages
    "goals.path": _e("src/evowiki/goals/path.py", ("PATH",), "path"),
    # the writer outlines the page too (plan_page): its check items follow the
    # organizer's rules (ASK, NO_VERIFIER, ITEM_FLAWS, CHECK_ALIGNED: goals.outline_context)
    # the whole page's text in one call, before the writer works around it
    "deep.compose": _e("src/evowiki/deep/compose.py", ("WRITER",), "deep"),
    "deep.write": _e("src/evowiki/deep/agent.py",
                     ("WRITER", "ASK", "NO_VERIFIER", "ITEM_FLAWS", "CHECK_ALIGNED"), "deep"),
    "wiki.feedback_understand": _e("src/evowiki/wikiapp/understand.py", ("OWN_WORDS",),
                                   "understand"),
    # the visualization step behind draw_visual: the decision per section, the drawing, and its
    # declarative route (block markup)
    "deep.visual": _e("src/evowiki/deep/visual.py", (), "visual"),
    "deep.visual.look": _e("src/evowiki/deep/visual.py", (), "visual"),
    "deep.visual.recheck": _e("src/evowiki/deep/visual.py", (), "visual"),
    "deep.scene": _e("src/evowiki/deep/scene.py", (), "visual"),
    # graph
    # the graph's automatic groups that code cannot name (retire-curate)
    "graph.group_naming": _e("src/evowiki/wikiapp/graph_groups.py", ("GROUPS",), "group_naming"),
    # review
    "review.followup_check": _e("src/evowiki/wikiapp/followup.py",
                                ("ASK", "NO_VERIFIER", "ITEM_FLAWS", "FOLLOWUP_NEW"), "followup"),
    # rule provenance / decision 1: the rule guard's judge (not a harness step)
    "teach.rule_conflict": _e("src/evowiki/teach/rule_judge.py", (), "rule_judge"),
    # assistant
    "assistant.turn": _e("src/evowiki/assistant/loop/runner.py", (), "assistant"),
    "assistant.compact": _e("src/evowiki/assistant/compact.py", (), "assistant"),
    "assistant.vision": _e("src/evowiki/sources/vision_pages.py", (), "vision"),
    # cross-session memory: what a finished conversation leaves, and rules that cannot both hold
    "memory.autodream": _e("src/evowiki/memory/autodream.py", (), "autodream"),
    # 讲课: a whole written page told by a teacher
    "reading.lecture": Entry("src/evowiki/wikiapp/lecture.py", (), "tests/service/test_lecture_api.py"),
    "reading.keys": Entry("src/evowiki/wikiapp/reading_keys.py", (), "tests/service/test_lecture_api.py"),
    "source.vision": Entry("src/evowiki/sources/vision_pages.py", (), "tests/llm_cases/test_sources_cases.py"),
    # harness RSI object-level experience digest
    "rsi.experience.digest": _e("src/evowiki/harness/experience.py", (), "experience_digest"),
    # materials (资料) import: material text is untrusted data, fenced in every prompt
    "sources.toc": _e("src/evowiki/sources/toc.py", (), "sources"),
    "sources.summary": _e("src/evowiki/sources/summary.py", (), "sources"),
    "sources.glossary": _e("src/evowiki/sources/glossary.py", (), "sources"),
    # a supplement material against the user's pages (D)
    "sources.match": _e("src/evowiki/wikiapp/source_match.py", (), "sources"),
    # exam items (真题) extracted from an exam material
    "sources.exam": _e("src/evowiki/sources/exam.py", (), "sources"),
    # exam items attached to goal nodes
    "sources.exam_attach": _e("src/evowiki/sources/exam_attach.py", (), "sources"),
}

# Product code the inventory scan covers (pipeline/, extract/, runtime/ask+bridges, view/naming,
# simulator, experiments are the legacy content-graph reader and research code, not the wiki).
PRODUCT_DIRS = ("src/evowiki/goals", "src/evowiki/wikiapp", "src/evowiki/wiki",
                "src/evowiki/deep", "src/evowiki/assistant", "src/evowiki/teach",
                "src/evowiki/evaluation", "src/evowiki/memory", "src/evowiki/sources",
                "src/evowiki/bot")


def _live(module: str, function: str) -> str:
    return f"tests/llm_cases/live/test_live_{module}.py::{function}"


# Explicit pytest selectors, audited against the function that exercises each purpose.
# Offline filenames are not a naming convention for live coverage. Each visualization
# route has its own case; a decide result may legitimately skip drawing.
LIVE_CASES: dict[str, str] = {
    "goals.intake": _live("intake", "test_blocks_put_each_topic_in_one_block"),
    "goals.enter": _live("intake", "test_entering_leaves_unmentioned_parts_unknown"),
    "goals.disambiguate": _live("disambig", "test_live_disambiguate_rejects_cross_domain_homonym"),
    "goals.page_fit": _live("page_fit", "test_live_page_about_another_animal_is_not_full"),
    "goals.page_fit.coarse": _live("page_fit", "test_live_page_fit_coarse_screens_candidates"),
    "goals.page_fit.prefetch": _live("page_fit", "test_live_page_fit_prefetch_judges_with_prefetch_purpose"),
    "goals.page_fit.backfill": _live("page_fit", "test_live_page_fit_backfill_judges_with_backfill_purpose"),
    "goals.rough_typed": _live("rough_typed", "test_live_typed_marks"),
    "goals.check_typed": _live("rough_typed", "test_live_typed_answer"),
    "review.card_stale": _live("card_stale", "test_live_card_stale"),
    "goals.reading.unit": _live("reading_unit", "test_live_reading_unit_names_teaches_uses_and_focus"),
    "goals.reading.repair": _live("intake", "test_a_reading_repair_fixes_only_what_is_wrong"),
    "goals.path": _live("path", "test_live_path_transformer_is_usable_and_covers_the_goal"),
    "deep.compose": _live("deep", "test_a_new_page_is_written_whole_then_outlined"),
    "deep.write": _live("deep", "test_zscore_page_covers_its_outline"),
    "wiki.feedback_understand": _live("understand", "test_live_understand_restates_the_words_and_uses_the_page"),
    "deep.visual": _live("visual", "test_live_program_route_generates_a_checked_block"),
    "deep.visual.look": _live("visual", "test_live_visual_look_reviews_rendered_diagram"),
    "deep.visual.recheck": _live("visual", "test_live_recheck_accepts_text_that_matches_the_picture"),
    "deep.scene": _live("visual", "test_live_scene_route_generates_a_checked_block"),
    "graph.group_naming": _live("group_naming", "test_live_names_the_demo_groups"),
    "review.followup_check": _live("followup", "test_slip_followup_is_gradable_new_and_on_the_weak_cell"),
    "teach.rule_conflict": _live("rule_judge", "test_strength_difference_is_not_a_pass"),
    "assistant.turn": _live("assistant", "test_turn_answers_a_z_score_question_with_read_tools_only"),
    "assistant.compact": _live("assistant", "test_compact_summary_is_shorter_and_keeps_the_open_question"),
    "assistant.vision": _live("vision", "test_live_assistant_vision_transcribes_chat_image"),
    "memory.autodream": _live("autodream", "test_live_autodream_consolidates_without_touching_user_pinned"),
    "source.vision": _live("claude_pages", "test_live_vision_transcribes_page_image"),
    "rsi.experience.digest": _live("experience_digest", "test_live_experience_digest_compares_two_attempts"),
    "sources.toc": _live("sources", "test_live_sources_toc_no_outline_pdf"),
    "sources.summary": _live("sources", "test_live_sources_summary_one_section"),
    "sources.glossary": _live("sources", "test_live_sources_glossary_keeps_the_notation_verbatim"),
    "sources.match": _live("sources", "test_live_sources_match_same_concept_only"),
    "sources.exam": _live("sources", "test_live_sources_exam_keeps_only_printed_keys"),
    "sources.exam_attach": _live("sources", "test_live_sources_exam_attach_picks_the_tested_node_or_none"),
    "reading.lecture": _live("lecture", "test_live_lecture_tells_the_page"),
    "reading.keys": _live("lecture", "test_live_keys_are_the_text_verbatim"),
}

# The separate verifier call is removed and must stay removed (rule NO_VERIFIER).
# The old per-cell item generator was unreachable from the product and was deleted.
# Track A is fitted statistically (teach.fit): no LLM proposes numbers.
# The page's outline / plan / domain calls are the writer's loop now, and so is
# add_practice (a practice run of the writer). S1 「定目标」: the goal refiner and the split
# levels are gone (one S1 call makes a goal; a block is split one layer when it is entered).
# The graph groups were named by the curator; the curator (wiki_curate) is retired and the naming is its own step graph.group_naming. A K change's outline patch is the page
# writer's (skill design A7 item 5): goals.patch is gone. The question observer
# (goals.ask) is the assistant's own record_evidence tool; the diagnosis item writer
# (goals.probe) is the assistant's ask_check (the KST cases moved to
# tests/goals/test_probe_kst.py). RSI-B and B2 retired (the harness loop is the one
# RSI round): their proposer, patch reviewer, Gate judge and B2 reflection are gone.
REMOVED_PURPOSES = ("goals.diagnostic.verify", "goals.diagnostic.generate", "rsi.propose_a",
                    "goals.organize", "deep.plan", "wiki.teach.domain", "wiki.practice",
                    "goals.intake.refine", "goals.intake.expand", "graph.groups", "goals.patch",
                    "goals.intake.gap", "goals.ask", "goals.probe", "graph.merge",
                    "wiki.teach.import", "graph.split", "wiki_curate", "rsi.b.propose", "rsi.b.review_patch",
                    "rsi.b.gate_judge", "rsi.b2.reflect", "eval.compact.judge", "eval.page.judge")
