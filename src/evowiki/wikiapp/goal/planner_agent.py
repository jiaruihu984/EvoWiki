"""The planner role's model calls: `goals`' planning steps (S1 blocks, the one-level split, a path's
pages, one reading unit) ask through `observe.JsonLLM`; `PlannerLLM` answers each with a bounded
read-only tool loop instead of one JSON call. The step's own prompt, checks and retries stay in `goals`.

At most `MAX_TOOL_CALLS` calls, the last kept for `submit_plan`, whose arguments are the step's own
answer schema. The read tools: the learner's graph, the goal's attached materials (only when it has
some) and the web (only when it is on). Nothing is written."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ValidationError

from evowiki.agent.errors import Cancelled
from evowiki.agent.loop import run_loop
from evowiki.agent.spec import AgentSpec, LoopLimits, RequestState
from evowiki.agent.tool_helpers import clip, fail
from evowiki.agent.tools import Tool, ToolContext, ToolResult, ToolSpec
from evowiki.belief.aspects import AspectKView
from evowiki.contracts.memory import visible_memory_generation
from evowiki.goals.contracts import cell_id
from evowiki.goals.disambig import PendingNode
from evowiki.goals.intake import SourceToc
from evowiki.llm.chat import ChatMessage, ChatRequest, ToolDef
from evowiki.llm.gateway import LLMParseError
from evowiki.retrieval.embed import Embedder, embedder_from_env
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp.goal.disambig import resolve_new_nodes
from evowiki.wikiapp.goal_nodes import (
    compact_goal_directory,
    compact_subgraph_lines,
    related_nodes_ranked,
)
from evowiki.wikiapp.llm import JSON_PROMPT_VERSION, GatewayJsonLLM
from evowiki.wikiapp.refine_spec import match_topic_slug, render_memory_snapshot_for_user
from evowiki.wikiapp.repo import Snapshot

MAX_TOOL_CALLS = 4
MAX_RESULT_CHARS = 4000
MAX_WEB_QUERY_CHARS = 200
SUBMIT = "submit_plan"
# the steps that may look things up first; every other call of the planner is one JSON call
LOOP_PURPOSES = frozenset({"goals.intake", "goals.enter", "goals.path", "goals.reading.unit"})

PLANNER_SYSTEM = """你是学习规划师，按任务里的规则规划。
- 任务里说的「回复 JSON」，就是用同样的字段调用 submit_plan。
- 现有信息够用就直接提交。只有要确认图谱里的已有概念、查看已绑定的资料，或核实陌生的新主题时才先查，查得越少越好。
- 提交没通过时，按指出的问题改好再提交。"""
NUDGE = "请调用 submit_plan 提交，不要只写文字。"


def _checked(tool_spec: ToolSpec, args: dict[str, Any], result: Callable[[], ToolResult]) -> ToolResult:
    """`result()`, or an error for an argument the tool does not have: left unsaid, a wrong name
    looks like an answer to what was asked."""
    known = tool_spec.parameters["properties"]
    if wrong := sorted(set(args) - set(known)):
        return fail(f"没有这个参数：{'、'.join(wrong)}。可以用：{'、'.join(known)}")
    return result()


class _GraphSearch:
    spec = ToolSpec(
        name="search_graph",
        description="查学习者知识图谱里和 query 相关的已有概念、掌握度和先修（最多 10 条）。",
        parameters={"type": "object", "additionalProperties": False, "required": ["query"], "properties": {
            "query": {"type": "string", "description": "概念或主题"}}},
        effect="read", category="read", tier="read")

    def __init__(self, snap: Snapshot, kv: AspectKView, embedder: Embedder | None) -> None:
        self._state, self._k, self._kv, self._embedder = snap.state, snap.k, kv, embedder

    def _mastery(self, ids: Collection[str]) -> dict[str, float]:
        out = {}
        for cid in set(ids) & set(self._k.concept_ids()):
            aspects = self._kv.aspects(cid)
            if aspects:
                out[cid] = sum(self._kv.cell(cell_id(cid, a)).m for a in aspects) / len(aspects)
        return out

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return _checked(self.spec, args, lambda: self._run(args))

    def _run(self, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolResult(content="query 不能为空", error="empty query")
        hits = related_nodes_ranked(self._state, query, embedder=self._embedder,
                                    recall_max=10, max_nodes=10)
        lines = compact_subgraph_lines(self._state, hits, mastery=self._mastery(hits))
        return ToolResult(content=clip("\n".join(lines), MAX_RESULT_CHARS) or "没有相关的已有概念。")


class _SourceRead:
    spec = ToolSpec(
        name="read_source",
        description="查看本目标绑定的资料里，标题或节号含 section_query 的各节和它们的段落开头。",
        parameters={"type": "object", "additionalProperties": False, "required": ["source_id"], "properties": {
            "source_id": {"type": "string"},
            "section_query": {"type": "string", "description": "节号或标题里的词；不写则从头列出各节"},
            "offset": {"type": "integer", "minimum": 0,
                       "description": "从第几节接着读：上次没读完时，照结果末尾给的写"}}},
        effect="read", category="read", tier="read")

    def __init__(self, sources: Sequence[SourceToc]) -> None:
        self._sources = {s.source_id: s for s in sources}

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return _checked(self.spec, args, lambda: self._run(args))

    def _run(self, args: dict[str, Any]) -> ToolResult:
        toc = self._sources.get(str(args.get("source_id", "")).strip())
        if toc is None:
            return ToolResult(content="这个目标没有绑定这份资料。可用的 source_id："
                              + "、".join(self._sources), error="unauthorized source")
        q = str(args.get("section_query", "")).strip().casefold()
        found = [s for s in toc.sections if not q or q in f"{s.label} {s.title}".casefold()]
        if not found:
            return ToolResult(content="没有匹配的章节。")
        offset = args.get("offset") or 0
        if not isinstance(offset, int) or not 0 <= offset < len(found):
            return fail(f"offset 要在 0 到 {len(found) - 1} 之间")
        text, end = f"《{toc.title[:200]}》共 {len(found)} 节", offset
        for sec in found[offset:]:            # whole sections, as many as one result holds
            lines = [f"- {sec.label} {sec.title}"[:200] + f"：{' '.join(sec.lead.split())[:160]}"]
            if q:
                lines += [f"  ¶{i}: {' '.join(str(getattr(p, 'text', p)).split())[:200]}"
                          for i, p in enumerate(sec.paras[:6])]
            block = "\n" + "\n".join(lines)
            if end > offset and len(text) + len(block) > MAX_RESULT_CHARS - 60:
                break
            text, end = text + block, end + 1
        if end < len(found):
            text += f"\n（还有 {len(found) - end} 节，接着读用 offset={end}）"
        return ToolResult(content=text)


class _WebSearch:
    spec = ToolSpec(
        name="web_search",
        description="联网核实陌生的新主题或版本。只写公开的检索词，不带学习者的个人信息。",
        parameters={"type": "object", "additionalProperties": False, "required": ["query"], "properties": {
            "query": {"type": "string"}}},
        effect="network", category="read", tier="read")

    def __init__(self, search: Callable[[str], str]) -> None:
        self._search = search

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return _checked(self.spec, args, lambda: self._run(args))

    def _run(self, args: dict[str, Any]) -> ToolResult:
        text = re.sub(r"<(\w+)[^>]*>.*?</\1>", " ", str(args.get("query", "")), flags=re.DOTALL)
        query = " ".join(text.split())[:MAX_WEB_QUERY_CHARS]
        if not query:
            return ToolResult(content="query 不能为空", error="empty query")
        return ToolResult(content=clip(self._search(query) or "没有查到公开信息。", MAX_RESULT_CHARS))


class _Submit[T: BaseModel]:
    def __init__(self, schema: type[T]) -> None:
        self.schema = schema
        self.accepted: T | None = None
        self.problem = "没有提交"
        self.spec = ToolSpec(name=SUBMIT, description="提交这次的规划结果。",
                             parameters=inline_schema(schema), effect="propose",
                             category="draft", tier="direct")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            self.accepted = self.schema.model_validate(args)
        except ValidationError as exc:
            self.problem = "；".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}"
                                    for e in exc.errors()[:5])
            return ToolResult(content=f"字段不对，改好再提交：{self.problem}", error=self.problem)
        return ToolResult(content="已提交。")


def inline_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """The JSON Schema with its `$defs` inlined and pydantic's titles left out: not every provider
    follows `$ref` in tool parameters."""
    raw = schema.model_json_schema()
    defs = raw.pop("$defs", {})

    def walk(node: Any, *, names: bool = False) -> Any:
        if isinstance(node, list):
            return [walk(x) for x in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            rest = {k: v for k, v in node.items() if k != "$ref"}
            return walk({**defs[node["$ref"].rsplit("/", 1)[-1]], **rest})
        # under `properties` the keys are field names: a field called title stays
        return {k: walk(v, names=k == "properties" and not names) for k, v in node.items()
                if names or k != "title"}

    out = walk(raw)
    out.pop("description", None)          # the class docstring is for this code's readers
    return out


class PlannerLLM(GatewayJsonLLM):
    """`observe.JsonLLM` of one planning request (module doc). `gateway`: a `PlanningGateway`
    brings the learner's memory files and the web search; a plain one has neither."""

    def __init__(self, gateway: CountingGateway, snap: Snapshot, user_id: str, *, now: datetime,
                 goal: str = "", sources: Sequence[SourceToc] = (), subject: str = "",
                 params: dict | None = None, embedder: Embedder | None = None) -> None:
        super().__init__(gateway, subject=subject or user_id, params=params)
        self.snap, self.user_id, self.goal = snap, user_id, goal
        self.sources, self.embedder = sources, embedder or embedder_from_env()
        self.kv = AspectKView(snap.k, now)
        self.files = getattr(gateway, "memory_files", None)
        self.web_search = getattr(gateway, "web_search_fn", None)

    def __call__[T: BaseModel](self, role: Any, purpose: str, prompt: str, schema: type[T], *,
                               params: dict | None = None) -> T:
        if purpose not in LOOP_PURPOSES:
            return super().__call__(role, purpose, prompt, schema, params=params)
        got = None
        for _ in range(2):           # again when his memory was changed while it planned
            generation = visible_memory_generation(self.files, self.user_id)
            submit, stop = self._run(purpose, prompt, schema, params or {}, generation)
            got = submit.accepted
            if visible_memory_generation(self.files, self.user_id) == generation:
                break
            got = None
        if got is None:
            raise LLMParseError(f"规划没有提交成功（{stop}）：{submit.problem}")
        return got

    def _run[T: BaseModel](self, purpose: str, prompt: str, schema: type[T], params: dict,
                           generation: int | None) -> tuple[_Submit[T], str]:
        submit = _Submit(schema)
        tools: list[Tool] = []
        if self.snap.state.names or self.snap.state.graph.nodes:
            tools.append(_GraphSearch(self.snap, self.kv, self.embedder))
        if self.sources:
            tools.append(_SourceRead(self.sources))
        if self.web_search is not None:
            tools.append(_WebSearch(self.web_search))
        tools.append(submit)
        system, defs = self._system(remember=generation is not None), tuple(ToolDef(
            name=t.spec.name, description=t.spec.description, parameters=t.spec.parameters)
            for t in tools)

        def request(state: RequestState) -> ChatRequest:
            return ChatRequest(purpose=purpose, prompt_version=JSON_PROMPT_VERSION.get(purpose, "v1"),
                               subject=self.subject, system=system, messages=state.messages,
                               tools=defs, tool_choice=state.tool_choice,
                               params={**self.params, **params})

        spec = AgentSpec(
            name="planner", tools=tools, request=request, fence_reads=True,
            cancelled=lambda: visible_memory_generation(self.files, self.user_id) != generation,
            finished=lambda: submit.accepted is not None,
            limits=LoopLimits(max_tool_calls=MAX_TOOL_CALLS, on_cap="force_submit",
                              submit_tool=SUBMIT, text_is_answer=False, max_nudges=1,
                              nudge_text=NUDGE, max_tool_result_chars=MAX_RESULT_CHARS))
        loop = run_loop(spec, lambda req: self.gateway.converse("generator", req),
                        ToolContext(user_id=self.user_id, session_id=f"plan:{self.subject}"),
                        [ChatMessage(role="user", text=prompt, origin="task")])
        try:
            while True:
                next(loop)
        except StopIteration as end:
            result = end.value
        except Cancelled:
            return submit, "cancelled"
        except Exception:
            self.calls.append(None)
            raise
        self.calls.append(result.calls[-1] if submit.accepted is not None and result.calls else None)
        return submit, result.stop

    def _system(self, *, remember: bool) -> str:
        """The planner's rules, his memory (`remember`: not while a forgetting is pending) and the
        goals he already has."""
        state = self.snap.state
        memory = render_memory_snapshot_for_user(
            self.files, self.user_id,
            topic_slug=match_topic_slug(self.files, self.user_id, (self.goal,)),
        ) if remember and self.files is not None else ""
        goals = "\n".join(compact_goal_directory(state))
        return "\n\n".join(x for x in (PLANNER_SYSTEM, memory,
                                       f"他已有的学习目标：\n{goals}" if goals else "") if x)

    def resolve(self, points: Sequence[tuple[str, str]], *, exclude: Collection[str] = ()) -> list[str]:
        """Per new point (name, what it is), the id of the existing node that is the same thing, else
        "" (at most one call; no call when nothing in the graph comes close)."""
        found = resolve_new_nodes(
            self.snap.state, [PendingNode(key=str(i), name=n, definition=d, goal_context=self.goal)
                              for i, (n, d) in enumerate(points)],
            llm=self, goal=self.goal, embedder=self.embedder, exclude=exclude,
            language=self.snap.state.language)
        ids = [(d.existing_id or "") if (d := found.get(str(i))) and d.action == "reuse" else ""
               for i in range(len(points))]
        return ["" if x in ids[:i] else x for i, x in enumerate(ids)]
