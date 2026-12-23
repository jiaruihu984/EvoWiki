"""What each harness key is when the pack sets nothing, for display next
to the user's value. Every default is read from the constant of the module that uses it — never
copied — so a changed constant shows up here; contracts/harness_keys.py holds the bounds, and a test checks
that no bound sits below today's default."""

from evowiki.agent.compact import CompactPolicy
from evowiki.assistant.loop import prompts as assistant_loop
from evowiki.contracts import harness_keys as hk
from evowiki.contracts.harness_keys import KEYS
from evowiki.contracts.harness_pack import Value
from evowiki.deep import agent as deep_agent
from evowiki.service.prompt_defaults import default_texts


def defaults() -> dict[str, Value]:
    """Key name → default, for every key in KEYS except H2 (tool descriptions are not listed) and the H8 component note / preset keys (their names depend on the library).
    Raises KeyError when a key has no default: a new key must be listed here.

    Structural keys: H3 tools are on (True); H9 / H11 steps, H8 EvoUI examples are empty; H8 spec
    parts are what the writer reads today."""
    compact = CompactPolicy()
    ctx = assistant_loop.CONTEXT_DEFAULTS
    texts = default_texts()
    known: dict[str, Value] = {
        "H4.deep.max_tool_calls": deep_agent.MAX_TOOL_CALLS,
        "H4.deep.max_rewrites": deep_agent.MAX_REWRITES,
        "H4.deep.max_nudges": deep_agent.MAX_NUDGES,
        "H4.deep.max_truncated": deep_agent.MAX_TRUNCATED,
        "H4.assistant.max_tool_calls": assistant_loop.MAX_TOOL_CALLS,
        "H5.assistant.context_budget": ctx.context_budget,
        "H5.assistant.selection_max": ctx.selection_max,
        "H5.assistant.paragraph_max": ctx.paragraph_max,
        "H5.assistant.top_k_pages": ctx.top_k_pages,
        "H6.history_budget": compact.history_budget,
        "H6.keep_turns": compact.keep_turns,
        "H6.keep_budget": compact.keep_budget,
        "H6.hard_cap": compact.hard_cap,
        "H6.summary_max_tokens": compact.summary_max_tokens,
        # the forge coders' caps (forge/limits.py), mirrored as keys.FORGE_*; tests/harness/
        # test_forging.py keeps the two equal
        "H4.forge.max_tool_calls": hk.FORGE_CAP,
        "H4.forge.patch.max_tool_calls": hk.FORGE_PATCH_CAP,
        "H8.deep.spec.write": list(deep_agent.WRITE_SPEC_PARTS),
        "H8.deep.evoui_examples": [],
        "H9.deep.before_write": [],
        "H9.assistant.before_answer": [],
        "H11.deep.after_write": [],
    }
    out: dict[str, Value] = {}
    for k in KEYS:
        if k.dim == "H1":
            out[k.name] = texts[k.name.removeprefix("H1.")]
        elif k.dim == "H3":
            out[k.name] = True
        else:
            out[k.name] = known[k.name]
    return out
