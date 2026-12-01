"""Apply a user's pack to the writer's component catalog and EvoUI examples."""

from collections.abc import Mapping, Sequence
from typing import Any

from evowiki.contracts.harness_pack import HarnessInvalid, HarnessPack
from evowiki.contracts.harness_steps import Preset, parse_examples, parse_presets


def components(pack: HarnessPack, comps: Sequence[Any]
               ) -> tuple[Mapping[str, str], Mapping[str, tuple[Preset, ...]]]:
    """(notes, presets) for the catalog (H8), keyed by component id. Fail closed: a note or preset
    of a component not in `comps`, a preset of a fixed-content component, or a preset config that
    does not validate (the check place_component runs) is HarnessInvalid."""
    stored = pack.with_prefix("H8.component.")
    if not stored:
        return {}, {}
    from evowiki.deep.components import ConfigInvalid, instantiate
    by_id = {c.component_id: c for c in comps}
    notes: dict[str, str] = {}
    presets: dict[str, tuple[Preset, ...]] = {}
    for name, value in stored.items():
        cid, _, what = name[len("H8.component."):].rpartition(".")
        c = by_id.get(cid)
        if c is None:
            raise HarnessInvalid(f"手册里给组件 {cid} 写的内容，组件库里已经没有这个组件了")
        if what == "note":
            notes[cid] = str(value)
            continue
        if c.config_schema is None:
            raise HarnessInvalid(f"手册里给组件 {cid} 加了预设，但它是固定内容的组件")
        items = parse_presets(value)
        for p in items:
            try:
                instantiate(c, p.config)
            except ConfigInvalid as e:
                raise HarnessInvalid(f"组件 {cid} 的预设「{p.name}」配置不合法") from e
        presets[cid] = items
    return notes, presets


def evoui_examples(pack: HarnessPack) -> tuple[dict[str, Any], ...]:
    """Extra EvoUI templates [{name, use, block, group}] (H8); each block must pass the EvoUI validator,
    else HarnessInvalid. () when unset."""
    value = pack.items("H8.deep.evoui_examples")
    if value is None:
        return ()
    from evowiki.deep.evoui import validate
    out = []
    for e in parse_examples(value):
        problems = validate(e.block)
        if problems:
            raise HarnessInvalid(f"示例「{e.name}」：块不合法：" + "；".join(problems[:8]))
        out.append({"name": e.name, "use": e.use, "block": e.block,
                    **({"group": e.group} if e.group else {})})
    return tuple(out)
