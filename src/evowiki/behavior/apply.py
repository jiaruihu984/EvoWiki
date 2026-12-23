"""Apply a pack to an agent's settings. Pure: each
function takes the agent's own default object and returns it unchanged — the same object — when
the pack sets nothing for it, so an empty pack cannot change a request or a limit."""

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from evowiki.agent import durable
from evowiki.agent.compact import CompactPolicy
from evowiki.agent.spec import LoopLimits
from evowiki.agent.tools import Tool, ToolContext, ToolResult, ToolSpec
from evowiki.behavior.hooks import HookOutput, check_tools, run_hook  # noqa: F401 - apply.run_hook
from evowiki.contracts.harness_keys import HOOKS, TOGGLE_TOOLS
from evowiki.contracts.harness_pack import HarnessInvalid, HarnessPack
from evowiki.contracts.harness_steps import HookStep, parse_steps
from evowiki.llm.usage import Account, PurposeGroup

Agent = Literal["deep", "assistant"]

_LIMITS: dict[str, dict[str, str]] = {
    "deep": {"max_tool_calls": "H4.deep.max_tool_calls", "max_nudges": "H4.deep.max_nudges",
             "max_truncated": "H4.deep.max_truncated"},
    "assistant": {"max_tool_calls": "H4.assistant.max_tool_calls"},
}
_H6 = ("history_budget", "keep_turns", "keep_budget", "hard_cap", "summary_max_tokens")
_CONTEXT = ("context_budget", "selection_max", "paragraph_max", "top_k_pages")


def _set(pack: HarnessPack, names: Mapping[str, str]) -> dict[str, Any]:
    return {f: v for f, n in names.items() if (v := pack.get(n)) is not None}


def limits(pack: HarnessPack, agent: Agent, base: LoopLimits) -> LoopLimits:
    changes = _set(pack, _LIMITS[agent])
    return replace(base, **changes) if changes else base


def check_compact(values: Mapping[str, int], base: CompactPolicy) -> CompactPolicy:
    try:
        return replace(base, **values)
    except ValueError as exc:
        raise HarnessInvalid(f"压缩设置互相矛盾：{exc}") from exc


def compact_policy(pack: HarnessPack, base: CompactPolicy) -> CompactPolicy:
    changes = _set(pack, {f: f"H6.{f}" for f in _H6})
    return check_compact(changes, base) if changes else base


@dataclass(frozen=True)
class AssistantContext:
    context_budget: int
    selection_max: int
    paragraph_max: int
    top_k_pages: int


def assistant_context(pack: HarnessPack, base: AssistantContext) -> AssistantContext:
    changes = _set(pack, {f: f"H5.assistant.{f}" for f in _CONTEXT})
    return replace(base, **changes) if changes else base


def max_rewrites(pack: HarnessPack, default: int) -> int:
    return pack.int("H4.deep.max_rewrites", default)


class _Described:
    """A tool with other description text; runs the original. Everything else is the original's
    (`resume` of a pausing tool included: a reworded ask_user is still resumed by the reply), so an H2
    text never changes what a tool does (constraint 5)."""

    def __init__(self, inner: Tool, spec: ToolSpec):
        self._inner = inner
        self.spec = spec

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return self._inner.run(args, ctx)

    def __getattr__(self, name: str) -> Any:
        if name == "_inner":            # not set yet (copy / unpickle): no recursion
            raise AttributeError(name)
        return getattr(self._inner, name)


def describe(pack: HarnessPack, agent: Agent, tools: Sequence[Tool]) -> Sequence[Tool]:
    prefix = f"H2.{agent}."
    texts = pack.with_prefix(prefix)
    if not texts:
        return tools
    by_name = {t.spec.name: t for t in tools}
    per_tool: dict[str, dict[str | None, str]] = {}
    for name, text in texts.items():
        tool, _, arg = name[len(prefix):].partition(".")
        t = by_name.get(tool)
        if t is None:
            continue            # a tool this run does not offer (the name was checked when stored)
        if arg and arg not in (t.spec.parameters.get("properties") or {}):
            raise HarnessInvalid(f"{name}：这个工具没有这个参数")
        per_tool.setdefault(tool, {})[arg or None] = str(text)
    out = []
    for t in tools:
        texts_t = per_tool.get(t.spec.name)
        if not texts_t:
            out.append(t)
            continue
        params = copy.deepcopy(t.spec.parameters)
        for arg, text in texts_t.items():
            if arg is not None:
                params["properties"][arg]["description"] = text
        spec = t.spec.model_copy(update={"description": texts_t.get(None, t.spec.description),
                                         "parameters": params})
        out.append(_Described(t, spec))
    return tuple(out)


def pack_for_run(gw, user_id: str) -> HarnessPack:
    """The pack for one agent run. Inside a durable workflow the read is a recorded step, so a
    recovered run uses the pack it started with."""
    if not durable.in_workflow():
        return gw.harness_for(user_id)
    out = durable.step("harness.pack", lambda: _dump(gw.harness_for(user_id)))
    return HarnessPack(out["version"], out["values"])


def _dump(p: HarnessPack) -> dict:
    return {"version": p.version, "values": dict(p.values)}


# --- Structural keys: H3 tool toggles, H9 / H11 hook steps, H8 skills.
# --- Each function returns its input object unchanged when the pack sets nothing for it.

_AREA_GROUP: dict[str, PurposeGroup] = {
    "assistant": "assistant",
    "planner": "planner",
    "page": "page",
    "vision": "vision",
    "background": "curator",
    "rsi": "rsi",
}


def toolset(pack: HarnessPack, agent: Agent, tools: Sequence[Tool]) -> Sequence[Tool]:
    """The tools minus those the pack turns off. Returns `tools` itself when the pack turns
    nothing off among them. Locked tools have no key, so they can never be off."""
    toggle = TOGGLE_TOOLS.get(agent, ())
    off = {t.spec.name for t in tools
           if t.spec.name in toggle and not pack.flag(f"H3.{agent}.{t.spec.name}", True)}
    return tools if not off else tuple(t for t in tools if t.spec.name not in off)


def forge_limits(pack: HarnessPack, level: Literal["tool", "patch"], cap: int) -> int:
    """The forge coder's tool-call cap: the pack's H4.forge.* may only lower `cap` (the forge's
    anchor, contracts/harness_keys.py)."""
    name = "H4.forge.max_tool_calls" if level == "tool" else "H4.forge.patch.max_tool_calls"
    return min(cap, pack.int(name, cap))


def hook_steps(pack: HarnessPack, at: str) -> tuple[HookStep, ...]:
    """The H9 / H11 steps at a hook point; () when unset."""
    hook = HOOKS.get(at)
    if hook is None:
        raise KeyError(at)
    key = f"{'H9' if 'delegate' in hook.kinds else 'H11'}.{at}"
    raw = pack.values.get(key)
    if raw is None:
        return ()
    if isinstance(raw, list):
        normalized = []
        for item in raw:
            if isinstance(item, dict) and "area" not in item and "tier" in item:
                cleaned = {k: v for k, v in item.items() if k != "tier"}
                cleaned["area"] = hook.areas[0]
                normalized.append(cleaned)
            else:
                normalized.append(item)
        return parse_steps(key, normalized)
    return parse_steps(key, raw)


def check_hook_tools(pack: HarnessPack, agent: Agent, steps: Sequence[HookStep]) -> None:
    """Fail closed before any model call: a hook step that names a tool the pack switches off
    is the HarnessInvalid run_hook would raise later, after the plan call or the turn setup."""
    off = {n for n in TOGGLE_TOOLS.get(agent, ()) if not pack.flag(f"H3.{agent}.{n}", True)}
    if not off:
        return
    for s in steps:
        check_tools(s, set(s.tools) - off)


def spec_parts(pack: HarnessPack, default: tuple[str, ...]) -> tuple[str, ...]:
    """The teaching-standard parts the writer reads up front."""
    got = pack.get("H8.deep.spec.write")
    return default if got is None else tuple(got)


def account_for_area(base: Account | None, area: str) -> Account | None:
    """The account a hook step's model call is metered and routed on via the unified 6-role
    area."""
    if base is None:
        return None
    group = _AREA_GROUP.get(area, base.group)
    return base if group == base.group else base.model_copy(update={"group": group})
