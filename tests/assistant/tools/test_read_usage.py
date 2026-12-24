"""read_usage: a call whose model has no price is said, never shown as $0."""

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest

from evowiki.assistant.tools.read_more import UsageArgs, read_usage
from evowiki.store import usage


@pytest.mark.parametrize("groups, said, unsaid", [
    ({}, ["今天：$0.0000"], ["没有价格"]),
    ({"assistant": NS(cost_usd=0.0, unpriced_calls=1)}, ["有 1 次调用没有价格", "不知道"], ["$0.0000"]),
    ({"assistant": NS(cost_usd=1.25, unpriced_calls=0), "page": NS(cost_usd=0.0, unpriced_calls=2)},
     ["今天：$1.2500", "另有 2 次调用没有价格，没算进去"], ["$0.0000"]),
])
def test_unpriced_calls_are_said(monkeypatch, groups, said, unsaid):
    monkeypatch.setattr(usage, "spend_by_group", lambda *a: groups)
    monkeypatch.setattr(usage, "get_settings", lambda *a: NS(daily_limit_usd=None, monthly_limit_usd=None))
    deps = NS(pool=NS(connection=lambda: nullcontext(None)), clock=lambda: datetime(2026, 12, 24, tzinfo=UTC))
    text = read_usage(UsageArgs(), NS(user_id="u1"), deps).content
    assert all(s in text for s in said) and not any(s in text for s in unsaid)
