"""Plain-text rules of a stored section text (single writer: the deep writer writes every page; this
module only reads what it wrote). Version-dependent or uncommon claims are wrapped in ⟦待查证：…⟧."""

import re

CUE_MAX = 120       # a question that carries its own example and numbers fits
# how every writer of a review card asks it (the page writer, the assistant, a card gone stale)
CUE_ASK = "像老师隔了几天随口考他一句那样问，一次只问一件事；那时他手边没有这一页，要用例子，就把情形和数字直接说进问题里"
CUE_ANSWER = "像当面回答他那样说，一两句话"
ANSWER_MAX = 200
LOOKUP = re.compile(r"⟦待查证：(.+?)⟧")


def lookups(body: str) -> tuple[str, ...]:
    """The ⟦待查证：…⟧ claims of a body, in order."""
    return tuple(LOOKUP.findall(body))
