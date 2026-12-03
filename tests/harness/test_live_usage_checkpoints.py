import json
from types import SimpleNamespace

import pytest

from evowiki.llm.usage import Account, Usage
from tests.llm_cases.live import harness


def test_failure_after_an_earlier_report_preserves_metadata_and_all_later_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, 'RESULTS', tmp_path)
    meter = harness.MemoryMeter()
    live = harness.Live('checkpoint', SimpleNamespace(), meter)
    account = Account(user_id='synthetic', group='rsi')
    usage = Usage(provider='scripted', model='fake', input_tokens=10, output_tokens=5, cost_usd=0.1)
    with pytest.raises(RuntimeError, match='later failure'), live.always_reported():
        meter.record(account, 'first', usage, replayed=False)
        live.report({'phase': 'composed', 'candidate_pack': {'H4.assistant.max_tool_calls': 4}})
        meter.record(account, 'second', usage, replayed=False)
        raise RuntimeError('later failure')
    saved = json.loads((tmp_path / 'checkpoint.json').read_text(encoding='utf-8'))
    assert saved['calls'] == 2 and saved['cost_usd'] == 0.2
    assert saved['phase'] == 'composed'
    assert saved['candidate_pack']['H4.assistant.max_tool_calls'] == 4
    assert saved['raised'] == 'RuntimeError: later failure'
