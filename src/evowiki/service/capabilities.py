"""Report configured product features without sending paid or external requests."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from evowiki.forge.sandbox.runtime import available as wasi_available
from evowiki.llm.catalog import configured as provider_configured
from evowiki.llm.catalog import model_specs

if TYPE_CHECKING:
    from evowiki.service.deps import Services

log = logging.getLogger(__name__)


def _has_vision_capability(svc: Services, env: Mapping[str, str]) -> bool:
    """True when scanned-page recognition can run via local layout parsing, an explicitly
    configured `vision` role model, or any configured provider/model supporting `vision=true`."""
    local_layout = env.get("EVOWIKI_LAYOUT_PYTHON", "")
    if local_layout and Path(local_layout).is_file():
        return True
    choice = getattr(svc, "models", None)
    if choice is not None:
        configs = getattr(choice, "configs", None) or {}
        catalog = getattr(choice, "catalog", None) or ()
        if any(spec.vision and spec.id in configs for spec in catalog):
            return True
    pool = getattr(svc, "pool", None)
    if pool is not None:
        try:
            with pool.connection() as conn:
                row = conn.execute(
                    "select 1 from usage_settings where coalesce(models->>'vision', '') <> '' limit 1"
                ).fetchone()
            if row is not None:
                return True
        except Exception:
            log.debug("capabilities vision DB lookup skipped", exc_info=True)
    for spec in model_specs(env):
        if spec.vision and provider_configured(spec.provider, env):
            return True
    return False


def capabilities(svc: Services, env: Mapping[str, str] = os.environ) -> dict:
    def feature(name: str, configured: bool, action: str, *, local_resource: bool = False) -> dict:
        detail = ("已就绪" if local_resource else "已配置") if configured else action
        return {"name": name, "configured": configured, "detail": detail}

    deep = getattr(svc, "deep", None)
    library = getattr(svc, "library", None)
    rows = [
        feature("学习规划与助手", getattr(svc, "gateway", None) is not None,
                "在 .env 填写供应商密钥（ANTHROPIC_API_KEY、DEEPSEEK_API_KEY、OPENAI_API_KEY、GEMINI_API_KEY、MOONSHOT_API_KEY、ZAI_API_KEY 或 EVOWIKI_COMPATIBLE_API_KEY），检查 EVOWIKI_RUNTIME_PROVIDER 后重新启动"),
        feature("页面生成", deep is not None and deep.llm is not None,
                "检查 .env 的模型密钥和后端日志中的页面生成配置错误，然后重新启动"),
        feature("预置交互组件", library is not None and bool(library.list()),
                "运行 uv run --no-sync --env-file .env python -m evowiki.service prepare 初始化组件库",
                local_resource=True),
        feature("联网搜索", bool(env.get("TAVILY_API_KEY")), "选配：在 .env 填写 TAVILY_API_KEY"),
        feature("扫描页识别",
                _has_vision_capability(svc, env),
                "选配：配置任意支持视觉的模型（或在「设置 → 模型」中配置图片查看模型）；或按 docs/runtime.md 安装本地解析，再设置 EVOWIKI_LAYOUT_PYTHON"),
        feature("新工具运行环境", wasi_available(),
                "选配：运行 uv run --no-sync python scripts/fetch_wasi_python.py", local_resource=True),
    ]
    return {"features": rows, "model_access_checked": False,
            "notice": "配置检查不会外发请求；密钥有效性、模型权限、余额和扫描识别运行情况在首次实际使用时验证"}
