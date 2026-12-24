"""What a tool argument names, found by code: the model writes the name he sees (a page's title, a
goal, a section's heading, a card's question) and the program finds the id. An id still works. One
name that fits several things is never guessed: the refusal lists them, so the next call can name one."""

import difflib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from evowiki.plain_text import norm_name

SHOWN = 8                 # things a refusal lists
PART_MIN = 2              # characters a piece of a name needs before it may stand for the whole
_MARKS = re.compile(r"[《》「」『』“”\"'§\[\]]")


@dataclass(frozen=True)
class Named:
    """One thing an argument may name: its id and the names he knows it by (the first is shown)."""

    id: str
    names: tuple[str, ...]


class NotNamed(ValueError):
    """The argument names nothing, or several things (the message is the tool error)."""


def _key(text: str) -> str:
    return norm_name(_MARKS.sub("", text))


def listed(items: Iterable[Named]) -> str:
    """The names, the way he sees them; the id too where a name alone would not tell two apart."""
    shown = list(items)[:SHOWN]
    first = [i.names[0] if i.names else i.id for i in shown]
    return "、".join(f"「{n}」" + (f"（id {i.id}）" if first.count(n) > 1 else "")
                    for i, n in zip(shown, first, strict=True))


_LINK = re.compile(r"^#?p:(?=pg_)")      # a page's link, copied from the text it was read in: #p:pg_…


def find(ref: str, items: Sequence[Named], what: str) -> str:
    """The id of the one thing `ref` names: an id, a whole name, else a piece of exactly one name.
    `what`: the Chinese word for the thing (「页面」), for the refusal."""
    ref = _LINK.sub("", ref)
    if any(i.id == ref for i in items):
        return ref
    key = _key(ref)
    hits = [i for i in items if any(_key(n) == key for n in (i.id, *i.names))] if key else []
    if not hits and len(key) >= PART_MIN:
        hits = [i for i in items if any(key in _key(n) for n in i.names)]
    if len(hits) == 1:
        return hits[0].id
    if hits:
        raise NotNamed(f"「{ref}」对得上好几个{what}：{listed(hits)}。看他说的是哪一个，用完整的名字（或 id）再调一次；看不出来就问他。")
    if not items:
        raise NotNamed(f"没有这个{what}：{ref}。现在一个{what}都没有。")
    by_name = {n: i for i in items for n in i.names}
    near = [by_name[n] for n in difflib.get_close_matches(ref, list(by_name), n=SHOWN, cutoff=0.3)]
    shown = list(dict.fromkeys(near)) or list(items)
    raise NotNamed(f"没有这个{what}：{ref}。{'相近的' if near else '现有的'}：{listed(shown)}。")


def only(items: Sequence[Named], what: str, arg: str) -> str:
    """The id when nothing was named and there is just one; else a refusal that lists them."""
    if len(items) == 1:
        return items[0].id
    if not items:
        raise NotNamed(f"现在一个{what}都没有。")
    raise NotNamed(f"有 {len(items)} 个{what}，要说明是哪一个（{arg}，写名字就行）：{listed(items)}。")
