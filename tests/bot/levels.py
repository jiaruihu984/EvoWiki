"""The level an action of one kind runs under now: the strictest of its scopes."""

from evowiki.actions.ledger import ActionLedger, strictest
from evowiki.bot.executors_assistant import SCOPES
from evowiki.contracts.bot_settings import Level, Scope


def action_level(ledger: ActionLedger, user_id: str, kind: str) -> tuple[Level, Scope]:
    levels = [(ledger.level(user_id, s), s) for s in SCOPES[kind]]
    level = strictest(lv for lv, _ in levels)
    return level, next(s for lv, s in levels if lv == level)
