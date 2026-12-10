"""Offline cases for profile.fact_judge using a scripted gateway."""

import pytest

from evowiki.llm.gateway import LLMParseError
from evowiki.llm.usage import Account
from evowiki.llm.usage_control import tier_for
from evowiki.runtime.llm_calls import purpose_group
from evowiki.teach.fact_judge import PROMPT_VERSION, PURPOSE, GatewayFactJudge
from tests.wikiapp.script import Script

LINES = {"owned1": "大学二年级", "pending1": "高数学完了"}


def test_judge_compares_all_refs_in_one_fast_call():
    script = Script().push(PURPOSE, {"verdict": "updates", "ref": "owned1"})
    result = GatewayFactJudge(script.gateway(), subject="u").compare("今年升到三年级", LINES)
    assert (result.verdict, result.ref) == ("updates", "owned1")
    (req,) = script.requests(PURPOSE)
    assert all(s in req.prompt for s in ("今年升到三年级", *LINES, *LINES.values()))
    assert req.prompt_version == PROMPT_VERSION and req.params["thinking"] is False
    account = Account(user_id="u", group=purpose_group(PURPOSE), tier_pin="good")
    assert tier_for(account, PURPOSE, "good") == "fast"


@pytest.mark.parametrize("reply,error", [
    ({"verdict": "known", "ref": "other"}, ValueError),
    ({"verdict": "extends"}, LLMParseError),
    ({"verdict": "new", "ref": "pending1"}, LLMParseError),
])
def test_invalid_match_is_a_failed_check(reply, error):
    script = Script().push(PURPOSE, reply)
    with pytest.raises(error):
        GatewayFactJudge(script.gateway(), subject="u").compare("学过微积分", LINES)
