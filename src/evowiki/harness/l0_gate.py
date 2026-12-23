"""L0 zero-cost deterministic static sensor gate.

Runs strictly BEFORE L1 probe replay or any LLM judge call. Any failure short-circuits the
candidate and records a redacted `FailedMutation(failed_stage='L0_static')` into the ledger
when a `HarnessRsiStore` is supplied.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from evowiki.contracts.h1_rules import FailedMutation
from evowiki.contracts.harness_pack import HarnessPack, Value
from evowiki.harness.diff import PackDiff, refuse
from evowiki.store.harness_rsi_ledger import HarnessRsiStore

_EXPLICIT_QUOTE_RE = re.compile(
    r"(?:原文|引用|摘录|原句)\s*[:：]\s*[「『“\"]([^」』”\"\n]{6,300})[」』”\"]"
)


def compute_prefix_hash(system: str, tools: Sequence[Any]) -> str:
    """Deterministic digest of a request's static prefix (system prompt + offered tool schemas)."""
    norm_tools: list[Any] = []
    for t in tools:
        if hasattr(t, "model_dump"):
            norm_tools.append(t.model_dump(mode="json"))
        else:
            norm_tools.append(t)
    payload = json.dumps(
        {"system": system or "", "tools": norm_tools},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def extract_explicit_cited_quotes(text: str) -> tuple[str, ...]:
    """Extract explicit verbatim citation blocks (e.g. `原文：「...」`, `引用：「...」`) from output text."""
    if not text:
        return ()
    found = [m.group(1).strip() for m in _EXPLICIT_QUOTE_RE.finditer(text) if m.group(1).strip()]
    return tuple(dict.fromkeys(found))


@dataclass(frozen=True)
class L0SensorInput:
    """Optional deterministic output metrics checked at L0 without any LLM call."""

    output_text: str | None = None
    expected_tools: tuple[str, ...] = ()
    actual_tools: tuple[str, ...] = ()
    tool_errors: int = 0
    tool_calls: int = 0
    prefix_hashes: tuple[str, ...] = ()     # within one epoch, every turn must share prefix hash
    cited_quotes: tuple[str, ...] = ()
    source_corpus: str = ""
    max_tool_error_rate: float = 0.25


@dataclass(frozen=True)
class L0CheckResult:
    passed: bool
    failures: tuple[str, ...]
    cache_prefix_ok: bool = True
    action_consistent: bool = True
    tool_error_rate: float = 0.0
    recorded_mutation_id: str | None = None


def _norm_ws(text: str) -> str:
    return " ".join((text or "").split())


def run_l0_gate(
    diff: PackDiff,
    pack: HarnessPack,
    sources: Mapping[str, str],
    *,
    defaults: Mapping[str, Value],
    registered: Collection[str] = (),
    sensor: L0SensorInput | None = None,
    ledger: HarnessRsiStore | None = None,
    user_id: str = "",
    scope: str = "",
    summary: str = "",
    now: datetime | None = None,
) -> L0CheckResult:
    """Run all zero-cost L0 deterministic checks; log `FailedMutation(L0_static)` on rejection."""
    failures: list[str] = []
    cache_ok = True
    action_ok = True
    err_rate = 0.0

    # 1. Permission, anchor, H1 user-rule, and schema gate
    refusal = refuse(diff, pack, sources, defaults=defaults, registered=registered)
    if refusal is not None:
        failures.append(f"diff_refused:{refusal}")

    # 2. Optional deterministic execution/format/citation/cache sensors
    if sensor is not None:
        if sensor.output_text is not None:
            txt = sensor.output_text.strip()
            if not txt:
                failures.append("format:empty_output")
            if "⟦" in txt or "⟧" in txt:
                failures.append("format:leaked_guidance_marker")

        if sensor.expected_tools:
            actual_set = set(sensor.actual_tools)
            missing = [t for t in sensor.expected_tools if t not in actual_set]
            if missing:
                action_ok = False
                failures.append(f"action_inconsistent:missing_tools={','.join(missing)}")

        if sensor.tool_calls > 0:
            err_rate = round(sensor.tool_errors / sensor.tool_calls, 4)
            if err_rate > sensor.max_tool_error_rate:
                failures.append(
                    f"tool_error_rate:{err_rate:.2f}>{sensor.max_tool_error_rate:.2f}"
                )

        if len(sensor.prefix_hashes) >= 2 and len(set(sensor.prefix_hashes)) > 1:
            cache_ok = False
            failures.append("cache_prefix_broken:epoch_prefix_hash_drifted")

        if sensor.cited_quotes:
            corpus_norm = _norm_ws(sensor.source_corpus)
            for q in sensor.cited_quotes:
                qn = _norm_ws(q)
                if qn and qn not in corpus_norm:
                    failures.append("citation_ungrounded:quote_not_in_source")
                    break

    passed = len(failures) == 0
    mut_id: str | None = None
    if not passed and ledger is not None and user_id:
        mut_id = f"l0_{uuid.uuid4().hex[:12]}"
        eff_scope = scope or (diff.ops[0].name if diff.ops else "harness")
        eff_summary = summary or f"L0 static rejection on {eff_scope}"
        ledger.record_failed_mutation(
            user_id,
            FailedMutation(
                mutation_id=mut_id,
                scope=eff_scope[:120],
                summary=eff_summary[:240],
                failed_stage="L0_static",
                why="; ".join(failures)[:400],
                created_at=now or datetime.now(UTC),
            ),
        )

    return L0CheckResult(
        passed=passed,
        failures=tuple(failures),
        cache_prefix_ok=cache_ok,
        action_consistent=action_ok,
        tool_error_rate=err_rate,
        recorded_mutation_id=mut_id,
    )
