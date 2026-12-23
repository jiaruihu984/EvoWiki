"""A workflow that a crash left behind is resumed only by the same `APP_VERSION`, and DBOS matches its steps
by order: a changed step structure under the same version makes the resumed run fail. So the steps written in
the source are kept in workflow_steps.json with the version they belong to.

After changing steps: bump `dbos_app.APP_VERSION`, then `uv run python -m tests.agent.test_workflow_steps`."""

import ast
import json
from pathlib import Path

from evowiki.agent.dbos_app import APP_VERSION

ROOT = Path(__file__).parents[2] / "src/evowiki"
KEPT = Path(__file__).with_name("workflow_steps.json")
CALLS = {"step", "step_ran", "durable_step"}


def _name(node: ast.expr) -> str:
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def steps_of(source: str) -> list[str]:
    """Step calls and DBOS-decorated functions, in source order."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and _name(node.func) in CALLS and node.args \
                and isinstance(node.args[0], ast.Constant | ast.JoinedStr):
            out.append((node.lineno, node.col_offset, ast.unparse(node.args[0])))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for d in node.decorator_list:
                text = ast.unparse(d)
                if text.startswith(("DBOS.step", "DBOS.workflow")):
                    out.append((node.lineno, 0, f"{text} {node.name}"))
    return [text for _, _, text in sorted(out)]


def current() -> dict[str, list[str]]:
    found = {p.relative_to(ROOT).as_posix(): steps_of(p.read_text(encoding="utf-8")) for p in sorted(ROOT.rglob("*.py"))}
    return {path: steps for path, steps in found.items() if steps}


def test_changed_steps_come_with_a_new_version():
    kept, now = json.loads(KEPT.read_text(encoding="utf-8")), current()
    changed = sorted(p for p in kept["steps"].keys() | now.keys() if kept["steps"].get(p) != now.get(p))
    assert not changed or kept["version"] != APP_VERSION, f"steps changed in {changed}: bump APP_VERSION"
    assert not changed and kept["version"] == APP_VERSION, "update workflow_steps.json (see this file's docstring)"


def test_a_step_added_in_front_is_seen():
    before = "def f():\n    durable.step('a', x)\n"
    assert steps_of(before) == ["'a'"]
    assert steps_of("def f():\n    durable.step('new', y)\n    durable.step('a', x)\n") == ["'new'", "'a'"]


if __name__ == "__main__":
    KEPT.write_text(json.dumps({"version": APP_VERSION, "steps": current()}, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8", newline="\n")
