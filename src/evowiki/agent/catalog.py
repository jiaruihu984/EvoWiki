"""The assistant's Skill catalog: the method text it loads on demand, and the tools that come
with it. The page writer's skills (write-page: entry text,
references with includes) are read by `agent.skills`; both live under `src/evowiki/skills/`.
Unifying the two loaders is a follow-up (whoever merged first owns the loader: the writer's).

A Skill is a directory `skills/<key>/` with a `SKILL.md` (YAML frontmatter + the rules) and a
`references/` folder of one-level reference files:

    ---
    key: plan-goal              # what load_skill takes
    name: 目标规划               # the catalog's name
    when: 想学新东西、改分块…    # the catalog's one line
    order: 10                   # catalog order (tool order follows it: stable request prefixes)
    tools: [new_goal,...]      # registered once the Skill is loaded
    refs:                       # references/<name>.md; tools registered once it is read
      graph: {when: 改图谱时, tools: [read_graph,...]}
    turn_rule: wrong-answer     # optional: a reference placed in the user message of a turn whose
    ---                         #   code signal holds (the loop decides; BRIDGE)
    rules…

Load-time checks (fail closed, `SkillError`): the frontmatter has only these keys (a Skill can
never carry a tier, a permission or a grant: tiers are code, `agent.tools.ToolTier`); refs are one
level deep; a reference never names another reference's path; every tool named exists in the
injected registry. `version` is a content hash (hash8) of the Skill's files, each reference has its
own; the trace and `prompt_version` carry them.

The tools: `load_skill(skills)` returns the Skills' rules, `read_ref(path)` one reference body
(loading its Skill). Both are read tier, make no model call, and their result is a function of the
files and of what this turn already read (`Activation`): a repeat read says where it was read. A
successful call names what it loaded in `ToolResult.loaded`, part of its recorded result, so which
Skills are active is derived from logged results, never from mutable state outside them.

`activate(...)` is the one place that turns "active Skills + references read" into the ordered
list of tool names a request offers."""

import hashlib
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from evowiki.agent.tool_helpers import HARD_CAP, fail, run_guarded, spec
from evowiki.agent.tools import Tool, ToolContext, ToolResult

SKILLS_ROOT = Path(__file__).resolve().parent.parent / "skills"
SKILL_FILE = "SKILL.md"
REFS_DIR = "references"
_KEYS = frozenset({"key", "name", "when", "order", "tools", "refs", "turn_rule"})
_REF_KEYS = frozenset({"when", "tools"})
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
LOAD_SKILL = "load_skill"
READ_REF = "read_ref"
CALL_TOOL = "call_tool"
META_TOOLS = frozenset({CALL_TOOL, LOAD_SKILL, READ_REF})


class SkillError(ValueError):
    """A Skill directory that breaks the format or the load-time checks."""


def library_version(lib: "SkillLibrary") -> str:
    """One hash over every Skill's version: what the trace records per turn."""
    return hash8(*(f"{s.key}@{s.version}".encode() for s in lib.skills))


def hash8(*parts: bytes) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(len(p).to_bytes(8, "big"))
        h.update(p)
    return h.hexdigest()[:8]


@dataclass(frozen=True)
class Ref:
    skill: str
    name: str
    when: str
    tools: tuple[str, ...]
    body: str
    version: str

    @property
    def path(self) -> str:
        return f"{self.skill}/{self.name}"


@dataclass(frozen=True)
class Skill:
    key: str
    name: str
    when: str
    order: int
    rules: str
    tools: tuple[str, ...]
    refs: Mapping[str, Ref]
    version: str
    turn_rule: str | None = None          # a reference name


@dataclass(frozen=True)
class SkillLibrary:
    skills: tuple[Skill, ...]             # catalog order

    def keys(self) -> tuple[str, ...]:
        return tuple(s.key for s in self.skills)

    def get(self, key: str) -> Skill | None:
        return next((s for s in self.skills if s.key == key), None)

    def ref(self, path: str) -> Ref | None:
        key, _, name = path.partition("/")
        s = self.get(key)
        return None if s is None else s.refs.get(name)

    def paths(self) -> tuple[str, ...]:
        return tuple(r.path for s in self.skills for r in s.refs.values())

    def catalog(self) -> str:
        """One line per Skill: what the core prompt carries, with the tools it brings (a tool not
        offered yet still exists: the model must know, or it says it cannot); a reference that
        brings tools is named with them, so a change behind it costs one read_ref, not a load and
        then a read."""
        lines = []
        for s in self.skills:
            refs = "；".join(f"{r.path}（{'、'.join(r.tools)}）" for r in s.refs.values() if r.tools)
            tools = "、".join(s.tools)
            lines.append(f"- {s.key}（{s.name}）：{s.when}" + (f"。工具：{tools}" if tools else "")
                         + (f"。参考：{refs}" if refs else ""))
        return "\n".join(lines)

    def ordered(self, keys: Collection[str]) -> tuple[str, ...]:
        return tuple(s.key for s in self.skills if s.key in keys)

    def versions(self, keys: Collection[str], refs: Collection[str] = ()) -> dict[str, str]:
        """{key: version} of the Skills, {path: version} of the references, in catalog order."""
        out = {s.key: s.version for s in self.skills if s.key in keys}
        for s in self.skills:
            for r in s.refs.values():
                if r.path in refs:
                    out[r.path] = r.version
        return out

    def all_tools(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(t for s in self.skills
                                   for t in (*s.tools, *(x for r in s.refs.values()
                                                         for x in r.tools))))


def _frontmatter(text: str, where: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        raise SkillError(f"{where}: no frontmatter")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise SkillError(f"{where}: unterminated frontmatter")
    try:
        meta = yaml.safe_load(text[4:end]) or {}
    except yaml.YAMLError as e:
        raise SkillError(f"{where}: bad frontmatter: {e}") from e
    if not isinstance(meta, dict):
        raise SkillError(f"{where}: frontmatter is not a mapping")
    return meta, text[end + 5:].strip()


def _names(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise SkillError(f"{where}: tools must be a list of names")
    return tuple(dict.fromkeys(value))


def _text(meta: Mapping[str, Any], k: str, where: str) -> str:
    v = meta.get(k)
    if not isinstance(v, str) or not v.strip():
        raise SkillError(f"{where}: `{k}` is required")
    return " ".join(v.split())


def _lf(b: bytes) -> bytes:
    return b.replace(b"\r\n", b"\n")


def load_skill_dir(d: Path, registry: Collection[str] | None = None) -> Skill:
    where = str(d.name)
    f = d / SKILL_FILE
    if not f.is_file():
        raise SkillError(f"{where}: no {SKILL_FILE}")
    raw = _lf(f.read_bytes())         # the hash ignores the checkout's line ends
    meta, rules = _frontmatter(raw.decode("utf-8"), where)
    unknown = set(meta) - _KEYS
    if unknown:     # tiers, permissions and grants are code only (B3.1)
        raise SkillError(f"{where}: unknown frontmatter keys {sorted(unknown)}")
    key = _text(meta, "key", where)
    if not _NAME.fullmatch(key) or key != d.name:
        raise SkillError(f"{where}: key must be the directory name")
    order = meta.get("order", 1000)
    if not isinstance(order, int):
        raise SkillError(f"{where}: order must be an integer")
    tools = _names(meta.get("tools"), where)
    refs_meta = meta.get("refs") or {}
    if not isinstance(refs_meta, dict):
        raise SkillError(f"{where}: refs must be a mapping")
    refs: dict[str, Ref] = {}
    parts: list[bytes] = [raw]
    for name in sorted(refs_meta):
        r = refs_meta[name] or {}
        rw = f"{where}/{name}"
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise SkillError(f"{rw}: a reference name is one level (letters, digits, -)")
        if not isinstance(r, dict) or set(r) - _REF_KEYS:
            raise SkillError(f"{rw}: a reference has only `when` and `tools`")
        rf = d / REFS_DIR / f"{name}.md"
        if not rf.is_file():
            raise SkillError(f"{rw}: no {REFS_DIR}/{name}.md")
        body_raw = _lf(rf.read_bytes())
        parts += [name.encode(), body_raw]
        refs[name] = Ref(skill=key, name=name, when=_text(r, "when", rw),
                         tools=_names(r.get("tools"), rw),
                         body=body_raw.decode("utf-8").strip(),
                         version=hash8(body_raw))
    extra = d / REFS_DIR
    if extra.is_dir():
        stray = sorted(p.name for p in extra.iterdir()
                       if p.suffix != ".md" or p.stem not in refs or p.is_dir())
        if stray:
            raise SkillError(f"{where}: references not declared (or nested): {stray}")
    turn_rule = meta.get("turn_rule")
    if turn_rule is not None and turn_rule not in refs:
        raise SkillError(f"{where}: turn_rule names no reference")
    skill = Skill(key=key, name=_text(meta, "name", where), when=_text(meta, "when", where),
                  order=order, rules=rules, tools=tools, refs=refs, version=hash8(*parts),
                  turn_rule=turn_rule)
    if registry is not None:
        named = (*skill.tools, *(t for r in refs.values() for t in r.tools))
        missing = sorted(set(named) - set(registry))
        if missing:
            raise SkillError(f"{where}: tools not in the registry: {missing}")
    return skill


def _check_flat(skills: Sequence[Skill]) -> None:
    """A reference never names another reference's path (one level, P4)."""
    paths = [r.path for s in skills for r in s.refs.values()]
    for s in skills:
        for r in s.refs.values():
            for p in paths:
                if p != r.path and (p in r.body or f"{REFS_DIR}/" in r.body):
                    raise SkillError(f"{r.path}: names another reference ({p})")


def load_library(root: Path = SKILLS_ROOT, *, registry: Collection[str] | None = None,
                 keys: Collection[str] | None = None) -> SkillLibrary:
    """Every Skill under `root` (or only `keys`), checked; catalog order = (order, key)."""
    dirs = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(("_", ".")))
    skills = [load_skill_dir(d, registry) for d in dirs if keys is None or d.name in keys]
    if keys is not None and set(keys) - {s.key for s in skills}:
        raise SkillError(f"unknown skills: {sorted(set(keys) - {s.key for s in skills})}")
    _check_flat(skills)
    return SkillLibrary(tuple(sorted(skills, key=lambda s: (s.order, s.key))))


# ---- what a turn has loaded ----

@dataclass
class Activation:
    """The Skills and references of one turn. `carried`: still active from earlier turns (their
    rules in the system prompt); `preloaded`: by this turn's code signals (rules in the system
    prompt too); `carried_refs`: references read in an earlier turn (named in the system prompt,
    their tools registered; a read gives the body again); `preloaded_refs`: references whose bodies
    the system prompt carries this turn; and what this turn's successful load_skill / read_ref calls
    added (`note`, fed the recorded results in order)."""

    library: SkillLibrary
    carried: tuple[str, ...] = ()
    preloaded: tuple[str, ...] = ()
    carried_refs: tuple[str, ...] = ()
    preloaded_refs: tuple[str, ...] = ()
    loaded: list[str] = field(default_factory=list)         # skill keys, this turn
    read: dict[str, int] = field(default_factory=dict)      # ref path -> the call that read it
    calls: int = 0

    def skills(self) -> tuple[str, ...]:
        return self.library.ordered({
            *self.carried, *self.preloaded, *self.loaded,
            *(p.partition("/")[0] for p in (*self.read, *self.carried_refs,
                                            *self.preloaded_refs))})

    def ruled(self) -> frozenset[str]:
        """The Skills whose rules the model has: in the system prompt, or a load_skill result."""
        return frozenset({*self.carried, *self.preloaded, *self.loaded})

    def refs(self) -> tuple[str, ...]:
        have = {*self.read, *self.carried_refs, *self.preloaded_refs}
        return tuple(p for p in self.library.paths() if p in have)

    def note(self, result: ToolResult) -> None:
        """One recorded load_skill / read_ref result (the loop calls it from after_tool)."""
        self.calls += 1
        if result.error is not None:
            return
        for item in result.loaded:
            if "/" in item:
                self.read.setdefault(item, self.calls)
            elif item not in self.loaded:
                self.loaded.append(item)

    def where_read(self, path: str) -> str | None:
        if path in self.preloaded_refs:
            return "这份参考已经在系统提示里了，照着它做就行"
        n = self.read.get(path)
        return None if n is None else f"这份参考已在这一轮第 {n} 次载入时读过，内容还在上面"


@dataclass(frozen=True)
class ToolSet:
    """What one request offers: tool names in order, and the versions of the Skills and
    references behind them (the trace and `prompt_version` record these)."""
    names: tuple[str, ...]
    versions: Mapping[str, str]


def activate(library: SkillLibrary, *, available: Sequence[str], core: Sequence[str],
             skills: Collection[str], refs: Collection[str],
             also: Sequence[str] = ()) -> ToolSet:
    """The tools a request offers: the core ones, then each active Skill's tools and its read
    references' tools in catalog order, then `also` (e.g. undo while something can be undone) -
    each only if the turn built it (`available`: after the harness pack's toolset), deduplicated."""
    have = set(available)
    names: list[str] = [n for n in core if n in have]
    for s in library.skills:
        if s.key not in skills:
            continue
        names += s.tools
        for r in s.refs.values():
            if r.path in refs:
                names += r.tools
    names += also
    ordered = tuple(dict.fromkeys(n for n in names if n in have))
    return ToolSet(ordered, library.versions(skills, refs))


# ---- the two tools ----

class LoadSkillArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skills: list[str] = Field(min_length=1, max_length=4, description="要载入的技能 key")


class ReadRefArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=3, max_length=80, description="参考的路径，如 edit-wiki/graph")


class UnifiedCallArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64, description="要调用的目标工具名")
    arguments: dict[str, Any] | str | None = Field(
        default=None, description="目标工具的 JSON 参数对象（或 JSON 对象字符串）",
    )


UNIFIED_CALL_DESC = (
    "按工具名调用已载入技能/参考的扩展工具或动态生成的工具。"
    "传入目标工具名 name 与参数对象 arguments；调用技能工具前需先 load_skill 或 read_ref。"
)


def _decode_arg_object(val: Any, label: str) -> dict[str, Any] | ToolResult:
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return fail(f"{label} 不是合法的 JSON 对象")
        if not isinstance(parsed, dict):
            return fail(f"{label} 必须是 JSON 对象")
        return parsed
    return fail(f"{label} 必须是 JSON 对象")


def _whole_call(raw: dict[str, Any]) -> dict[str, Any] | None:
    """The call a model wrote one level too deep ({"arguments": {"name": …, "arguments": {…}}}), or None."""
    if raw.get("name") not in (None, "", "call_tool"):
        return None
    for key, beside in (("arguments", "args"), ("args", "arguments")):
        inner = raw.get(key)
        if isinstance(inner, dict) and isinstance(inner.get("name"), str) and set(inner) <= {"name", "arguments", "args"}:
            if "arguments" in inner or "args" in inner:
                return inner
            if raw.get(beside) is not None:
                return {"name": inner["name"], "arguments": raw[beside]}
    return None


def decode_call_tool_args(raw_args: dict[str, Any]) -> tuple[str, dict[str, Any]] | ToolResult:
    """Validate and normalize `call_tool` inputs.

    Supports both `arguments` and the older `args`, no longer offered (dict or JSON string),
    refusing calls that supply both with differing values, rejecting unknown extra fields, and
    blocking recursive invocation of any meta-tool (`call_tool`, `load_skill`, `read_ref`)."""
    if not isinstance(raw_args, dict):
        return fail("参数不合法：需要对象")
    extra = sorted(set(raw_args) - {"name", "arguments", "args"})
    if extra:
        return fail(f"参数不合法：不支持的字段 {'、'.join(extra)}")
    if isinstance(inner := _whole_call(raw_args), dict):
        raw_args = inner
    name_raw = raw_args.get("name")
    if not isinstance(name_raw, str) or not (1 <= len(name_raw.strip()) <= 64):
        return fail('name 要写目标工具的名字，和 arguments 并列，例如 {"name": "read_path", "arguments": {}}')
    name = name_raw.strip()
    if name in META_TOOLS:
        return fail(f"禁止通过 call_tool 递归调用元工具 {name}，请直接调用 {name}")
    has_arguments = "arguments" in raw_args and raw_args["arguments"] is not None
    has_args = "args" in raw_args and raw_args["args"] is not None
    decoded_arguments: dict[str, Any] | None = None
    decoded_args: dict[str, Any] | None = None
    if has_arguments:
        res = _decode_arg_object(raw_args["arguments"], "arguments")
        if isinstance(res, ToolResult):
            return res
        decoded_arguments = res
    if has_args:
        res = _decode_arg_object(raw_args["args"], "args")
        if isinstance(res, ToolResult):
            return res
        decoded_args = res
    if decoded_arguments is not None and decoded_args is not None and decoded_arguments != decoded_args:
        return fail("参数冲突：arguments 与 args 不能同时传入不同内容")
    target_args = decoded_arguments if decoded_arguments is not None else (decoded_args or {})
    return name, target_args


_KIND_ZH = {"string": "文字", "integer": "整数", "number": "数字", "boolean": "true / false",
            "object": "对象"}


def _deref(schema: Any, defs: Mapping[str, Any]) -> dict[str, Any]:
    """The schema a property points at, without its null branch; its own description is kept."""
    if not isinstance(schema, dict):
        return {}
    about = schema.get("description")
    branches = [b for b in schema.get("anyOf") or () if isinstance(b, dict) and b.get("type") != "null"]
    if len(branches) == 1:
        schema = {**branches[0], **({"description": about} if about else {})}
    ref = schema.get("$ref")
    if isinstance(ref, str):
        target = defs.get(ref.rsplit("/", 1)[-1])
        if isinstance(target, dict):
            schema = {k: v for k, v in target.items() if k != "description"}
            if about:
                schema["description"] = about
    return schema


def _kind_of(schema: Mapping[str, Any], defs: Mapping[str, Any]) -> str:
    if isinstance(schema.get("enum"), list):
        return " / ".join(str(v) for v in schema["enum"] if v != "")
    if "const" in schema:
        return str(schema["const"])
    if schema.get("type") == "array":
        item = _deref(schema.get("items"), defs)
        return "列表，每项是对象" if item.get("properties") else f"列表，每项是{_kind_of(item, defs)}"
    if isinstance(schema.get("anyOf"), list):
        kinds = [_kind_of(_deref(b, defs), defs) for b in schema["anyOf"] if b.get("type") != "null"]
        return "或".join(dict.fromkeys(kinds))
    return _KIND_ZH.get(str(schema.get("type")), "任意")


def _limits_of(schema: Mapping[str, Any]) -> str:
    """The numbers the check holds an argument to, and what a left-out one is taken as."""
    low, high, given = schema.get("minimum"), schema.get("maximum"), schema.get("default")
    out = ""
    if schema.get("type") in ("integer", "number") and (low is not None or high is not None):
        out += f"，{low}–{high}" if None not in (low, high) else f"，至少 {low}" if low is not None else f"，最多 {high}"
    if schema.get("type") == "array" and schema.get("maxItems") is not None:
        out += f"，最多 {schema['maxItems']} 项"
    if given not in (None, "", []) and not isinstance(given, dict):
        out += f"，省略={json.dumps(given, ensure_ascii=False)}"
    return out


def _param_lines(schema: Mapping[str, Any], defs: Mapping[str, Any], depth: int,
                 seen: tuple[str, ...] = ()) -> list[str]:
    need = set(schema.get("required") or ())
    lines: list[str] = []
    for name, raw in (schema.get("properties") or {}).items():
        p = _deref(raw, defs)
        about = " ".join(str(p.get("description") or "").split())
        must = "必填，" if name in need else ""
        lines.append(f"{'  ' * depth}- {name}（{must}{_kind_of(p, defs)}{_limits_of({**p, 'default': raw.get('default')})}）" + (f"：{about}" if about else ""))
        inner = _deref(p.get("items"), defs) if p.get("type") == "array" else p
        if inner.get("properties") and name not in seen:
            lines += _param_lines(inner, defs, depth + 1, (*seen, name))
    return lines


def format_tool_signature(tool: Tool) -> str:
    """All the model reads about a tool a Skill or reference unlocks (its schema is not in the
    request's tool list): the whole description, and every argument with whether it must be given,
    its values, what it is, and what the items of a list look like."""
    params = tool.spec.parameters if isinstance(tool.spec.parameters, dict) else {}
    desc = " ".join((tool.spec.description or "").split())
    head = f"- {tool.spec.name}" + (f"：{desc}" if desc else "")
    lines = _param_lines(params, params.get("$defs") or {}, 1)
    return "\n".join([head, *(lines or ["  （不用给参数）"])])


def _signatures_block(names: Sequence[str], tool_lookup: Callable[[str], Tool | None] | None) -> str:
    if tool_lookup is None or not names:
        return ""
    lines = [format_tool_signature(t) for n in names if (t := tool_lookup(n)) is not None]
    if not lines:
        return ""
    return "\n可用工具（通过 call_tool(name, arguments) 调用）：\n" + "\n".join(lines)


class UnifiedCallTool:
    """Public `call_tool` spec for the assistant (actual execution is pre-resolved in
    `agent.loop.run_loop` via `AgentSpec.resolve_call`)."""

    def __init__(self, *, description: str = UNIFIED_CALL_DESC):
        self.spec = spec(CALL_TOOL, description, UnifiedCallArgs, "read", tier="read")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        decoded = decode_call_tool_args(args)
        if isinstance(decoded, ToolResult):
            return decoded
        name, _ = decoded
        return fail(f"没有这个工具：{name}")


LOAD_CHARS = HARD_CAP - 200      # what one load_skill gives; room for the line naming what is left
LOAD_DESC = "载入一个或几个技能：返回做法和它们的工具说明，工具从下一次调用开始用 call_tool 调。要做的事没有现成工具时用；上下文里已经有这个技能的做法就不用再载入。"
READ_DESC = "读一个技能的参考（例如 edit-wiki/graph）：返回参考正文和工具说明，工具从下一次调用开始用 call_tool 调。上下文里已经有正文就不用再读。"


def _skill_text(s: Skill, tool_lookup: Callable[[str], Tool | None] | None = None) -> str:
    refs = "\n".join(f"- {r.path}：{r.when}" for r in s.refs.values())
    more = f"\n可以读的参考（read_ref）：\n{refs}" if refs else ""
    sigs = _signatures_block(s.tools, tool_lookup)
    return f"【技能·{s.name}】\n{s.rules}{more}{sigs}"


def _ref_text(ref: Ref, tool_lookup: Callable[[str], Tool | None] | None = None) -> str:
    return f"【参考·{ref.path}】\n{ref.body}{_signatures_block(ref.tools, tool_lookup)}"


class LoadSkillTool:
    def __init__(self, activation: Callable[[], Activation],
                 tool_lookup: Callable[[str], Tool | None] | None = None):
        self._act = activation
        self._lookup = tool_lookup
        self.spec = spec(LOAD_SKILL, LOAD_DESC, LoadSkillArgs, "read", tier="read")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(LoadSkillArgs, args, self._run)

    def _run(self, a: LoadSkillArgs) -> ToolResult:
        act = self._act()
        lib = act.library
        keys = list(dict.fromkeys(k.strip().removesuffix(".md") for k in a.skills))
        paths = [k for k in keys if lib.get(k) is None and lib.ref(k) is not None]    # a reference's path: read as one
        keys = [k for k in keys if k not in paths]
        unknown = [k for k in keys if lib.get(k) is None]
        if unknown:       # nothing is loaded: never a silent partial
            return fail(f"没有这些技能：{'、'.join(unknown)}；可以载入的：{'、'.join(lib.keys())}")
        ruled = act.ruled()          # rules already given (a read_ref alone gives none)
        texts = [(s.key, f"【技能·{s.name}】已经载入了，照上面的做法做" if s.key in ruled
                  else _skill_text(s, self._lookup))
                 for s in (lib.get(k) for k in keys) if s is not None]
        texts += [(p, act.where_read(p) or _ref_text(r, self._lookup))
                  for p in paths if (r := lib.ref(p)) is not None]
        # whole Skills only: one that does not fit any more is not loaded, and the result says so
        parts: list[str] = []
        given: list[str] = []
        left: list[str] = []
        for key, text in texts:
            if parts and sum(len(p) + 2 for p in parts) + len(text) > LOAD_CHARS:
                left.append(key)
                continue
            parts.append(text)
            given.append(key)
        if left:
            parts.append(f"（一次放不下，还没有载入：{'、'.join(left)}。要用就再调一次 load_skill。）")
        return ToolResult(content="\n\n".join(parts), loaded=tuple(given), summary="、".join(given))


class ReadRefTool:
    def __init__(self, activation: Callable[[], Activation],
                 tool_lookup: Callable[[str], Tool | None] | None = None):
        self._act = activation
        self._lookup = tool_lookup
        self.spec = spec(READ_REF, READ_DESC, ReadRefArgs, "read", tier="read")

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return run_guarded(ReadRefArgs, args, self._run)

    def _run(self, a: ReadRefArgs) -> ToolResult:
        act = self._act()
        path = a.path.strip().removesuffix(".md")
        ref = act.library.ref(path)
        if ref is None and act.library.get(path) is not None:        # a Skill's key: load it
            return LoadSkillTool(self._act, self._lookup)._run(LoadSkillArgs(skills=[path]))
        if ref is None:
            return fail(f"没有这份参考：{path}；可以读的：{'、'.join(act.library.paths())}")
        seen = act.where_read(path)
        if seen is not None:
            return ToolResult(content=seen, loaded=(ref.path,), summary=ref.path)
        return ToolResult(content=_ref_text(ref, self._lookup), loaded=(ref.path,), summary=ref.path)
