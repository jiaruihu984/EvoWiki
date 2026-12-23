"""Read setup authorities; permission writes use the existing forge switch."""
import os
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from evowiki.contracts.bot_settings import effective_paused
from evowiki.llm.catalog import PROVIDERS, configured, model_specs
from evowiki.runtime.models import refusal_reason
from evowiki.service.backup import EVERY_S, KEEP, BackupConfig
from evowiki.service.deps import Services, check_user, current_user, get_services
from evowiki.store import bot as bot_store
from evowiki.store import forge as forge_store
from evowiki.store.rsi import PgRsiStore
from evowiki.store.usage import latest_attempt, usage_tz
from evowiki.teach.contracts import rsi_on

router = APIRouter(prefix="/wiki/setup")
Svc = Annotated[Services, Depends(get_services)]
User = Annotated[str, Depends(current_user)]


def rsi_blockers(svc: Services, env: Mapping[str, str] = os.environ) -> list[str]:
    """Use the same deep/judge choices as the harness; no clients or calls."""
    from dataclasses import replace

    from evowiki.harness.judge import JudgeUnavailable, judge_configs, judge_for
    blockers = []
    deep = getattr(svc.deep, "llm", None)
    judges = judge_configs(env)
    if svc.gateway is None or deep is None:
        blockers.append("learning_model_missing")
    # the improver uses the model the user picked for RSI (defaulting to the configured provider); only the judge
    # needs a second provider, unless the app runs on one vendor
    if deep is not None:
        try:
            judge_for(deep.config.generator.provider, replace(judges, own=deep.config.generator))
        except JudgeUnavailable:
            blockers.append("judge_model_missing")
    return blockers


def rsi_capabilities(
    svc: Services,
    env: Mapping[str, str] = os.environ,
    *,
    quota_exhausted: bool = False,
):
    """Structured per-capability RSI readiness report (`propose`, `forge_tool`, `propose_patch`),
    distinguishing `lab_disabled`, `missing_dependency`, `no_independent_judge`, and `quota_exhausted`."""
    from dataclasses import replace

    from evowiki.harness.capabilities import (
        detect_optional_dependencies,
        evaluate_rsi_capabilities,
    )
    from evowiki.harness.judge import JudgeUnavailable, judge_configs, judge_for

    lab_on = bool(getattr(svc, "enable_lab", False))
    deep = getattr(svc.deep, "llm", None)
    has_model = svc.gateway is not None and deep is not None
    has_independent_judge = False
    if has_model and deep is not None:
        judges = judge_configs(env)
        try:
            picked = judge_for(deep.config.generator.provider, replace(judges, own=deep.config.generator))
            has_independent_judge = picked.provider != deep.config.generator.provider
        except JudgeUnavailable:
            has_independent_judge = False
    has_wasm, has_git, has_sim = detect_optional_dependencies()
    return evaluate_rsi_capabilities(
        lab_on=lab_on,
        has_learning_model=has_model,
        has_independent_judge=has_independent_judge,
        has_wasm_runtime=has_wasm,
        has_git_worktree=has_git,
        has_simulator=has_sim,
        quota_exhausted=quota_exhausted,
    )


@router.get("/rsi-capabilities")
def get_rsi_capabilities(svc: Svc, uid: User) -> dict:
    check_user(svc, uid)
    return rsi_capabilities(svc).model_dump(mode="json")


def __getattr__(name: str):
    """Keep routes_setup.switch available for callers that patch its functions."""
    if name == "switch":
        from evowiki.forge import switch

        return switch
    raise AttributeError(name)


def forge_state(conn, uid: str, env: Mapping[str, str] = os.environ) -> dict:
    from evowiki.forge import switch

    globally_on = env.get(switch.ENV, "").strip().lower() not in switch.OFF
    blockers = [] if globally_on else ["forge_globally_disabled"]
    out = {"global_allowed": globally_on, "blockers": blockers}
    for level in ("tool", "patch"):
        global_value = forge_store.get_setting(conn, switch.GLOBAL, switch.key(level))
        if global_value is not None and global_value is not True:
            blockers.append(f"{level}_globally_disabled")
        requested = forge_store.get_setting(conn, uid, switch.key(level))
        out[f"requested_{level}"] = requested if isinstance(requested, bool) else switch.DEFAULTS[level]
        out[level] = switch.enabled(conn, uid, level)
    return out


@router.get("")
def get_setup(svc: Svc, uid: User) -> dict:
    check_user(svc, uid)
    with svc.pool.connection() as conn:
        bot = bot_store.get_settings(conn, uid)
        if getattr(svc, "enable_lab", True):
            forge = forge_state(conn, uid)
    if getattr(svc, "enable_lab", True):
        blockers = rsi_blockers(svc)
        rsi = {"on": rsi_on(PgRsiStore(svc.pool).settings(uid)), "available": not blockers, "blockers": blockers}
    else:
        rsi = {"on": False, "available": False, "blockers": ["lab_disabled"]}
        forge = {"global_allowed": False, "blockers": ["lab_disabled"], "tool": False,
                 "patch": False, "requested_tool": False, "requested_patch": False}
    backup = BackupConfig.from_env(os.environ)
    timezone = usage_tz()
    zone = getattr(timezone, "key", None)
    if zone is None:
        offset = svc.clock().astimezone(timezone).utcoffset()
        assert offset is not None
        minutes = int(offset.total_seconds() / 60)
        hours, remainder = divmod(abs(minutes), 60)
        zone = f"UTC{'+' if minutes >= 0 else '-'}{hours:02d}:{remainder:02d}"
    return {"providers": _providers(svc), "model_configured": svc.gateway is not None,
            "rsi": rsi,
            "forge": forge,
            "background": {"paused": effective_paused(bot, svc.clock()), "includes_memory": True,
                           "idle_write": bot.kinds["idle_write"]},
            "backup": {"enabled": backup is not None, "directory": str(backup.folder) if backup else None,
                       "keep": backup.keep if backup else KEEP, "every_seconds": backup.every_s if backup else EVERY_S},
            "usage_timezone": zone}


class ForgePermissions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tool: bool
    patch: bool


@router.put("/forge")
def put_forge(body: ForgePermissions, svc: Svc, uid: User) -> dict:
    check_user(svc, uid)
    if not getattr(svc, "enable_lab", True):
        if body.tool or body.patch:
            raise HTTPException(409, detail={"code": "forge_globally_disabled", "params": {"level": "lab"}})
        return {"tool": False, "patch": False, "requested_tool": False, "requested_patch": False,
                "global_allowed": False, "blockers": ["lab_disabled"]}

    from evowiki.forge import switch

    with svc.pool.connection() as conn, conn.transaction():
        before = forge_state(conn, uid)
        for level, on in body.model_dump().items():
            if on and (not before["global_allowed"] or f"{level}_globally_disabled" in before["blockers"]):
                raise HTTPException(409, detail={"code": "forge_globally_disabled", "params": {"level": level}})
        for level, on in body.model_dump().items():
            switch.set_enabled(conn, uid, level, on, svc.clock())
        return forge_state(conn, uid)


def mask_api_key(key: str | None) -> str | None:
    key = (key or "").strip()
    if not key:
        return None
    return f"{key[:4]}...{key[-4:]}" if len(key) >= 10 else "***" + key[-2:]


ProviderStatus = Literal[
    "ok", "rejected", "unreachable", "unchecked", "incomplete", "response_error"
]

_RESPONSE_ERROR_STATUSES = frozenset({"truncated", "parse_error", "empty_output", "refusal"})


class ProviderKeyOut(BaseModel):
    provider: str
    name: str
    env_var: str
    id: str
    provider_name: str
    configured: bool
    key_tail: str | None = None
    masked_key: str | None = None
    status: ProviderStatus
    status_detail: str | None = None
    base_url: str | None = None
    model: str | None = None
    connected: bool
    model_count: int = 0


class ProviderKeysOut(BaseModel):
    providers: list[ProviderKeyOut]
    model_count: int = 0
    persisted: bool = True
    persist_warning: str | None = None


def _providers(svc: Services) -> list[ProviderKeyOut]:
    choice = getattr(svc, "models", None)
    catalog = choice.catalog if choice else model_specs(os.environ)
    rows: list[ProviderKeyOut] = []
    with svc.pool.connection() as conn:
        for provider, spec in PROVIDERS.items():
            key = os.getenv(spec.key_env)
            env_base = (os.getenv(spec.base_url_env) or "").strip()
            env_model = (os.getenv(spec.model_env) or "").strip()
            ready = configured(provider, os.environ)
            status: ProviderStatus = "unchecked"
            status_detail: str | None = None
            if not ready:
                partial = bool((key or "").strip()) or (
                    provider == "openai_compatible" and bool(env_base or env_model)
                )
                if partial:
                    status = "incomplete"
                    status_detail = "missing_required_fields"
            elif choice:
                attempt = latest_attempt(conn, (provider,), since=choice.health_since)
                refused = refusal_reason(attempt)
                has_model = any(m.provider == provider and m.id in choice.configs for m in catalog)
                att_status = attempt.get("status") if attempt is not None else None
                if refused:
                    status = "rejected"
                    status_detail = refused
                elif att_status == "provider_error":
                    status = "unreachable"
                    status_detail = str(attempt.get("error_type") or "provider_error")
                elif att_status in _RESPONSE_ERROR_STATUSES:
                    status = "response_error"
                    status_detail = str(att_status)
                elif not has_model:
                    status = "incomplete"
                    status_detail = "no_usable_model"
                elif att_status == "accepted":
                    status = "ok"
                else:
                    status = "unchecked"
            connected = status == "ok"
            url = env_base or spec.base_url
            parts = urlsplit(url)
            public_url = parts._replace(query="", fragment="", netloc=parts.netloc.split("@")[-1]).geturl()
            masked = mask_api_key(key)
            configured_model = env_model or None
            rows.append(ProviderKeyOut(
                provider=provider, name=spec.name, env_var=spec.key_env,
                id=provider, provider_name=spec.name, key_tail=masked,
                status=status, status_detail=status_detail, configured=ready, masked_key=masked,
                base_url=public_url if public_url and not (key and key in public_url) else None,
                model=configured_model,
                connected=connected, model_count=sum(m.provider == provider for m in catalog),
            ))
    return rows


@router.get("/providers", response_model=ProviderKeysOut)
def get_providers(svc: Svc, uid: User) -> ProviderKeysOut:
    check_user(svc, uid)
    rows = _providers(svc)
    return ProviderKeysOut(providers=rows, model_count=sum(row.model_count for row in rows))


class ProviderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: str
    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    remove: bool = False
    delete: bool = False


def quote_env_value(value: str) -> str:
    """The `.env` value serialization of scripts/evowiki_setup.py `quote_env_value` (a test keeps
    the two equal): double quotes with `\\` and `"` escaped read back the same in python-dotenv
    and Rust dotenvy; a `$` value without `'`/`\\` is single-quoted (literal in both)."""
    if any(c in value for c in "\r\n\x00"):
        raise ValueError("a .env value cannot contain a line break")
    if "$" in value and "'" not in value and "\\" not in value:
        return f"'{value}'"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _persist(changes: dict[str, str | None]) -> tuple[bool, str | None]:
    from dotenv.parser import parse_stream

    target = Path(os.getenv("EVOWIKI_ENV_FILE") or ".env")
    if not target.is_file() and not os.getenv("EVOWIKI_ENV_FILE"):
        return False, "process_only_no_env_file"
    if not os.access(target if target.exists() else target.parent, os.W_OK):
        return False, "persist_unwritable"
    try:
        text = ""
        if target.is_file():
            with target.open(encoding="utf-8-sig") as stream:
                text = "".join(item.original.string for item in parse_stream(stream) if item.key not in changes)
        if text and not text.endswith("\n"):
            text += "\n"
        for name, value in changes.items():
            if value is not None:
                text += f"{name}={quote_env_value(value)}\n"
        with NamedTemporaryFile(dir=target.parent, mode="w", encoding="utf-8", delete_on_close=False) as tmp:
            tmp.write(text)
            tmp.close()
            Path(tmp.name).replace(target)
    except OSError:
        return False, "persist_failed"
    return True, None


@router.post("/providers", response_model=ProviderKeysOut)
def update_provider(body: ProviderUpdate, svc: Svc, uid: User) -> ProviderKeysOut:
    check_user(svc, uid)
    spec = PROVIDERS.get(body.provider)
    removing = body.remove or body.delete
    if not spec or (not removing and body.api_key is not None and not body.api_key.strip()):
        raise HTTPException(422, "Invalid provider or empty API key")
    changes = {}
    for name, value in ((spec.key_env, body.api_key), (spec.base_url_env, body.base_url),
                        (spec.model_env, body.model)):
        if removing:
            changes[name] = None
        elif value is not None:
            if any(c in value for c in "\r\n\x00"):
                raise HTTPException(422, "Invalid configuration")
            changes[name] = value.strip() or None
    if changes.get(spec.model_env) and len(body.provider) + 1 + len(changes[spec.model_env]) > 256:
        raise HTTPException(422, "Invalid model")
    if url := changes.get(spec.base_url_env):
        try:
            parts = urlsplit(url)
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
                raise ValueError
        except ValueError as exc:
            raise HTTPException(422, "Invalid URL") from exc
    with svc.model_lock:
        persisted, warning = _persist(changes)
        for name, value in changes.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        svc.refresh_models(clear_refusals=True)
        out = get_providers(svc, uid)
        return out.model_copy(update={"persisted": persisted, "persist_warning": warning})
