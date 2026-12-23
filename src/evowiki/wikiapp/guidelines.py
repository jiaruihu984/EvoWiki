"""The learner's own words behind a rule or an action: a quote checked against what he wrote, the
rules he set himself, and the rule texts he turned down."""

from collections.abc import Iterable

from evowiki.teach.contracts import SpecItem
from evowiki.teach.textsim import squash
from evowiki.wikiapp import teachspec as tspec
from evowiki.wikiapp.state import WikiState


def quoted_in(quote: str, words: Iterable[str]) -> bool:
    """`quote` is verbatim (whitespace ignored) part of one of `words`."""
    q = squash(quote)
    return bool(q) and any(q in squash(w) for w in words)


NOT_QUOTED = "quote 要一字不改地抄他在这次对话里自己写的话"

# rules he owns and stated himself (rule provenance contract)
SAID_ORIGINS = frozenset({"user_ui", "user_chat"})


def stated_evidence(quote: str) -> str:
    return f"你说过「{' '.join(quote.split())}」"


def said_rules(state: WikiState) -> tuple[SpecItem, ...]:
    """The rules that are his own words (`authority=user`, origin user_ui / user_chat / import):
    RSI's, default, seed and pending rules never read as 「你说过的」."""
    try:
        items = tspec.effective_spec(state).items
    except tspec.SpecInvalid:
        return ()
    return tuple(i for i in items if i.authority == "user" and i.origin in SAID_ORIGINS)
