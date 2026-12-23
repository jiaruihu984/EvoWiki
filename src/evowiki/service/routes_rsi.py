"""/wiki/rsi/*: run, list, undo, approve / discard (changes awaiting review) and settings of the per-user RSI cycle. The cycle, its lock, the
background tick and the stale-page rewrite live in `service.rsi_runs`."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from evowiki.actions.ledger import NotDecidable
from evowiki.service import rsi_runs
from evowiki.service.deps import Services, check_user, current_user, get_services
from evowiki.store.rsi import PgRsiStore
from evowiki.teach.change_source import source_for
from evowiki.teach.contracts import (
    ChangeOut,
    RsiSettings,
    RsiSwitch,
    rsi_on,
)
from evowiki.teach.cycle import CycleResult

router = APIRouter(prefix="/wiki/rsi")
log = logging.getLogger(__name__)
Svc = Annotated[Services, Depends(get_services)]
User = Annotated[str, Depends(current_user)]


@router.post("/run")
def post_run(svc: Svc, uid: User) -> CycleResult:
    """Manual trigger: one cycle now, whatever the settings say. 409 while one is running. A2's
    model selection is deferred to the background tick (`a2` = "deferred"), so the request never
    runs its fits."""
    check_user(svc, uid)
    with rsi_runs._exclusive(svc, uid):
        # A2's model selection (1 + k fits) never runs on the request: the tick does it
        res = rsi_runs._cycle(svc, uid).run(uid, rsi_runs._data(svc, uid), trigger="manual",
                                            now=svc.clock(), select_a2=False)
    return res


@router.get("/changes")
def get_changes(svc: Svc, uid: User) -> list[ChangeOut]:
    """Every RSI change of every layer (and of the external sources), newest first."""
    return rsi_runs._cycle(svc, uid).changes(uid, rsi_runs._data(svc, uid), now=svc.clock())


@router.post("/patches/{patch_id}/undo")
def post_undo(patch_id: str, svc: Svc, uid: User) -> ChangeOut:
    """Undo one change: an id with a registered source prefix goes to that source; else a track-A
    patch; else a layer-2 method change (its registry rolls back to from_version). 404 unknown id
    (or another user's), 409 not undoable or a cycle running."""
    check_user(svc, uid)
    return rsi_runs.undo_rsi_change(svc, uid, patch_id)


def _decide(patch_id: str, svc: Services, uid: str, verb: str) -> ChangeOut:
    """A change that waits for the user's review (L2 code patches, review mode): only a source that
    decides its own rows (`approve` / `discard`) takes it. 404 unknown id (track-A patches decide
    through the Bot's ledger, not here), 409 not under review."""
    check_user(svc, uid)
    with rsi_runs._exclusive(svc, uid):
        src = source_for(svc.change_sources, patch_id)
        fn = getattr(src, verb, None) if src is not None else None
        if fn is None:
            raise LookupError(f"no change {patch_id} awaiting review")
        try:
            return fn(uid, patch_id, now=svc.clock())
        except ValueError as e:
            # a refusal's machine code (e.g. `patches_off`) goes out as the 409's `code`
            raise NotDecidable(str(e), error_code=getattr(e, "error_code", None)) from e


@router.post("/patches/{patch_id}/approve")
def post_approve(patch_id: str, svc: Svc, uid: User) -> ChangeOut:
    """Approve a change that waits for the user's review (an L2 code patch: queued for landing)."""
    return _decide(patch_id, svc, uid, "approve")


@router.post("/patches/{patch_id}/discard")
def post_discard(patch_id: str, svc: Svc, uid: User) -> ChangeOut:
    """Discard a change that waits for the user's review (an L2 code patch: never lands)."""
    out = _decide(patch_id, svc, uid, "discard")
    if getattr(svc, "pool", None) is not None:
        from evowiki.contracts.h1_rules import FailedMutation
        from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore
        from evowiki.teach.cycle import USER_REJECTED

        try:
            PgHarnessRsiStore(svc.pool).record_failed_mutation(
                uid,
                FailedMutation(
                    mutation_id=f"rej_{patch_id}"[:80],
                    scope="forge_patch",
                    summary=(out.summary or f"Discarded patch {patch_id}")[:240],
                    failed_stage="user_rejected",
                    why=(out.why or USER_REJECTED)[:400],
                    created_at=svc.clock(),
                ),
            )
        except Exception:
            log.warning(
                "recording user_rejected failed mutation for discarded patch %s/%s failed",
                uid,
                patch_id,
                exc_info=True,
            )
    return out


@router.get("/settings")
def get_rsi_settings(svc: Svc, uid: User) -> RsiSettings:
    check_user(svc, uid)
    return PgRsiStore(svc.pool).settings(uid)


@router.put("/settings")
def put_rsi_settings(body: RsiSettings, svc: Svc, uid: User) -> RsiSettings:
    check_user(svc, uid)
    _require_available(svc, rsi_on(body))
    store = PgRsiStore(svc.pool)
    store.put_settings(uid, body)
    return store.settings(uid)


@router.get("/switch")
def get_rsi_switch(svc: Svc, uid: User) -> RsiSwitch:
    """Whether rounds can run under the user's settings."""
    check_user(svc, uid)
    return RsiSwitch(on=rsi_on(PgRsiStore(svc.pool).settings(uid)))


@router.put("/switch")
def put_rsi_switch(body: RsiSwitch, svc: Svc, uid: User) -> RsiSwitch:
    """The settings' switch: writes every value that decides whether rounds run."""
    check_user(svc, uid)
    _require_available(svc, body.on)
    store = PgRsiStore(svc.pool)
    cur = store.settings(uid)
    limit = cur.harness_month_limit_usd
    store.put_settings(uid, RsiSettings(cycle="weekly" if body.on else "manual", harness=body.on,
                                        harness_month_limit_usd=None if body.on and limit == 0 else limit))
    return RsiSwitch(on=rsi_on(store.settings(uid)))


def _require_available(svc: Services, enabling: bool) -> None:
    if enabling:
        from evowiki.service.routes_setup import rsi_blockers
        if blockers := rsi_blockers(svc):
            raise HTTPException(409, detail={"code": "rsi_setup_incomplete", "params": {"blockers": blockers}})


class MuteFailureClassIn(BaseModel):
    failure_class: str = Field(min_length=1, max_length=120)

    @field_validator("failure_class")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("failure_class must not be blank")
        return clean


class RsiInboxPrefOut(BaseModel):
    """Quiet RSI inbox preferences: permanently muted failure classes and 7-day badge cooldown state."""

    user_id: str
    muted_classes: list[str]
    last_notified_at: AwareDatetime | None
    cooldown_days: int
    in_cooldown: bool
    next_notify_at: AwareDatetime | None


def _inbox_pref_out(pref: object, now: datetime) -> RsiInboxPrefOut:
    from evowiki.store.harness_rsi_ledger import DEFAULT_COOLDOWN_DAYS, InboxPref

    assert isinstance(pref, InboxPref)
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    last = pref.last_notified_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    days = max(1, pref.cooldown_days or DEFAULT_COOLDOWN_DAYS)
    if last is None:
        in_cooldown = False
        next_at = None
    else:
        candidate_next = last + timedelta(days=days)
        in_cooldown = now_utc < candidate_next
        next_at = candidate_next if in_cooldown else None
    return RsiInboxPrefOut(
        user_id=pref.user_id,
        muted_classes=list(pref.muted_classes),
        last_notified_at=last,
        cooldown_days=days,
        in_cooldown=in_cooldown,
        next_notify_at=next_at,
    )


@router.get("/inbox/preferences")
def get_inbox_preferences(svc: Svc, uid: User) -> RsiInboxPrefOut:
    """Return quiet RSI inbox preferences (muted failure classes, 7-day cooldown state)."""
    from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore

    check_user(svc, uid)
    pref = PgHarnessRsiStore(svc.pool).get_inbox_pref(uid)
    return _inbox_pref_out(pref, svc.clock())


@router.post("/inbox/mute")
def post_inbox_mute(body: MuteFailureClassIn, svc: Svc, uid: User) -> RsiInboxPrefOut:
    """Permanently mute a `failure_class` from entering the quiet RSI inbox."""
    from evowiki.harness.inbox import mute_failure_class
    from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore

    check_user(svc, uid)
    now = svc.clock()
    pref = mute_failure_class(PgHarnessRsiStore(svc.pool), uid, body.failure_class, now=now)
    return _inbox_pref_out(pref, now)


@router.delete("/inbox/mute/{failure_class}")
def delete_inbox_mute(failure_class: str, svc: Svc, uid: User) -> RsiInboxPrefOut:
    """Remove a `failure_class` from the permanently muted quiet RSI inbox list (idempotent)."""
    from evowiki.store.harness_rsi_ledger import PgHarnessRsiStore

    check_user(svc, uid)
    clean = failure_class.strip()
    if not clean:
        raise HTTPException(422, detail="failure_class must not be blank")
    if len(clean) > 120:
        raise HTTPException(422, detail="failure_class must be at most 120 characters")
    now = svc.clock()
    pref = PgHarnessRsiStore(svc.pool).unmute_failure_class(uid, clean, now=now)
    return _inbox_pref_out(pref, now)
