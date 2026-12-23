"""Explicit RSI & Lab capability readiness checks.

Separates the four distinct operational blockers per capability (`propose`, `forge_tool`,
`propose_patch`) so the UI and routes never conflate "lab turned off" with "missing optional
dependency", "single vendor / no independent judge", or "quota exhausted".

`JUDGE_CALIBRATED` stays anchored in `harness/anchors.py` and is reported verbatim here.
"""

from __future__ import annotations

import importlib.util
import shutil
from typing import Literal

from pydantic import BaseModel, ConfigDict

from evowiki.harness.anchors import JUDGE_CALIBRATED

CapabilityName = Literal["propose", "forge_tool", "propose_patch"]
CapabilityStatus = Literal[
    "ready",
    "lab_disabled",
    "missing_dependency",
    "no_independent_judge",
    "quota_exhausted",
]


class CapabilityCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: CapabilityName
    status: CapabilityStatus
    available: bool
    reason: str = ""
    missing: tuple[str, ...] = ()


class RsiCapabilitiesReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    lab_enabled: bool
    judge_calibrated: bool
    propose_only: bool
    capabilities: tuple[CapabilityCheck, ...]
    summary_blockers: tuple[str, ...] = ()

    def by_name(self, name: CapabilityName) -> CapabilityCheck:
        for cap in self.capabilities:
            if cap.name == name:
                return cap
        raise KeyError(name)


def detect_optional_dependencies() -> tuple[bool, bool, bool]:
    """Detect optional local runtime dependencies without raising:
    `(has_wasm_runtime, has_git_worktree, has_simulator)`."""
    has_wasm = importlib.util.find_spec("wasmtime") is not None
    has_git = shutil.which("git") is not None
    has_sim = importlib.util.find_spec("evowiki.simulator") is not None
    return has_wasm, has_git, has_sim


def evaluate_rsi_capabilities(
    *,
    lab_on: bool,
    has_learning_model: bool,
    has_independent_judge: bool,
    has_wasm_runtime: bool = True,
    has_git_worktree: bool = True,
    has_simulator: bool = True,
    quota_exhausted: bool = False,
) -> RsiCapabilitiesReport:
    """Evaluate readiness of `propose`, `forge_tool`, and `propose_patch` independently."""
    checks: list[CapabilityCheck] = []
    blockers: list[str] = []

    def _base_status() -> tuple[CapabilityStatus | None, str, tuple[str, ...]]:
        if not lab_on:
            return "lab_disabled", "实验室功能未开启（默认关闭，不影响正常学习与写作）", ()
        if quota_exhausted:
            return "quota_exhausted", "RSI 本月预算或额度已耗尽，请调整限额或等待下个周期", ()
        if not has_learning_model:
            return "missing_dependency", "尚未配置学习模型，无法运行改进重放", ("learning_model",)
        if not has_independent_judge:
            return "no_independent_judge", "当前仅配置了单一供应商，缺少独立跨厂商裁判模型", ()
        return None, "", ()

    base_st, base_reason, base_missing = _base_status()
    if base_st is not None:
        blockers.append(base_st)

    # 1. `propose` (H1-H11 rule/config delta proposals)
    if base_st is not None:
        checks.append(CapabilityCheck(
            name="propose", status=base_st, available=False,
            reason=base_reason, missing=base_missing,
        ))
    else:
        checks.append(CapabilityCheck(
            name="propose", status="ready", available=True,
            reason="可生成改进提案（等待学习者批准）" if not JUDGE_CALIBRATED else "就绪",
        ))

    # 2. `forge_tool` (WASI sandboxed tool forging)
    if base_st is not None:
        checks.append(CapabilityCheck(
            name="forge_tool", status=base_st, available=False,
            reason=base_reason, missing=base_missing,
        ))
    elif not has_wasm_runtime:
        checks.append(CapabilityCheck(
            name="forge_tool", status="missing_dependency", available=False,
            reason="缺少 WASI 沙箱运行依赖（wasmtime），无法锻造工具",
            missing=("wasmtime",),
        ))
        if "missing_dependency" not in blockers:
            blockers.append("missing_dependency")
    else:
        checks.append(CapabilityCheck(
            name="forge_tool", status="ready", available=True,
            reason="WASI 沙箱工具锻造就绪（生成后仍需学习者批准）",
        ))

    # 3. `propose_patch` (isolated git worktree code patches)
    if base_st is not None:
        checks.append(CapabilityCheck(
            name="propose_patch", status=base_st, available=False,
            reason=base_reason, missing=base_missing,
        ))
    else:
        missing_patch: list[str] = []
        if not has_git_worktree:
            missing_patch.append("git")
        if not has_simulator:
            missing_patch.append("simulator")
        if missing_patch:
            checks.append(CapabilityCheck(
                name="propose_patch", status="missing_dependency", available=False,
                reason=f"缺少代码补丁隔离依赖（{'、'.join(missing_patch)}）",
                missing=tuple(missing_patch),
            ))
            if "missing_dependency" not in blockers:
                blockers.append("missing_dependency")
        else:
            checks.append(CapabilityCheck(
                name="propose_patch", status="ready", available=True,
                reason="隔离 worktree 代码补丁提案就绪（仍需学习者审批）",
            ))

    return RsiCapabilitiesReport(
        lab_enabled=lab_on,
        judge_calibrated=JUDGE_CALIBRATED,
        propose_only=not JUDGE_CALIBRATED,
        capabilities=tuple(checks),
        summary_blockers=tuple(blockers),
    )
