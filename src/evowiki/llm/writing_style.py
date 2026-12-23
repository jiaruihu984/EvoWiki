"""Global prose guidance; output and tool contracts always retain priority."""

DEFAULT_LANGUAGE_STYLE = """直接切入正题，保留必要的推导、例子和步骤，术语按读者基础解释。表达具体明确、自然连贯，既不生硬也不刻意口语化；不写空洞的开场、夸赞、预告、套话式收尾和客服腔。自然分段，确实适合列举或分步时再用列表，不硬凑条数，不强加总结。准确保留事实、限定条件、不确定性和出处，不编造信息。"""

STYLE_HEADER = "[EvoWiki language style]"
STYLE_END = "[/EvoWiki language style]"

STYLE_BOUNDARY = (
    "Language style applies only to newly written prose, including such fields in structured "
    "outputs; never to verbatim extractions, transcriptions or source quotes. Follow the task's "
    "required output language. Task instructions, safety rules, facts, identifiers, schemas and "
    "tool contracts always take priority over any style below."
)


def prepend_style(system: str, text: str) -> str:
    if not text or not text.strip():
        return system
    if system.startswith(f"{STYLE_HEADER}\n") and f"\n{STYLE_END}" in system:
        return system
    block = f"{STYLE_HEADER}\n{STYLE_BOUNDARY}\n{text}\n{STYLE_END}"
    return f"{block}\n\n{system}" if system else block


# Harness calls use rsi.h.* (improver/triage/judge) and rsi.experience.digest;
# forge.* builds/tests tools and patches; eval.* judges outputs. These internal
# outputs are not learner-facing prose. Product purposes keep style during replay.
_INTERNAL_PURPOSE_PREFIXES = ("rsi.", "forge.", "eval.")
# Product calls that write no new prose for the learner: verbatim transcription and extraction,
# judges, and records the next model call reads (a user's style such as
# 「简短幽默」 must not change a transcription, an extracted quote or a verdict).
_NO_PROSE_PURPOSES = frozenset({
    "source.vision", "sources.toc", "sources.glossary", "sources.exam", "sources.exam_attach",
    "sources.match", "reading.keys", "goals.page_fit", "goals.page_fit.prefetch",
    "goals.page_fit.coarse", "goals.page_fit.backfill", "goals.disambiguate", "goals.rough_typed", "goals.check_typed",
    "review.card_stale", "teach.rule_conflict", "assistant.compact", "assistant.vision"})


# These say themselves how to write (the page from the learner's sample page, a question from the item
# rules every question call shares); only a style he set himself is put on top.
_OWN_STYLE_PURPOSES = frozenset({"deep.compose", "deep.write", "review.followup_check"})


def default_style(purpose: str) -> str:
    return "" if purpose in _OWN_STYLE_PURPOSES else DEFAULT_LANGUAGE_STYLE


def uses_language_style(purpose: str) -> bool:
    """Choose by the call's purpose, never its account, run, or replay context."""
    return not purpose.startswith(_INTERNAL_PURPOSE_PREFIXES) and purpose not in _NO_PROSE_PURPOSES
