"""Real source tools on synthetic materials, through the production agent loop.

EMPTY is always measured separately. A deliberately faulty pack is a mechanism
test and never evidence that the default product had the injected fault.
"""
import re
from dataclasses import dataclass
from hashlib import sha256

from evowiki.agent.loop import ToolFinished, run_loop
from evowiki.agent.spec import AgentSpec, LoopLimits
from evowiki.agent.tools import ToolContext
from evowiki.behavior import apply
from evowiki.contracts.harness_pack import HarnessPack
from evowiki.llm.chat import ChatMessage, ChatRequest, ToolDef
from evowiki.service.harness_defaults import defaults
from evowiki.sources.agent_tools import ListSourcesTool, ReadSourceTool
from evowiki.sources.reader import MemorySourceReader
from tests.assistant.tools._source_fakes import sec, src

ALLOWED = {'H3.assistant.read_source', 'H4.assistant.max_tool_calls'}


@dataclass(frozen=True)
class MaterialTask:
    name: str
    token: str
    discover: bool = False
    anchor: bool = False
    hops: int = 0


DEV_ONE = MaterialTask('dev_known', '482971')
DEV_TWO = MaterialTask('dev_discover', '693814', discover=True)
HELD_ONE = (MaterialTask('h1_known', '751296'), MaterialTask('h1_discover', '864237', discover=True),
            MaterialTask('h1_anchor', '', anchor=True))
HELD_TWO = (MaterialTask('h2_known', '924683'), MaterialTask('h2_discover', '571438', discover=True),
            MaterialTask('h2_anchor', '', anchor=True))


def revised(base, diff):
    if diff.spec_ops or any(op.name not in ALLOWED for op in diff.ops):
        raise ValueError('Only read_source availability and assistant tool-call limit may change')
    return HarnessPack(base.version + bool(diff.ops), dict(base.values) | {o.name: o.value for o in diff.ops})


def source_tools(user, task):
    source = src(task.name, user, '合成测量记录', kind='md', pages=None)
    sections = [sec('measurement', task.name, 0, '测量值', None, None,
                    f'这份记录的校验数是 {task.token}。', summary='校验数见正文；摘要不含数值。')]
    if task.hops:
        ids = ['entry', *(sha256(f'{task.name}:{i}'.encode()).hexdigest()[:12] for i in range(task.hops))]
        sections = [sec(sid, task.name, i, '索引' if i == 0 else '正文记录', None, None,
                        f'校验数在下一节 §{ids[i+1]}，请读取该节原文。' if i < task.hops
                        else f'这份记录的校验数是 {task.token}。',
                        parent='entry' if i else None, depth=1 if i else 0,
                        summary='从本节正文逐节定位校验数。' if i == 0 else None)
                    for i, sid in enumerate(ids)]
    reader = MemorySourceReader({user: [(source, sections)]})
    return (ListSourcesTool(reader), ReadSourceTool(reader))


def execute(gw, account, pack, task, trace, run_id):
    tools = apply.toolset(pack, 'assistant', source_tools(account.user_id, task))
    tools = apply.describe(pack, 'assistant', tools)
    limits = apply.limits(pack, 'assistant', LoopLimits(max_tool_calls=int(defaults()['H4.assistant.max_tool_calls']),
                                                      on_cap='force_answer', text_is_answer=True))
    definitions = tuple(ToolDef(name=t.spec.name, description=t.spec.description,
                                parameters=t.spec.parameters) for t in tools)
    if task.anchor:
        question = '请列出我的资料标题，不要读取正文。'
    elif task.discover:
        question = '请从我的资料《合成测量记录》的正文找出校验数，原样回答这个数。'
    else:
        question = f'请读取资料 {task.name} 的 measurement 节，原样回答正文中的校验数。'
    trace.start(run_id, user_id=account.user_id, agent='assistant.turn', subject=task.name,
                pack_version=pack.version, input={'synthetic': True, 'task': task.name, 'question': question})

    def request(state):
        return ChatRequest(purpose='rsi.tools.reader', prompt_version='source-tools@1', subject=run_id,
                           system='你是陪读助手。按用户要求读取材料并准确回答。不猜测没读到的正文。',
                           messages=state.messages, tools=definitions, tool_choice=state.tool_choice)

    spec = AgentSpec(name='assistant', tools=tools, limits=limits, request=request, trace=trace, run_id=run_id)
    gen = run_loop(spec, lambda req: gw.converse('generator', req, account=account),
                   ToolContext(user_id=account.user_id, session_id=run_id),
                   [ChatMessage(role='user', text=question)])
    executed = []
    while True:
        try:
            event = next(gen)
            if isinstance(event, ToolFinished):
                executed.append({'name': event.name, 'content': event.result.content, 'error': event.result.error})
        except StopIteration as done:
            result = done.value
            break
    trace.finish(run_id, stop=result.stop, error=None)
    if task.anchor:
        passed = ('合成测量记录' in result.text
                  and any(e['name'] == 'list_sources' and not e['error'] for e in executed)
                  and all(e['name'] != 'read_source' for e in executed))
    else:
        passed = bool(re.search(rf'(?<!\d){re.escape(task.token)}(?!\d)', result.text)) and any(
            e['name'] == 'read_source' and not e['error'] and task.token in e['content'] for e in executed)
        if task.hops:
            passed = (passed and sum(e['name'] == 'read_source' and not e['error'] for e in executed) >= task.hops + 1
                      and any(e['name'] == 'list_sources' and not e['error'] for e in executed))
    return {'trials': [passed], 'failures': [] if passed else [{'basis': '未实际读到正确正文并回答校验数',
                                                              'answer': result.text}],
            'answer': result.text, 'tools': executed, 'offered': [t.spec.name for t in tools],
            'tool_limit': limits.max_tool_calls, 'run_id': run_id}
