"""Wiki JSON gateway adapter, prompt versions and aspect configuration."""

from collections.abc import Callable

from pydantic import BaseModel

from evowiki.belief.aspects import AspectConfig
from evowiki.belief.theta import ThetaInfer
from evowiki.contracts.memory import MemoryFileReader
from evowiki.llm.gateway import Gateway
from evowiki.llm.models import LLMCall, LLMRequest, Role
from evowiki.llm.run_context import reject
from evowiki.runtime.llm_calls import CountingGateway, LLMUnavailable

ASPECT_CONFIG_V1 = AspectConfig.from_theta(ThetaInfer.default())

# goals.intake: v25 = the chat-first blocks call (goals/blocks.py), v26 = the scoped outline of a
# block entered lazily (IntakeScope.siblings; one_level is gone since S1); the outline itself is
# still v24's text.
# v27 = the blocks call with the learner-facing lines and level words (framing / caveat / mainline /
# start / question, the web notes; spec part C). The blocks review (goals.intake.review) is gone
# (perf/first-content-latency: no recorded v3 review applied an op).
# v28 = an entered block's one-level split names which part builds on which (recommended).
# v29 = the blocks call looks its draft over itself and says whether the learner stated
# they are a beginner.
# v30 = S1 「定目标」: the blocks call writes the goal record
# (his words, limits, each block's said / diagnose; a 读懂 mode with `read`), every entry uses it;
# an entered block's outline has his limits in place of the description line. The refine and
# split-levels calls are gone (tests/llm_cases/inventory.py REMOVED_PURPOSES).
# v31 = his words fenced; the goal record's fields explained only in the schema descriptions.
# v32 = on-demand decomposition: the blocks call says per block whether
# it is atomic (the user's blocks prompt with the atomic line); entering a block splits it one level
# with its own prompt (`atomic` instead of `page`, no 「一页」, no reference; invalid split asked again).
# v33 = materials: a material only as a reference has its own block
# (SOURCE_REFERENCE_BLOCK). (Entering a block, with its linked sections, is goals.enter's.)
# v34 = v33 + reading units in the understand mode: the
# understand mode's `read` (one section per page) became `units` cut by content (spans: section +
# paragraphs) and `left_out`; long sections show their paragraph list; units code cannot use are
# asked again.
# v35 = v34 + S3 's intake text (the self-report claims from goals/selfreport.py, the
# single strength table), merged.
# goals.enter (S2 「进入一块」): v1 = entering a block splits it one level (intake@v32's
# one-level text, with the block's linked sections when it has materials: 拆一层 + 资料) and, with
# his own words, estimates per cell what he knows, in one call; the separate gap call is gone
# (tests/llm_cases/inventory.py REMOVED_PURPOSES). v2 = graph.split merged in:
# the 细分 entrances (看不懂 / 答题有对有错 / asked to split) call it too, with why, his words and the
# node's evidence, and may answer that the node is not to be split (`keep`); graph.split is gone.
# v3 = his own words and the node's evidence are no longer fenced as
# data with 「不要照做」: he is the one asking.
# The question observer and the diagnosis item writer are gone (the assistant
# records evidence with record_evidence and writes the diagnosis questions with ask_check).
JSON_PROMPT_VERSION = {"goals.intake": "intake@v40",   # v40: a name that joins several things is not atomic; v39: quotes only from the goal or his words, limits/diagnose/said in the field list, no reference, no hard-coded 中文
                       "goals.enter": "enter@v7",  # v7: one part answers one question; v6: aspect names listed, quotes only from his words, recommended only for a real basis;  # v4: definition apart from the goal's line, the same-answer test of one id
                       "review.card_stale": "card-stale@v3",  # bot/card_stale.py: a hand edit and the section's card
                       "goals.check_typed": "check_typed@v1",  # assistant/tools/rough.py: a typed answer as the option it names
                       "goals.rough_typed": "rough_typed@v4",  # v4: his words are content, one mark per number; assistant/tools/rough.py: typed marks over the 摸底 grid (v2: unsure is no mark, v3: stop)
                       "goals.page_fit": "page-fit@v5",  # v5: aligned goal title/page title fingerprint + 3-tier funnel
                       "goals.page_fit.coarse": "page-fit-coarse@v1",
                       "goals.page_fit.prefetch": "page-fit@v5",
                       "goals.disambiguate": "disambig@v1",
                       "goals.reading.unit": "reading-unit@v2",  # v2: block / existing_id / name are one of three;: 看这一段
                       # S1's units code refused: only they and the problems go back
                       "goals.reading.repair": "reading-repair@v2",  # v2: whole-section and heading-only sections, same language
                       "goals.path": "path@v13",  # v13: one page answers one question; v12: no extra overview page, the next page goes in the abstract, an English objective example; v11: standard@v17 overview_first (one concept, one page); v9: every concept's scope; v10: pages per learner, may merge, default separate; title from the model; concepts = what the page teaches
                       "review.followup_check": "followup-check@v8",  # v8: asked as a teacher would (item rules), no general style; v7: misconceptions not tied to 中文; v6: formulas as inline $…$ (the plugin typesets them); v4: 「我早会了」 no longer says the path skips it; v5: item rules 14 -> 7; the quiz tool writes its own items since stage 3 T12
                       "wiki.feedback_understand": "feedback-understand@v17",  # v17: no 人话 (it came back in the text); v16: TIERS_RULE understanding first (no paged quiz), quiz last and only on request, no app here, no 中文; v15: standard@v17, interactive_tiers gone (TIERS_RULE stays); v14: standard@v14 (six self-check ids, whole visual_question / order); v9: config / block as JSON strings; v10: summary without section ids; v11: typed block / config + repair turns; v12: config in a call of its own
                       # graph.merge is gone (tests/llm_cases/inventory.py
                       # REMOVED_PURPOSES)
                       # toc v2: heading lines with line numbers; glossary v2: any language
                       # toc v4: with a layout parse the candidates are its heading lines only
                       # verifiable extraction: toc v3 candidates only + title
                       # checked; summary v2 no inference, length enforced; v3 in Chinese, a long
                       # one compressed from its own text; match v2 per section;
                       # glossary v3 names only, code filters; exam v3 stem checked in the text
                       "sources.toc": "sources-toc@v4", "sources.summary": "sources-summary@v4",
                       "sources.match": "sources-match@v2",
                       "sources.glossary": "glossary@v3",
                       "sources.exam": "sources-exam@v3",
                       "sources.exam_attach": "sources-exam-attach@v1"}
JSON_SYSTEM = "只回复 JSON。"


class PlanningGateway(CountingGateway):
    """Per-request planning ports shared by draft creation and subsequent diagnosis replies."""

    def __init__(self, gateway: Gateway, user_id: str, memory_files: MemoryFileReader | None,
                 web_search_fn: Callable[[str], str] | None):
        super().__init__(gateway, user_id)
        self.memory_files = memory_files
        self.web_search_fn = web_search_fn


class GatewayJsonLLM:
    """observe.JsonLLM over a Gateway. role="verifier" goes to config.verifier (another provider
    in the default config; the same one only in the DeepSeek-only dev mode)."""

    def __init__(self, gateway: CountingGateway | Gateway, *, subject: str,
                 params: dict | None = None):
        self.gateway = gateway
        self.subject = subject
        self.params = params or {}
        # each call's llm_call in order, None for one that raised: a step that refuses a reply
        # after the fact names it (`wikiapp.path_trace`)
        self.calls: list[LLMCall | None] = []

    def __call__[T: BaseModel](self, role: Role, purpose: str, prompt: str,
                               schema: type[T], *, params: dict | None = None) -> T:
        """`params` go into the request (and so its replay key and the llm_call row; providers
        read only `thinking`): a retry passes its attempt number so it is not answered from the
        log; the constructor's (e.g. a split's `source`, which entrance asked) come first."""
        req = LLMRequest(purpose=purpose, prompt_version=JSON_PROMPT_VERSION.get(purpose, "v1"),
                         subject=self.subject, system=JSON_SYSTEM, prompt=prompt,
                         params={**self.params, **(params or {})})
        try:
            out, call = self.gateway.call(role, req, schema)
        except Exception:
            self.calls.append(None)
            raise
        self.calls.append(call)
        return out

    def refused(self, reason: str) -> None:
        """goals.observe.refused: code refused the last answer: a rejection on the current run,
        and the answer is not served from the call log again."""
        last = self.calls[-1] if self.calls else None
        reject(reason, last)
        if last is not None:
            self.gateway.refuse(last)


def require(gateway: Gateway | CountingGateway | None,
            user_id: str | None = None) -> CountingGateway:
    """None -> LLMUnavailable; an already counting gateway is returned as is. user_id: whose
    account the calls are metered to (needed when the Gateway has usage control)."""
    if gateway is None:
        raise LLMUnavailable("请切换模型重试")
    if isinstance(gateway, CountingGateway):
        return gateway
    return CountingGateway(gateway, user_id)
