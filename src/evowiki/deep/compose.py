"""The page's text, written in one call before the writer's loop (deep@v51).

The same model writes well when it is asked once for a whole explanation with a sample to follow, and
stiffly when it fills sections one tool call at a time under a page of rules. So a new page's text is
one plain call: the sample page, what to teach, what the learner knows, nothing else. Its headings cut
it into pieces (`pieces`), and the loop then does everything around the text: the outline (one
section per piece), the review cards, the pictures, the practice and the check questions."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from evowiki.contracts.prompt_steps import MARK_CLOSE, MARK_OPEN, marked
from evowiki.deep import skill

PURPOSE = "deep.compose"

ROLE = ("你给一位学习者写一页教程。用 Markdown 写，公式写成 $…$ 或单独一行的 $$…$$。"
        "只输出这一页的正文：不写页面标题，不出练习题，结尾不问他还想听什么。")

_HEADING = re.compile(r"^#{1,6}\s+(.+?)(?:\s+#+)?\s*$")      # closing marks need a space: 「C#」 keeps its own
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


@dataclass(frozen=True)
class Piece:
    heading: str        # "" for an opening above the first heading
    body: str


def system() -> str:
    """The role, then how to write: the write-page skill's own `write` guidance (one text for both
    ways of writing, and the one RSI or the user changes)."""
    return f"{ROLE}\n{MARK_OPEN.format(key='write')}{marked(skill.system_text())['write']}{MARK_CLOSE}"


def prompt(samples: Sequence[str], topic: str, notes: Sequence[str]) -> str:
    """`notes`: what this page and this learner add (his level, the scope, his own rules, materials)."""
    shown = "\n\n".join(f"<样板>\n{s.strip()}\n</样板>" for s in samples)
    return "\n\n".join([f"下面的讲解是他喜欢的写法：\n\n{shown}", topic, *notes])


def pieces(text: str) -> tuple[Piece, ...]:
    """The text cut at its top level of headings (deeper ones stay in their piece); a heading inside
    a code fence is code. The rules between parts go: the page shows its sections apart."""
    lines = text.strip().splitlines()
    heads: list[tuple[int, int, str]] = []       # (line, level, title)
    fence = ""
    for i, ln in enumerate(lines):
        if f := _FENCE.match(ln):
            if not fence:
                fence = f[1]
            elif f[1].startswith(fence):
                fence = ""
        elif not fence and (h := _HEADING.match(ln)):
            heads.append((i, len(ln) - len(ln.lstrip("#")), h[1].strip().strip("*").strip()))
    top = min((level for _, level, _ in heads), default=0)
    cuts = [(i, title) for i, level, title in heads if level == top]
    starts = [(-1, ""), *cuts]
    out = []
    for n, (at, title) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        body = lines[at + 1:end]
        while body and (not body[-1].strip() or _RULE.match(body[-1])):
            body.pop()
        if joined := "\n".join(body).strip():
            out.append(Piece(title[:120], joined))
    return tuple(out)
