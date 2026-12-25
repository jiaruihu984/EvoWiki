"""The program's source as the improver may read it (`search_code`, `read_code`; offered with `propose_patch` only): the
files a code patch may change (`forge.policy`), so nothing of the store, the services, the gateway, or of what proposes,
judges and evaluates a change. What the installed package holds is what runs."""

import ast
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

import evowiki
from evowiki.contracts.redact import redact_secrets
from evowiki.forge import policy

PREFIX = "src/evowiki/"
MAX_HITS = 40
LINE_CLIP = 200
WINDOW = 160                     # lines of one read


@dataclass(frozen=True)
class SourceView:
    """`instead`: path -> text to show for that file (an evaluation that puts an old fault back in the running program
    shows the program that ran)."""

    root: Path = Path(evowiki.__file__).parent
    instead: Mapping[str, str] = field(default_factory=dict)

    @cached_property
    def files(self) -> tuple[str, ...]:
        root = self.root.resolve()
        out = []
        for p in self.root.rglob("*.py"):
            path = PREFIX + p.relative_to(self.root).as_posix()
            if not policy.violation(path, exists=True) and p.resolve().is_relative_to(root):
                out.append(path)
        return tuple(sorted(out))

    def text(self, path: str) -> str:
        if path not in self.files:
            raise LookupError(path)
        return redact_secrets(self.instead.get(path) or (self.root / path.removeprefix(PREFIX)).read_text(encoding="utf-8"))

    def search(self, words: str, under: str = "") -> str:
        """The lines that hold `words` as they are (any case), in the files whose path starts with `under`."""
        hits, more = [], 0
        for path in self.files:
            if not path.startswith(under):
                continue
            for n, line in enumerate(self.text(path).splitlines(), 1):
                if words.lower() in line.lower():
                    if len(hits) < MAX_HITS:
                        hits.append(f"{path}:{n}: {line.strip()[:LINE_CLIP]}")
                    else:
                        more += 1
        return "\n".join([*hits, *([f"（还有 {more} 处，换更具体的词或用 under 缩小范围）"] if more else [])]) or "没有结果"

    def read(self, path: str, line: int = 1) -> str:
        lines = self.text(path).splitlines()
        start = max(1, min(line, len(lines) or 1))
        part = [f"{n}: {t}" for n, t in enumerate(lines[start - 1:start - 1 + WINDOW], start)]
        left = len(lines) - (start - 1 + len(part))
        head = [f"{path}，共 {len(lines)} 行"]
        if len(lines) > WINDOW:
            head.append("里面的函数和类：" + "、".join(f"{name}（{at} 行）" for name, at in _defs("\n".join(lines))))
        return "\n".join([*head, *part, *([f"（后面还有 {left} 行，用 line={start + len(part)} 接着读）"] if left > 0 else [])])


def _defs(text: str) -> list[tuple[str, int]]:
    out = []
    for node in ast.parse(text).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            out.append((node.name, node.lineno))
            if isinstance(node, ast.ClassDef):
                out += [(f"{node.name}.{m.name}", m.lineno) for m in node.body
                        if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef)]
    return out
