"""The reading assistant's Skills: the core tool list, the library under
`src/evowiki/skills/`, the code signals that preload a Skill, and what stays active across turns.

Which Skills a request carries is a function of the session log and this turn's recorded tool
results: `carried` (from the last answer's `skills` entry), `preload(...)` (structured signals only:
the learn_goal intent, attachments, a quoted wrong answer, an open blocks draft, a diagnosis started
or waiting; never keywords),
and this turn's load_skill / read_ref results (`agent.catalog.Activation`). A Skill leaves when its
task ends, as code decides it (`carry`): a turn that neither loaded it nor used one of its tools
drops it, and so does a compaction (`session.fold`)."""

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from evowiki.agent.catalog import (
    CALL_TOOL,
    LOAD_SKILL,
    READ_REF,
    Activation,
    SkillLibrary,
    _signatures_block,
    library_version,
    load_library,
)

# always offered (when the turn built them): hot built-ins + 3 meta tools (`load_skill`, `read_ref`,
# `call_tool`). Low-frequency tools live in loadable Skills and are invoked through `call_tool`.
CORE: tuple[str, ...] = (
    "search_wiki", "read_page", "read_k", "web_search", "fetch_url", "run_python", "ask_user",
    LOAD_SKILL, READ_REF, CALL_TOOL, "read_goals", "today_plan", "open_review", "read_review_digest",
    "offer", "confirm", "record_evidence", "make_cards", "search_memory", "read_past_turn",
    "read_memory")
# pending: tools reserved for future phases before their concrete implementations land (`read_memory`
# is intentionally NOT claimed in CORE until G5 wires it).
PENDING_TOOLS: frozenset[str] = frozenset()
S3_TOOLS = (LOAD_SKILL, READ_REF, CALL_TOOL, "offer", "confirm")
# the assistant's Skills (src/evowiki/skills/<key>); write-page is the page writer's, read by
# `agent.skills` (deep.skill), never loaded by the assistant
ASSISTANT_SKILLS = ("remember", "plan-goal", "assess", "edit-wiki", "interact", "sources",
                    "settings")
UNDO = "undo"


def registry() -> frozenset[str]:
    """Every tool name a Skill may name: the built-in assistant tools (contracts/tool_names, kept
    equal to what the agents build by its test), ask_user, the S3 tools, the pending ones."""
    from evowiki.contracts.tool_names import TOOLS
    return frozenset({*TOOLS["assistant"], "ask_user", *S3_TOOLS, *PENDING_TOOLS})


@lru_cache(maxsize=1)
def library() -> SkillLibrary:
    """The assistant's Skills, checked against the registry (a broken Skill file fails the
    turn: fail closed, never a silent partial catalog)."""
    return load_library(registry=registry(), keys=ASSISTANT_SKILLS)


@dataclass(frozen=True)
class Preload:
    """What code loads before the first model call: Skills (rules in the system prompt) and
    references (bodies in the system prompt, tools registered)."""
    skills: tuple[str, ...] = ()
    refs: tuple[str, ...] = ()


def preload(*, learn_goal: bool, session_attachments: bool, message_attachments: bool,
            wrong_answer: bool, open_blocks: bool, diagnose: bool = False,
            reteach: bool = False) -> Preload:
    """The Skills code loads before the first model call (B2.3 (a)): structured signals only. A
    session with attachments gets plan-goal too (a goal from the file is the common next step)."""
    keys: list[str] = []
    if learn_goal or session_attachments or message_attachments or open_blocks:
        keys.append("plan-goal")
    if session_attachments or message_attachments:
        keys.append("sources")
    if wrong_answer or diagnose:              # a diagnosis in the chat: plan-goal's and assess's
        keys.append("assess")
    if diagnose and "plan-goal" not in keys:
        keys.insert(0, "plan-goal")
    if reteach:                               # 「重讲这一节」 after 标记为不会
        keys.append("edit-wiki")
    return Preload(skills=tuple(keys))


def turn_rules(lib: SkillLibrary, skills: Collection[str], bodies: Collection[str] = (),
               names: Collection[str] = (),
               *, tool_lookup: Callable[[str], Any] | None = None) -> str:
    """The rules of `skills` for the turn's dynamic tail notes, in catalog order, with compact
    cold-tool parameter signatures (`_signatures_block`) attached for every preloaded/carried
    Skill and reference, the bodies of the references in `bodies`, and the names of those in
    `names` (read in an earlier turn: a `read_ref` gives the body again). A Skill's `turn_rule`
    reference is never here (it goes in the user message of its turn)."""
    out: list[str] = []
    for s in lib.skills:
        refs = [r for r in s.refs.values() if r.name != s.turn_rule]
        shown = [r for r in refs if r.path in bodies]
        named = [r for r in refs if r.path in names and r.path not in bodies]
        if s.key not in skills and not shown and not named:
            continue
        body: list[str] = []
        if s.key in skills:
            if s.rules:
                body.append(s.rules)
            sigs = _signatures_block(s.tools, tool_lookup).lstrip("\n")
            if sigs:
                body.append(sigs)
        for r in shown:
            r_sigs = _signatures_block(r.tools, tool_lookup)
            body.append(f"{r.body}{r_sigs}" if r_sigs else r.body)
        if named:
            named_paths = "、".join(r.path for r in named)
            named_tools = tuple(dict.fromkeys(t for r in named for t in r.tools))
            n_sigs = _signatures_block(named_tools, tool_lookup)
            body.append(f"（读过的参考：{named_paths}；要照着做时用 read_ref 再读一次）{n_sigs}")
        out.append(f"【技能·{s.name}】\n" + "\n".join(body))
    return "\n\n".join(out)


def skill_of_tools(lib: SkillLibrary) -> dict[str, tuple[str, ...]]:
    """tool name -> the Skills it comes with."""
    out: dict[str, list[str]] = {}
    for s in lib.skills:
        for t in (*s.tools, *(x for r in s.refs.values() for x in r.tools)):
            out.setdefault(t, []).append(s.key)
    return {k: tuple(v) for k, v in out.items()}


def carry(act: Activation, used: Sequence[str]) -> dict[str, Any]:
    """What the next turn keeps (the `skills` entry of this turn's answer): every active Skill
    this turn loaded, or whose tools it used; the references read of those Skills."""
    owners = skill_of_tools(act.library)
    keep = {k for t in used for k in owners.get(t, ())}
    keep |= set(act.loaded) | {p.partition("/")[0] for p in act.read}
    keys = [k for k in act.skills() if k in keep]
    refs = [p for p in act.refs() if p.partition("/")[0] in keys]
    return {"carry": keys, "refs": refs, "versions": act.library.versions(keys, refs),
            "library": library_version(act.library)}
