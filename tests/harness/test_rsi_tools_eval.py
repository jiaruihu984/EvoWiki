import json
import re

import pytest

from evowiki.agent.trace import NO_TRACE
from evowiki.contracts.harness_pack import EMPTY, HarnessPack
from evowiki.harness.diff import KeyOp, PackDiff, refuse
from evowiki.llm.chat import ChatTurn, ToolCall
from evowiki.llm.models import LLMCall
from evowiki.llm.usage import Account
from evowiki.service.harness_defaults import defaults
from tests.harness.rsi_tools_eval import DEV_ONE, DEV_TWO, HELD_ONE, HELD_TWO, execute, revised
from tests.runtime.helpers import T0


class ReaderModel:
    @staticmethod
    def recorded(req, turn):
        call = LLMCall(id='fake', input_hash='fake', purpose=req.purpose, prompt_version=req.prompt_version,
                       subject=req.subject, provider='scripted', model='fake', model_version=None,
                       params={}, raw_output=json.dumps(turn.model_dump()), parsed_output=turn.model_dump(),
                       cost=0, latency=0, ts=T0)
        return turn, call

    def converse(self, role, req, account):
        offered = {t.name for t in req.tools}
        results = [m.text for m in req.messages if m.role == 'tool']
        text, calls = '', ()
        source_id = DEV_ONE.name if DEV_ONE.name in req.messages[0].text else DEV_TWO.name
        if req.tool_choice == 'none' or 'read_source' not in offered:
            text = '没有读到正文'
        elif not results and source_id == DEV_TWO.name:
            calls = (ToolCall(id='list', name='list_sources', args={}),)
        elif not results or len(results) == 1 and source_id == DEV_TWO.name:
            calls = (ToolCall(id='read', name='read_source', args={'source_id': source_id, 'section_id': 'measurement'}),)
        else:
            text = re.search(r'校验数是 (\d+)', results[-1])[1]
        # force_answer's final request may still contain a successful read result.
        if results and (match := re.search(r'校验数是 (\d+)', results[-1])):
            text, calls = match[1], ()
        turn = ChatTurn(text=text, tool_calls=calls)
        return self.recorded(req, turn)


def test_real_tools_enabling_and_limit_changes_restore_different_failures():
    account = Account(user_id='synthetic', group='rsi')
    faulty = HarnessPack(1, {'H3.assistant.read_source': False, 'H4.assistant.max_tool_calls': 1})
    first = revised(faulty, PackDiff(ops=(KeyOp('H3.assistant.read_source', True),)))
    second = revised(first, PackDiff(ops=(KeyOp('H4.assistant.max_tool_calls', 3),)))
    run = lambda pack, task: execute(ReaderModel(), account, pack, task, NO_TRACE, 'fake')
    assert run(EMPTY, DEV_ONE)['trials'] == [True]
    assert run(EMPTY, DEV_TWO)['trials'] == [True]
    assert run(faulty, DEV_ONE)['trials'] == [False]
    assert run(first, DEV_ONE)['trials'] == [True]
    assert run(first, DEV_TWO)['trials'] == [False]
    fixed = run(second, DEV_TWO)
    assert fixed['trials'] == [True]
    assert [t['name'] for t in fixed['tools']] == ['list_sources', 'read_source']
    assert faulty.values['H3.assistant.read_source'] is False


def test_round_holdouts_are_distinct_from_development_and_each_other():
    groups = [{t.name for t in group} for group in ((DEV_ONE, DEV_TWO), HELD_ONE, HELD_TWO)]
    assert all(groups[i].isdisjoint(groups[j]) for i in range(3) for j in range(i + 1, 3))
    assert {t.token for t in HELD_ONE if t.token}.isdisjoint(t.token for t in HELD_TWO if t.token)


def test_tool_eval_rejects_unrelated_changes():
    with pytest.raises(ValueError, match='Only read_source'):
        revised(EMPTY, PackDiff(ops=(KeyOp('H1.write', 'bad'),)))


def test_two_legal_integer_raises_pass_production_permission_checks():
    two = HarnessPack(1, {'H4.assistant.max_tool_calls': 2})
    to_three = PackDiff(ops=(KeyOp('H4.assistant.max_tool_calls', 3),))
    to_four = PackDiff(ops=(KeyOp('H4.assistant.max_tool_calls', 4),))
    assert refuse(to_three, two, {}, defaults=defaults()) is None
    assert refuse(to_four, two, {}, defaults=defaults()) is not None
    three = revised(two, to_three)
    assert refuse(to_four, three, {}, defaults=defaults()) is None


def test_chained_real_tools_require_exactly_three_and_four_calls():
    from tests.llm_cases.live.test_live_rsi_tool_limits import ROUNDS

    class ChainModel(ReaderModel):
        def converse(self, role, req, account):
            results = [m.text for m in req.messages if m.role == 'tool']
            if results and (match := re.search(r'校验数是 (\d+)', results[-1])):
                turn = ChatTurn(text=match[1])
            elif req.tool_choice == 'none':
                turn = ChatTurn(text='没有读到校验数')
            elif not results:
                turn = ChatTurn(tool_calls=(ToolCall(id='list', name='list_sources', args={}),))
            else:
                source_id = results[0].split(' · ')[0]
                section_id = re.findall(r'§([a-z0-9_]+)', results[-1])[-1]
                turn = ChatTurn(tool_calls=(ToolCall(id=f'read{len(results)}', name='read_source',
                                                    args={'source_id': source_id, 'section_id': section_id}),))
            return self.recorded(req, turn)

    account = Account(user_id='synthetic', group='rsi')
    for needed, (task, _) in enumerate(ROUNDS, 3):
        too_low = HarnessPack(1, {'H4.assistant.max_tool_calls': needed - 1})
        enough = HarnessPack(2, {'H4.assistant.max_tool_calls': needed})
        assert execute(ChainModel(), account, too_low, task, NO_TRACE, 'fake')['trials'] == [False]
        actual = execute(ChainModel(), account, enough, task, NO_TRACE, 'fake')
        assert actual['trials'] == [True]
        assert len(actual['tools']) == needed
