import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "evowiki"
REMOVED = tuple(f"evowiki.{name}" for name in (
    "content", "evidence", "pipeline", "simulator", "evaluation", "view", "render",
    "rep", "wiki", "experiments", "rsib",
))


def _imports(path: Path) -> list[str]:
    out: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out += [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
    return out


def test_product_has_no_v1_imports():
    bad = sorted(f"{p.relative_to(SRC)}: {m}"
                 for p in SRC.rglob("*.py")
                 for m in _imports(p)
                 if any(m == f or m.startswith(f + ".") for f in REMOVED))
    assert bad == []


def test_schema_exports():
    from evowiki import schema
    from evowiki.timeutil import days_between

    assert (schema.Lang.EN.value, schema.Lang.ZH.value) == ("en", "zh")
    assert schema.days_between is days_between
