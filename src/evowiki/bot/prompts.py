"""Per-user prompt guidance (参数 redesign, D1 / D3): the user's own wording for a
model step's guidance span (contracts/prompt_steps.py). Every change also writes an already-executed
ledger row (kind `prompt_override`, scope `teaching_params`), so it shows in 最近改了什么 under
讲解习惯 and is undone there (`bot.executors.PromptOverrideExecutor`). The gateway reads them
through the user's harness pack (`store.harness.pack_reader`)."""

import re
from collections.abc import Callable
from datetime import datetime

from evowiki.actions.ledger import ActionLedger
from evowiki.contracts.prompt_steps import STEP_BY_KEY, Step
from evowiki.store import prompts as store
from evowiki.teach import understand_format

KIND = "prompt_override"
SCOPE = "teaching_params"
SOURCE = "bot"
WHY = "在 Prompt 设置中修改"
MAX_CHARS = 4000

EMPTY = "写法不能为空。"
TOO_LONG = f"写法过长，最多 {MAX_CHARS} 字。"
MARKERS = "写法中不能包含 ⟦ 或 ⟧。"
FORMAT = "此处仅填写执行方式；输出格式固定，不可在此修改。"
# Wording that tries to change the output format. A bare "JSON" / "字段" is a legitimate domain
# term (a lesson on JSON, a database 字段) and passes; asking for JSON output or naming the fields
# of the answer does not.
_FORMAT_RE = re.compile(
    r"输出格式|格式要求|返回格式|output format|response format|every field|each field|all fields"
    r"|(输出|返回|回复|改成|改为|换成|以|用)\s*json|json\s*(格式|输出|schema)"
    r"|(output|return|respond|reply|answer)\s+(in|as|with)\s+json|json\s+(format|output|schema)"
    r"|(每个|所有|每一个|全部)字段|字段名")


class PromptInvalid(ValueError):
    """A declared public validation reason (422), localized only when presented."""

    def __init__(self, message: str):
        super().__init__(message)
        self.public_message = message
        self.error_code = {EMPTY: "prompt_empty", TOO_LONG: "prompt_too_long",
                           MARKERS: "prompt_markers", FORMAT: "prompt_format"}[message]
        self.params = {}



def step(key: str) -> Step:
    """LookupError (404) for an unknown step."""
    s = STEP_BY_KEY.get(key)
    if s is None:
        raise LookupError(f"unknown prompt step {key!r}")
    return s


def validate(text: str, *, key: str = "") -> str:
    """The text to store (stripped), or PromptInvalid with the plain reason."""
    t = text.strip()
    if not t and key != "language_style":
        raise PromptInvalid(EMPTY)
    if len(t) > MAX_CHARS:
        raise PromptInvalid(TOO_LONG)
    if "⟦" in t or "⟧" in t:
        raise PromptInvalid(MARKERS)
    if key == "understand" and understand_format.is_incompatible(t):
        raise PromptInvalid(FORMAT)
    low = t.lower()
    if _FORMAT_RE.search(low):
        raise PromptInvalid(FORMAT)
    return t


def summary(name: str, text: str | None) -> str:
    return f"已将「{name}」恢复为默认写法" if text is None else f"已修改「{name}」的写法"


def change(pool, ledger: ActionLedger, user_id: str, key: str, text: str | None, *,
           default: str, now: datetime, new_id: Callable[[str], str]) -> str | None:
    """Set (`text`) or clear (None) the user's guidance of step `key`; returns the override now in
    force (None: the default). A text equal to the default clears the override. A change that
    changes nothing writes nothing; otherwise the override and its ledger row (content: step,
    before, after) commit together."""
    s = step(key)
    new = None if text is None else validate(text, key=key)
    if new == default.strip():
        new = None
    with pool.connection() as conn, conn.transaction():
        store.lock_step(conn, user_id, s.key)
        before = store.get_override(conn, user_id, s.key)
        before_rendered = store.render_override(s.key, before)
        if before_rendered == new:
            return before_rendered
        store.set_override(conn, user_id, s.key, new, now)
        ledger.record_in(conn, user_id, kind=KIND, scope=SCOPE, source=SOURCE,
                         summary=summary(s.name, new), why=WHY,
                         content={"step": s.key, "before": before, "after": new},
                         key=f"prompt:{new_id('prompt')}")
    return new
