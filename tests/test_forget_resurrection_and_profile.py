"""T-06 regression coverage with real PostgreSQL transactions and scripted model replies."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from evowiki.contracts.bot_settings import BotSettings
from evowiki.memory.forget_fact import fact_hits, valid_words
from evowiki.service.deps import build_assistant
from evowiki.store import bot
from tests.service.conftest import (
    client as client,  # noqa: PLC0414
)
from tests.service.conftest import (
    services as services,  # noqa: PLC0414
)
from tests.service.conftest import (
    signup,
)
from tests.store import test_retention as retention
from tests.wikiapp.test_review_flow import LATER

pytestmark = pytest.mark.usefixtures("every_skill")
















def test_paused_bot(pool, services, client):
    signup(client)
    assistant = build_assistant(pool, Mock(), services.embedder, services.clock)
    with pool.connection() as c:
        bot.put_settings(c, "u1", BotSettings(paused="always", memory_consolidation=True), LATER)
    assert assistant._deps.memory.background_allowed("u1") is False




def test_casefold_and_noise():
    from evowiki.assistant.tools.actions.common import Refused
    from evowiki.assistant.tools.actions.memory_tools import _forget_memory

    store = Mock()
    store.items.return_value = [SimpleNamespace(content="Python", evidence=[], item_id="x", kind="decision")]
    store.episodes.return_value = []
    assert fact_hits(store, "u1", ["python"])[0].key == "x"
    context = SimpleNamespace(current_words=("忘掉这个",))
    for word in (" ", "的", "我", "a", ".", "!?!"):
        assert not valid_words([word]) and not fact_hits(store, "u1", [word])
        with pytest.raises(Refused, match="至少 2 个字"):
            _forget_memory(SimpleNamespace(keywords=[word], quote="忘掉这个"), None,
                           context, SimpleNamespace(memory_store=store))


def test_run_expires_before_call(pool):
    r = retention
    r._user(pool)
    call = r._call(pool, "original", r.RECENT).model_copy(
        update={"id": "cached", "input_hash": "cache_hash", "replayable": True})
    r.PgCallLog(pool).append(call)
    r.trace.PgRequestLog(pool).record(call.id, "system", "prompt", "schema")
    r._run(pool, "old", r.OLD_TEXT, call_id=call.id)
    assert r._one(pool, "select 1 from llm_request where call_id='cached'")
    r._apply(pool)
    assert not r._one(pool, "select 1 from llm_request where call_id='cached'")
    assert not r._one(pool, "select replayable from llm_call where id='cached'")["replayable"]
