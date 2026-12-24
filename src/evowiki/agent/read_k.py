"""read_k: the user's aspect K for some concepts, in the same text the organizer and `ask` read
(`goals/observe.k_text`): band, m, u and the last two evidence notes per cell. Read-only — K only
changes through the deterministic update."""

from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from evowiki.agent.tool_helpers import K_CHARS, clip, fail, run_guarded, spec
from evowiki.agent.tools import ToolContext, ToolResult
from evowiki.goals.contracts import KView
from evowiki.goals.observe import BAND_LABEL, k_text
from evowiki.teach.textsim import squash

_ABOUT = ("看用户对某些概念的掌握情况：每个层面（术语、用途、记号、计算、解读、原理）学得怎么样"
          "（{bands}）、m、u 和最近证据。决定讲多深、跳过什么之前用。"
          "一次最多 8 个概念，结果最多 4000 字。要看点和点之间的关系用 read_graph。")
DESCRIPTION = _ABOUT.format(bands="确定会/可能会/模糊/不会/没证据")
# in the chat: the words he sees, so that the answer can use them as they are
SPOKEN = {"known": "掌握", "likely": "熟悉（还没确认）", "shaky": "熟悉（有些模糊）", "gap": "不会",
          "none": "还没学"}
SPOKEN_DESCRIPTION = _ABOUT.format(bands="掌握/熟悉/不会/还没学") + "对他说时照用这些词，不说数字。"


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")

    concepts: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        min_length=1, max_length=8, description="概念的名字或 id（read_page 大纲的「概念」行里有）")


class ReadKTool:
    def __init__(self, kview: KView, names: Mapping[str, str] | None = None, *,
                 spoken: bool = False):
        """`spoken`: the chat's, whose words he reads."""
        self._kview, self._names = kview, dict(names or {})
        self._labels = SPOKEN if spoken else BAND_LABEL
        self.spec = spec("read_k", SPOKEN_DESCRIPTION if spoken else DESCRIPTION, Args, "read")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(Args, args, self._run)

    def _run(self, a: Args) -> ToolResult:
        ids: dict[str, list[str]] = {}
        for i, n in self._names.items():
            ids.setdefault(squash(n), []).append(i)
        asked = [c if self._kview.aspects(c) else next(iter(ids.get(squash(c), ())), c) for c in a.concepts]
        known = [c for c in dict.fromkeys(asked) if self._kview.aspects(c)]
        unknown = [c for c in dict.fromkeys(asked) if c not in known]
        if not known:
            return fail(f"没有这些概念的掌握记录：{'、'.join(unknown)}。照 read_page 大纲「概念」行里的名字写；那里有而这里没有，就是还没学过")
        text = k_text(self._kview, known, self._names, self._labels)
        if unknown:
            text += "\n没有 K 的概念：" + ", ".join(unknown)
        # the tool line names the points it read (the first three)
        return ToolResult(content=clip(text, K_CHARS),
                          summary="、".join(self._names.get(c, c) for c in known[:3])[:200])
