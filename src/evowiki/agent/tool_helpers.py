"""Shared plumbing for agent tools: argument validation, output caps, never-raise wrapper.

A tool's result goes back into the model's context verbatim, so every tool has its own cap well
under `ToolResult.content`'s hard limit; failures come back as `error` results the model can react
to (Claude Code's is_error tool results), never as exceptions that would end the turn. Neutral
home for the assistant, writer and forge tools alike."""

import copy
import json
import types
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ValidationError
from pydantic.fields import FieldInfo

from evowiki.agent.errors import Cancelled
from evowiki.agent.refs import NotNamed
from evowiki.agent.tools import ToolCategory, ToolEffect, ToolResult, ToolSpec, ToolTier
from evowiki.llm.deadline import RequestCancelled
from evowiki.llm.usage import BudgetExceededError

HARD_CAP = 11000             # below ToolResult.content's 12000, leaves room for the cut marker
ERROR_CHARS = 800            # an error lists what may be named instead (agent.refs)

SNIPPET_CHARS = 240
TITLE_CHARS = 300
PAGE_OUTLINE_CHARS = 4000
SECTION_CHARS = 6000
K_CHARS = 4000
SEARCH_CHARS = 4000
FETCH_CHARS = 6000


def clip(text: str, limit: int) -> str:
    """`text` if it fits, else a prefix plus a marker saying how long the original was."""
    if len(text) <= limit:
        return text
    marker = f"\n…[截断，原文共 {len(text)} 字]"
    return text[: max(0, limit - len(marker))] + marker


def parts_of(text: str, size: int) -> list[str]:
    """`text` in parts of at most `size` characters, cut between lines (a longer line is cut inside)."""
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > size:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:size])
            line = line[size:]
        if cur and len(cur) + 1 + len(line) > size:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    return [*parts, cur] if cur or not parts else parts


def part_text(text: str, part: int, size: int) -> str | None:
    """Part `part` (from 1) of `text`, saying which one it is when there are several; None past the last."""
    parts = parts_of(text, size)
    if part > len(parts):
        return None
    if len(parts) == 1:
        return parts[0]
    rest = f"，接着读用 part={part + 1}" if part < len(parts) else "，读完了"
    return f"{parts[part - 1]}\n\n（第 {part} 部分，共 {len(parts)} 部分{rest}）"


def fail(message: str, *, limit: int = ERROR_CHARS) -> ToolResult:
    msg = clip(message, limit)
    return ToolResult(content=f"错误：{msg}", error=msg)


def strip_schema_titles(schema: dict[str, Any]) -> dict[str, Any]:
    """Recursively remove Pydantic-generated metadata `title` keys from a JSON Schema while
    preserving property fields literally named `title` inside `properties`, plus `required`,
    enums, `$ref`, `$defs`, discriminators and all validation keywords."""
    def _walk(node: Any) -> Any:
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "title":
                continue
            if k == "properties" and isinstance(v, dict):
                # Preserve property names (including a property literally named "title")
                out[k] = {prop_name: _walk(prop_schema) for prop_name, prop_schema in v.items()}
            elif k in ("$defs", "definitions", "patternProperties") and isinstance(v, dict):
                out[k] = {def_name: _walk(def_schema) for def_name, def_schema in v.items()}
            else:
                out[k] = _walk(v)
        return out

    result = _walk(schema)
    return result if isinstance(result, dict) else schema


def spec(name: str, description: str, args_model: type[BaseModel],
         effect: ToolEffect, category: ToolCategory | None = None, *,
         acts: bool = False, pauses: bool = False, tier: ToolTier | None = None) -> ToolSpec:
    """`category=None` derives from `effect` (read/network → read, propose → action); so does
    `tier=None` (read/network → read, propose → draft), except that category draft is tier draft."""
    return ToolSpec(name=name, description=description,
                    parameters=strip_schema_titles(args_model.model_json_schema()),
                    effect=effect, category=category,
                    acts=acts, pauses=pauses, tier=tier)


_LISTS = {"list_type", "tuple_type"}
_OBJECTS = {"dict_type", "model_type", "model_attributes_type"}
_MENDS = 3                 # passes: a list written as text may hold objects written as text


def _at(args: Any, loc: Sequence[Any]) -> tuple[Any, Any] | None:
    """The container and key `loc` points at in `args`, or None when it is not there."""
    for part in loc[:-1]:
        try:
            args = args[part]
        except (KeyError, IndexError, TypeError):
            return None
    if not loc or not isinstance(args, dict | list):
        return None
    return args, loc[-1]


def _mend(kind: str, value: Any, required: bool) -> tuple[bool, Any]:
    """(whether the slip is one of form only, the value meant). `...` drops the argument."""
    if value is None and not required:
        return True, ...
    if kind in _LISTS | _OBJECTS and isinstance(value, str) and value.strip()[:1] in ("[", "{"):
        try:
            meant, end = json.JSONDecoder().raw_decode(value.strip())
        except ValueError:
            return False, None
        # a whole value, then brackets closed once too often: nothing is missing from it
        return (True, meant) if not value.strip()[end:].strip("]} \t\r\n") else (False, None)
    if kind in _LISTS and value is not None and not isinstance(value, list | tuple):
        return True, [value]
    if kind == "string_type" and isinstance(value, int | float) and not isinstance(value, bool):
        return True, str(value)
    return False, None


def _named_right(args_model: type[BaseModel], args: Mapping[str, Any]) -> Mapping[str, Any]:
    """An argument under the name another tool gives it. `asked` (his words, which the tools that act at once check) given to a tool that does not take it:
    its `quote`, when that is what the tool calls them (checked there the same way), else left out."""
    fields = args_model.model_fields
    if not isinstance(args, Mapping):
        return args
    # one tool calls it `page`, another `page_id`: the other tool's name for the same argument
    other = {k: k.removesuffix("_id") if k.endswith("_id") else f"{k}_id" for k in args if k not in fields}
    args = {(other[k] if other.get(k) in fields and other[k] not in args else k): v for k, v in args.items()}
    if "asked" not in args or "asked" in fields:
        return args
    rest = {k: v for k, v in args.items() if k != "asked"}
    return {**rest, "quote": args["asked"]} if "quote" in fields and "quote" not in rest else rest


def parse_args[A: BaseModel](args_model: type[A], args: Mapping[str, Any]) -> A:
    """`args` as the tool's model. A slip of form alone is put right here, not sent back: a list or an
    object written as JSON text, one item where a list goes, null for an argument that may be left out,
    a number for text. What was meant is never guessed (ValidationError)."""
    fixed: Any = _named_right(args_model, args)
    for _ in range(_MENDS):
        try:
            return args_model.model_validate(fixed)
        except ValidationError as e:
            fixed, changed = copy.deepcopy(dict(fixed)), False
            for x in e.errors(include_url=False):
                at = _at(fixed, x["loc"])
                if at is None:
                    continue
                box, key = at
                field = _field(args_model, x["loc"])
                ok, value = _mend(x["type"], x.get("input"), field is None or field.is_required())
                if not ok:
                    continue
                changed = True
                if value is ... and isinstance(box, dict):
                    box.pop(key, None)
                elif value is not ...:
                    box[key] = value
            if not changed:
                raise
    return args_model.model_validate(fixed)


def _inner(annotation: Any) -> Any:
    """The annotation under `| None` and `Annotated`."""
    while True:
        if get_origin(annotation) is Annotated:
            annotation = get_args(annotation)[0]
        elif get_origin(annotation) in (Union, types.UnionType):
            rest = [a for a in get_args(annotation) if a is not type(None)]
            if len(rest) != 1:
                return annotation
            annotation = rest[0]
        else:
            return annotation


def _field(model: type[BaseModel] | None, loc: Sequence[Any]) -> FieldInfo | None:
    """The field `loc` names (an item of a list: that list's field), or None."""
    field: FieldInfo | None = None
    here: Any = model
    for part in loc:
        here = _inner(here)
        if isinstance(part, int):
            here = (get_args(here) or (None,))[0]
            continue
        if not (isinstance(here, type) and issubclass(here, BaseModel)):
            return field
        field = here.model_fields.get(str(part))
        if field is None:
            return None
        here = field.annotation
    return field


def _shape(annotation: Any) -> str:
    """How a value of this type is written, as a short example."""
    t = _inner(annotation)
    origin = get_origin(t)
    if origin is Literal:
        return json.dumps(get_args(t)[0], ensure_ascii=False)
    if origin in (list, tuple, set, frozenset):
        return f"[{_shape((get_args(t) or (str,))[0])}]"
    if isinstance(t, type) and issubclass(t, BaseModel):
        need = [k for k, f in t.model_fields.items() if f.is_required()] or list(t.model_fields)[:1]
        return "{" + ", ".join(f'"{k}": {_shape(t.model_fields[k].annotation)}' for k in need) + "}"
    if t is bool:
        return "true"
    if t in (int, float):
        return "1"
    return "{…}" if origin is dict or t is dict else '"…"'


ERRORS_SHOWN = 4
_GIVEN = 40                # characters of a wrong value an error repeats
_ABOUT = 90                # characters of the argument's own description an error repeats


def _broken_json(value: Any) -> str | None:
    """Where a list or object written as text stops being JSON, or None when it is not such a text."""
    if not isinstance(value, str) or value.strip()[:1] not in ("[", "{"):
        return None
    try:
        json.loads(value)
    except json.JSONDecodeError as e:
        return f"第 {e.pos + 1} 个字起读不下去（前面是「{value[max(0, e.pos - 20):e.pos]}」，后面是「{value[e.pos:e.pos + 20]}」）"
    return None


def _problem(x: Any, model: type[BaseModel] | None) -> str:
    """One argument's error for the model: what is wrong, what goes there, and an example."""
    loc, kind, ctx = x["loc"], x["type"], x.get("ctx") or {}
    name = ".".join(map(str, loc)) or "参数"
    field = _field(model, loc)
    about = clip((field.description or "") if field is not None else "", _ABOUT)
    example = f"，例如 {_shape(field.annotation)}" if field is not None else ""
    if loc and isinstance(loc[-1], int) and field is not None:
        example = f"，例如 {_shape((get_args(_inner(field.annotation)) or (str,))[0])}"
    given = clip(json.dumps(x.get("input"), ensure_ascii=False, default=str), _GIVEN)
    if kind in _LISTS | _OBJECTS and (broken := _broken_json(x.get("input"))):
        return (f"{name} 是一段写坏的 JSON 文字：{broken}。直接写成{'列表' if kind in _LISTS else '对象'}，"
                f"不要整个放进引号里{example}")
    if kind == "missing":
        return f"缺少 {name}{example}" + (f"。它是：{about}" if about else "")
    if kind == "value_error":
        why = str(ctx.get("error") or x["msg"].removeprefix("Value error, "))
        return f"{name}：{why}" if loc else why
    if kind == "extra_forbidden":
        near = _field(model, loc[:-1]) if loc[:-1] else None
        owner = _inner(near.annotation) if near is not None else model
        if get_origin(owner) in (list, tuple):
            owner = _inner((get_args(owner) or (None,))[0])
        can = "、".join(owner.model_fields) if isinstance(owner, type) and issubclass(owner, BaseModel) else ""
        return f"没有 {name} 这个参数，去掉它" + (f"；能用的只有：{can}" if can else "")
    want = {
        "literal_error": f"只能是 {str(ctx.get('expected', '')).replace(' or ', '、').replace(', ', '、')}",
        "list_type": "要写成列表", "tuple_type": "要写成列表", "dict_type": "要写成对象",
        "model_type": "要写成对象", "model_attributes_type": "要写成对象",
        "string_type": "要写成文字", "int_type": "要写成整数", "int_parsing": "要写成整数",
        "int_from_float": "要写成整数", "float_parsing": "要写成数字", "float_type": "要写成数字",
        "bool_type": "只能是 true 或 false", "bool_parsing": "只能是 true 或 false",
        "string_too_short": f"至少 {ctx.get('min_length')} 个字",
        "string_too_long": f"最多 {ctx.get('max_length')} 个字",
        "string_pattern_mismatch": "格式不对",
        "too_short": f"至少 {ctx.get('min_length')} 项", "too_long": f"最多 {ctx.get('max_length')} 项",
        "greater_than_equal": f"不能小于 {ctx.get('ge')}", "less_than_equal": f"不能大于 {ctx.get('le')}",
        "greater_than": f"要大于 {ctx.get('gt')}", "less_than": f"要小于 {ctx.get('lt')}",
    }.get(kind, x["msg"])
    if kind in ("literal_error", "string_too_long", "string_too_short", "too_long"):
        example = ""
    return f"{name} {want}，现在给的是 {given}{example}" + (f"。它是：{about}" if about else "")


def validation_errors(e: ValidationError, model: type[BaseModel] | None = None) -> str:
    """The errors for the model to act on. `model`: the arguments' model, for what each one is."""
    found = [_problem(x, model) for x in e.errors(include_url=False)]
    more = f"；另外还有 {len(found) - ERRORS_SHOWN} 处" if len(found) > ERRORS_SHOWN else ""
    return "；".join(found[:ERRORS_SHOWN]) + more


def run_guarded[A: BaseModel](args_model: type[A], args: dict[str, Any],
                              body: Callable[[A], ToolResult]) -> ToolResult:
    """Validate `args`, run `body`, and turn any failure into an error result.

    The `HARD_CAP` backstop only covers content of 11001–12000 chars: anything longer already
    fails `ToolResult` validation inside `body`, which comes back here as an error result."""
    try:
        parsed = parse_args(args_model, args)
    except ValidationError as e:
        return fail(f"参数不合法：{validation_errors(e, args_model)}", limit=1200)
    try:
        r = body(parsed)
    except NotNamed as e:       # the argument names nothing, or several things
        return fail(str(e))
    except (BudgetExceededError, Cancelled, RequestCancelled):
        raise                   # the run's own stop, not the tool's failure (`loop.run_tool`)
    except Exception as e:  # noqa: BLE001 — a tool must never raise into the loop
        return fail(f"{type(e).__name__}: {e}")
    if len(r.content) > HARD_CAP:
        r = r.model_copy(update={"content": clip(r.content, HARD_CAP)})
    return r
