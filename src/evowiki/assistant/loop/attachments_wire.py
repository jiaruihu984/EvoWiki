
import hashlib
from collections.abc import Generator, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from evowiki.agent import durable
from evowiki.agent.errors import Cancelled, FirstToolRefused, classify
from evowiki.agent.loop import (
    LoopResult,
    Paused,
    ToolFinished,
    ToolStarted,
    run_tool,
)
from evowiki.agent.tools import Tool, ToolContext, ToolResult
from evowiki.assistant.attachments import (
    GONE_DETAIL,
    NEEDS_VISION,
    Attachment,
    AttachmentGone,
    AttachmentUnusable,
    NeedsVision,
    Order,
    Placement,
    Plan,
    attachment_out,
    budget,
    ensure_usable,
    limit,
    order,
    place,
    plan,
    window,
)
from evowiki.assistant.citations import TurnCitations
from evowiki.assistant.compact import (
    history_tokens,
)
from evowiki.assistant.contracts import (
    AskEvent,
    AssistantEvent,
    CellChange,
    ErrorEv,
    MessageIn,
    Observed,
    StatusLine,
    TextDelta,
    ToolEnd,
    ToolStart,
)
from evowiki.conversation.contracts import AttachmentOut
from evowiki.conversation.session import (
    EntryType,
    SessionInfo,
    SessionState,
)
from evowiki.conversation.status_line import (
    NO_NAMES,
    StatusNames,
    status_line,
)
from evowiki.conversation.tool_rows import HIDDEN_ROWS, QUIET_ROWS, done_row
from evowiki.llm.chat import (
    DocPart,
    ImagePart,
    ImagesNotSupported,
)
from evowiki.llm.gateway import Gateway
from evowiki.llm.providers.base import notice_error
from evowiki.llm.usage import Account, BudgetExceededError
from evowiki.llm.usage_control import UnsupportedReasoning
from evowiki.sources.chat_cite import needs_check, without_open_mark
from evowiki.sources.parse_pdf import render_pages
from evowiki.sources.vision_pages import (
    ImageTranscript,
    SourceInvalidatedError,
    VisionTranscriber,
    format_transcript_block,
)
from evowiki.store.usage import BudgetNotConfirmed

from .context import LiveSource, TurnDeps, _Pos
from .prompts import PURPOSE, SEGMENT_SEP, log


def _classify(exc: BaseException) -> tuple[str, bool]:
    if isinstance(exc, BudgetNotConfirmed):
        return "refused", False
    info = classify(exc)
    return info.code, info.retryable


# the busy line of an assistant turn: the composer has a model picker, so switching model is
# something the user can do (the other surfaces keep llm.providers.BUSY_TEXT, 「…请稍后重试」)
BUSY_SWITCH = "请切换模型重试"


def _error(exc: BaseException) -> ErrorEv:
    """Map an assistant-turn exception to its user-facing `ErrorEv`."""
    if isinstance(exc, NeedsVision | ImagesNotSupported):
        return ErrorEv(code="needs_vision", retryable=False, detail=NEEDS_VISION)
    if isinstance(exc, AttachmentUnusable):
        return ErrorEv(code="bad_request", retryable=False, detail=exc.detail)
    if isinstance(exc, AttachmentGone):
        return ErrorEv(code="bad_request", retryable=False, detail=GONE_DETAIL)
    if isinstance(exc, FirstToolRefused):
        return ErrorEv(code="refused", retryable=False, detail=exc.detail[:500])
    if isinstance(exc, UnsupportedReasoning):
        return ErrorEv(code="reasoning_unsupported", retryable=False, detail=str(exc))
    code, retryable = _classify(exc)
    notice = notice_error(exc)
    if notice is not None and code == notice.code:
        return ErrorEv(code=code, retryable=retryable,
                       detail=BUSY_SWITCH if code == "llm_busy" else notice.user_text)
    if isinstance(exc, BudgetExceededError):
        return ErrorEv(code=code, retryable=retryable, detail=exc.line("本次未能处理"))
    return ErrorEv(code=code, retryable=retryable, detail=str(exc)[:500])


def _with_current_uses(deps: TurnDeps, user_id: str, atts: dict[str, Attachment],
                       ids: Sequence[str]) -> dict[str, Attachment]:
    """The session's attachments with the uses (and import state) they have now: an action of this
    turn may have added one (mark_source_use, a goal from the file), and done's cards then say it is
    kept and the plugin follows the import it started. A failed re-read keeps the turn-start ones
    (logged)."""
    try:
        now = {a.source_id: a for a in deps.attachments.load(  # type: ignore[union-attr]
            user_id, list(dict.fromkeys(ids)), content=False)}
    except Exception:  # noqa: BLE001 - best-effort logging or attachment refresh
        log.warning("could not re-read the uses of %s; done shows the turn-start ones", list(ids),
                    exc_info=True)
        return atts
    return {**atts, **{i: replace(atts[i], source=now[i].source, uses=now[i].uses,
                                  linked=now[i].linked)
                       for i in ids if i in now and i in atts}}


@dataclass(frozen=True)
class _FrozenRoute:
    """Turn-frozen model route (`provider`, `model`, `window_tokens`, and optional `sees`)."""

    provider: str
    model: str | None
    window_tokens: int
    sees: bool | None = None


def _route_model_ref(gw: Gateway, acct: Account | None) -> tuple[str, str | None]:
    """Resolve the routed `(provider, model)` pair once for the turn, preferring `route_ref`
    while still honoring instance-level `route_provider` overrides in tests."""
    ref_fn = getattr(gw, "route_ref", None)
    prov_fn = getattr(gw, "route_provider", None)
    ref = ref_fn("generator", acct, PURPOSE) if callable(ref_fn) else None
    if callable(prov_fn) and (ref is None or "route_provider" in getattr(gw, "__dict__", {})):
        prov = prov_fn("generator", acct, PURPOSE)
        if ref is not None and ref.provider == prov:
            return prov, ref.model
        return prov, None
    if ref is not None:
        return ref.provider, ref.model
    raise AttributeError("gateway has neither route_ref nor route_provider")


def _freeze_route(gw: Gateway, acct: Account | None) -> _FrozenRoute:
    """Freeze `(provider, model, window_tokens)` in a single durable step so attachment
    budget/limit and `AgentSpec.max_context_tokens` share one snapshot across the turn and
    across DBOS replays even if the user switches models mid-replay."""
    def _read() -> dict[str, Any]:
        provider, model = _route_model_ref(gw, acct)
        return {"provider": provider, "model": model, "window": window(provider, model)}

    raw = durable.step("assistant.route", _read)
    if isinstance(raw, str):
        # Backwards-compatible replay of pre-B4/B5 durable steps that stored only provider.
        return _FrozenRoute(provider=raw, model=None, window_tokens=window(raw, None))
    provider = str(raw["provider"])
    model = raw.get("model")
    win = int(raw["window"]) if raw.get("window") is not None else window(provider, model)
    return _FrozenRoute(provider=provider, model=model, window_tokens=win)


@dataclass(frozen=True)
class _Attached:
    plan: Plan
    gateway: Gateway
    account: Account | None
    atts: dict[str, Attachment]
    route: _FrozenRoute | None = None


_TRANSCRIPT_RECOVERED_NOTE = "已给出视觉转写"
_TRANSCRIPT_EVICTED_NOTE = (
    "之前那一轮的视觉转写缓存已失效（可能因服务重载或已清理）；"
    "本轮未自动重新看图，请勿猜测未见细节，可结合之前回答作答或请用户重新发送该图片"
)


def _lookup_historical(
    transcriber: Any,
    *,
    user_id: str,
    sha256: str | None,
    source_id: str | None,
    page: int | None,
) -> Any:
    """Zero-cost lookup for an earlier turn's cached/persisted image transcript."""
    if hasattr(transcriber, "get_historical"):
        return transcriber.get_historical(
            user_id=user_id, sha256=sha256, source_id=source_id, page=page,
        )
    if sha256 is not None and hasattr(transcriber, "get_cached"):

        probe = ImagePart(
            media_type="image/png",
            sha256=sha256,
            data_b64="",
            name="",
            source_id=source_id,
            page=page,
        )
        return transcriber.get_cached(probe, user_id=user_id)
    return None


def _annotate_statement(
    statement: str,
    *,
    recovered_sids: set[str],
    missing_sids: Sequence[str],
) -> str:
    """Keep the attachment statement honest about recovered vs evicted/cold-reloaded transcripts."""
    if not statement or (not recovered_sids and not missing_sids):
        return statement
    missing_set = {sid for sid in missing_sids if sid not in recovered_sids}
    updated: list[str] = []
    annotated_missing: set[str] = set()
    for line in statement.splitlines():
        new_line = line
        for sid in recovered_sids:
            if f"source_id={sid}" in new_line and "之前那一轮已经看过，见当时的回答" in new_line:
                new_line = new_line.replace("之前那一轮已经看过，见当时的回答", _TRANSCRIPT_RECOVERED_NOTE)
        for sid in missing_set:
            if f"source_id={sid}" in new_line:
                replaced = False
                for marker in ("之前那一轮已经看过，见当时的回答", "已给出原图"):
                    if marker in new_line:
                        new_line = new_line.replace(marker, _TRANSCRIPT_EVICTED_NOTE)
                        replaced = True
                        break
                if replaced:
                    annotated_missing.add(sid)
        updated.append(new_line)
    leftover = [sid for sid in missing_sids if sid in missing_set and sid not in annotated_missing]
    if leftover:
        updated.append(f"（注意：附件 {', '.join(leftover)} 的{_TRANSCRIPT_EVICTED_NOTE}）")
    return "\n".join(updated)


def _evict_deleted_attachments(transcriber: Any, user_id: str, atts: dict[str, Attachment]) -> None:
    if not hasattr(transcriber, "evict_source"):
        return
    for sid, a in atts.items():
        if a.deleted:
            transcriber.evict_source(user_id, sid)


def _attach_historical_transcripts(
    p: Plan,
    placement: Placement,
    atts: dict[str, Attachment],
    user_id: str,
    reader: Any,
    transcriber: Any,
) -> Plan:
    """Preserve earlier turns' `<image_transcript>` DocParts on text-only follow-ups (without
    triggering any new vision API calls). When a transcript is missing from cache (e.g. cold
    restart / hot reload without shared cache / forget eviction), annotate the statement
    explicitly instead of silently dropping context."""

    _evict_deleted_attachments(transcriber, user_id, atts)
    candidates: list[tuple[str, str, int | None, str, str | None]] = []
    for turn_mid, ids in placement.turns:
        existing_parts = p.parts.get(turn_mid, ())
        for sid in ids:
            a = atts.get(sid)
            if a is None or a.deleted or a.source.status == "failed":
                continue
            if a.source.kind == "image":
                if any(getattr(part, "source_id", None) == sid for part in existing_parts):
                    continue
                candidates.append((turn_mid, sid, 1, a.source.title, a.source.sha256))
            else:
                figs = sorted(pg for pg, r in a.reads.items() if r.figure)
                for pg in figs:
                    candidates.append((turn_mid, sid, pg, a.source.title, None))
    if not candidates:
        return p

    def resolve_all() -> dict[str, Any]:
        resolved: dict[str, dict[str, Any]] = {}
        missing_sids: list[str] = []
        for idx, (_, sid, pg, _, src_sha) in enumerate(candidates):
            a = atts[sid]
            sha: str | None = None
            if a.source.kind == "image":
                try:
                    raw = reader.file(user_id, sid, sha256=src_sha)
                    sha = hashlib.sha256(raw).hexdigest()
                except AttachmentGone:
                    sha = src_sha or None
            tr = _lookup_historical(
                transcriber, user_id=user_id, sha256=sha, source_id=sid, page=pg,
            )
            if tr is not None:
                resolved[str(idx)] = tr.model_dump(mode="json")
            elif sid not in missing_sids:
                missing_sids.append(sid)
        return {"resolved": resolved, "missing_sids": missing_sids}

    outcome = durable.step("assistant.vision.history", resolve_all)
    new_parts = dict(p.parts)
    recovered_sids: set[str] = set()
    for idx, (turn_mid, sid, pg, title, _) in enumerate(candidates):
        raw_tr = outcome["resolved"].get(str(idx))
        if raw_tr is None:
            continue
        tr = ImageTranscript.model_validate(raw_tr)
        doc = DocPart(
            source_id=sid,
            title=title,
            text=format_transcript_block(tr, source_id=sid, title=title, page=pg),
        )
        new_parts[turn_mid] = (*new_parts.get(turn_mid, ()), doc)
        recovered_sids.add(sid)
    statement = _annotate_statement(
        p.statement, recovered_sids=recovered_sids, missing_sids=outcome["missing_sids"],
    )
    return replace(p, parts=new_parts, statement=statement)


def _attach(deps: TurnDeps, info: SessionInfo, msg: MessageIn, state: SessionState, mid: str,
            account: Account | None,
            *, frozen_route: _FrozenRoute | None = None) -> _Attached | None:
    """Plan the session's attachments for this turn (None: the session has none). The current
    message's own attachments must be usable now (AttachmentGone / AttachmentUnusable). Reads
    the materials outside any durable step: their content never enters a step's recorded output."""
    kept = state.turns[state.first_kept:]
    folded = [i for t in state.turns[:state.first_kept] for i in t.attachments]
    if not msg.attachments and not any(t.attachments for t in state.turns):
        return None
    if deps.attachments is None or deps.sees_images is None:
        raise RuntimeError("this assistant has no attachment reader / image routing wired")
    reader, sees = deps.attachments, deps.sees_images
    placement = place([(t.message_id, t.attachments, t.answer is not None) for t in kept],
                      (mid, msg.attachments), folded)
    ids = list(dict.fromkeys([*(i for _, g in placement.turns for i in g), *placement.folded]))
    atts = {a.source_id: a for a in reader.load(info.user_id, ids)}
    ensure_usable([atts[i] for i in dict.fromkeys(msg.attachments)])
    hist = history_tokens(state)
    # upload order and the recent one, over every user message of the session (folded too)
    ordered: Order = order([*((t.attachments, t.user_text) for t in state.turns),
                            (msg.attachments, msg.text)],
                           {i: a.source.title for i, a in atts.items() if not a.deleted})

    def planned(gw: Gateway, acct: Account | None, can_see: bool, where: Placement,
                *, route: _FrozenRoute | None = None) -> tuple[Plan, _FrozenRoute]:
        # the account's routed model & window; recorded, so a replay keeps the first run's budget
        if route is None:
            route = _freeze_route(gw, acct)
        built = plan(
            where,
            atts,
            sees=can_see,
            budget_tokens=budget(route.provider, hist, model=route.model,
                                 window_tokens=route.window_tokens),
            limit_tokens=limit(route.provider, hist, model=route.model,
                               window_tokens=route.window_tokens),
            user_id=info.user_id,
            reader=reader,
            render=render_pages,
            ordered=ordered,
        )
        return built, route

    main_route = frozen_route if frozen_route is not None else _freeze_route(deps.gateway, account)
    can_see = sees(account)
    main_frozen = replace(main_route, sees=can_see)
    p, _ = planned(deps.gateway, account, can_see, placement, route=main_frozen)
    transcriber = getattr(deps, "vision_transcriber", None)
    if not p.needs_eyes:
        if not can_see and transcriber is not None:
            p = _attach_historical_transcripts(
                p, placement, atts, info.user_id, reader, transcriber,
            )
        return _Attached(p, deps.gateway, account, atts, route=main_frozen)
    # Scheme A + V1: if the user explicitly configured a `vision` role, transcribe this turn's
    # images into fenced <image_transcript> data blocks and keep the main assistant model,
    # preserving 100% of multi-turn history and static prompt cache.
    can_transcribe = (
        durable.step("assistant.vision.available", lambda: bool(transcriber.available_for(info.user_id)))
        if transcriber is not None
        else False
    )
    if transcriber is not None and can_transcribe:

        _evict_deleted_attachments(transcriber, info.user_id, atts)
        p_vis, _ = planned(deps.gateway, account, True, placement, route=main_frozen)
        turn_parts = list(p_vis.parts.get(mid, ()))
        img_indices = [idx for idx, part in enumerate(turn_parts) if isinstance(part, ImagePart)]
        if img_indices:
            imgs = [turn_parts[idx] for idx in img_indices]
            raw_reader = getattr(reader, "_inner", reader)

            def _source_live(sid: str) -> bool:
                try:
                    loaded = raw_reader.load(info.user_id, [sid], content=False)
                except AttachmentGone:
                    return False
                return bool(loaded) and not loaded[0].deleted

            def _session_live() -> bool:
                raw_store = getattr(deps.store, "_inner", deps.store)
                try:
                    raw_store.info(info.session_id)
                except LookupError:
                    return False
                if deps.memory is not None and hasattr(deps.memory.store, "hidden"):
                    try:
                        if deps.memory.store.hidden(info.user_id).session(info.session_id):
                            return False
                    except Exception:  # noqa: BLE001
                        log.debug("could not check hidden state for session %s", info.session_id,
                                  exc_info=True)
                return True

            def _verify_imgs_live() -> None:
                if not _session_live():
                    for img in imgs:
                        if img.source_id and hasattr(transcriber, "evict_source"):
                            transcriber.evict_source(info.user_id, img.source_id)
                    raise Cancelled("session forgotten")
                for sid in dict.fromkeys(img.source_id for img in imgs if img.source_id):
                    if not _source_live(sid):
                        if hasattr(transcriber, "evict_source"):
                            transcriber.evict_source(info.user_id, sid)
                        raise AttachmentGone(f"attachment {sid} was deleted")

            transcripts: list[ImageTranscript] = []
            remaining = list(imgs)
            stalls = 0
            for _ in range(len(imgs) + 2):
                try:
                    if isinstance(transcriber, VisionTranscriber):
                        batch_out = transcriber.transcribe_images(
                            remaining,
                            user_question=msg.text,
                            user_id=info.user_id,
                            source_valid=_source_live,
                        )
                    else:
                        batch_out = transcriber.transcribe_images(
                            remaining,
                            user_question=msg.text,
                            user_id=info.user_id,
                        )
                except SourceInvalidatedError as exc:
                    raise AttachmentGone(f"attachment {exc.source_id} was deleted") from exc
                transcripts.extend(batch_out)
                if len(transcripts) >= len(imgs):
                    break
                # Mid-batch forget_generation / eviction boundary: re-verify session and every
                # attachment live before continuing with remaining images.
                _verify_imgs_live()
                remaining = imgs[len(transcripts):]
                if not batch_out:
                    stalls += 1
                    if stalls > 1:
                        raise AttachmentGone("attachment transcription invalidated")
                else:
                    stalls = 0
            if len(transcripts) < len(imgs):
                raise AttachmentGone("attachment transcription incomplete")
            # Final live check before delivering transcripts into the assistant prompt.
            _verify_imgs_live()
            for idx, img, tr_out in zip(img_indices, imgs, transcripts, strict=True):
                sid = img.source_id or "image"
                title = atts[sid].source.title if sid in atts else (img.name or "image")
                turn_parts[idx] = DocPart(
                    source_id=sid,
                    title=title,
                    text=format_transcript_block(tr_out, source_id=sid, title=title, page=img.page),
                )
        # Never leak raw ImageParts from earlier turns into a text-only assistant model, and
        # never trigger surprise paid vision calls for earlier turns: reuse cache/store if present.
        earlier_imgs: list[tuple[str, int, ImagePart]] = []
        for k, parts_seq in p_vis.parts.items():
            if k == mid:
                continue
            for idx, part in enumerate(parts_seq):
                if isinstance(part, ImagePart):
                    earlier_imgs.append((k, idx, part))
        earlier_resolved: dict[str, dict[str, Any]] = {}
        earlier_missing_sids: list[str] = []
        if earlier_imgs:
            def _resolve_earlier() -> dict[str, Any]:
                res: dict[str, dict[str, Any]] = {}
                miss: list[str] = []
                for e_idx, (_, _, part) in enumerate(earlier_imgs):
                    tr = _lookup_historical(
                        transcriber,
                        user_id=info.user_id,
                        sha256=part.sha256,
                        source_id=part.source_id,
                        page=part.page,
                    )
                    if tr is not None:
                        res[str(e_idx)] = tr.model_dump(mode="json")
                    elif part.source_id and part.source_id not in miss:
                        miss.append(part.source_id)
                return {"resolved": res, "missing_sids": miss}

            earlier_out = durable.step("assistant.vision.history", _resolve_earlier)
            earlier_resolved = earlier_out["resolved"]
            earlier_missing_sids = earlier_out["missing_sids"]

        earlier_map = {(k, idx): e_idx for e_idx, (k, idx, _) in enumerate(earlier_imgs)}
        new_parts: dict[str, tuple[Any, ...]] = {}
        for k, parts_seq in p_vis.parts.items():
            if k == mid:
                new_parts[k] = tuple(turn_parts)
                continue
            safe_parts: list[Any] = []
            for idx, part in enumerate(parts_seq):
                if not isinstance(part, ImagePart):
                    safe_parts.append(part)
                    continue
                raw_tr = earlier_resolved.get(str(earlier_map[(k, idx)]))
                if raw_tr is not None:
                    cached = ImageTranscript.model_validate(raw_tr)
                    sid = part.source_id or "image"
                    title = atts[sid].source.title if sid in atts else (part.name or "image")
                    safe_parts.append(DocPart(
                        source_id=sid,
                        title=title,
                        text=format_transcript_block(cached, source_id=sid, title=title, page=part.page),
                    ))
            new_parts[k] = tuple(safe_parts)
        statement = (
            _annotate_statement(
                p_vis.statement, recovered_sids=set(), missing_sids=earlier_missing_sids,
            )
            if earlier_missing_sids
            else p_vis.statement
        )
        p_done = replace(p_vis, parts=new_parts, statement=statement, needs_eyes=False)
        log.info("assistant turn %s/%s transcribed %d image(s) via explicit vision role",
                 info.session_id, mid, len(img_indices))
        return _Attached(p_done, deps.gateway, account, atts, route=main_frozen)
    raise NeedsVision("a picture in this turn needs a model that can see; no vision role configured")


def _reads(attached: _Attached, msg: MessageIn) -> dict[str, Any]:
    """How this message's own attachments were given to the model (assistant entry `reads`)."""
    return {i: attached.plan.reads[i].model_dump(mode="json")
            for i in dict.fromkeys(msg.attachments) if i in attached.plan.reads}


def _run_tool(tool: Tool, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return run_tool(tool, args, ctx, 12000)


def _translate(ev: object, args: dict[str, dict[str, Any]],
               names: StatusNames = NO_NAMES) -> list[AssistantEvent]:
    """A loop event as the client sees it (the tool rows, conversation/tool_rows.py): a read or
    network call is a row from its start (`tool_start`, labelled with what is being done) to its
    end (`tool_end`, labelled with what was done, its result titles and citable sources). Propose
    and action tools say what they do on the status line and then show their own card; whatever
    `after_tool` added (the proposal event) passes through. `args`: the started calls' arguments,
    by call id."""
    if isinstance(ev, ToolStarted | ToolFinished) and ev.name in HIDDEN_ROWS:
        return []                     # an internal step (load_skill, read_ref, offer)
    if isinstance(ev, ToolStarted):
        args[ev.call_id] = ev.args
        line = status_line(ev.name, ev.args, names)
        if ev.name in QUIET_ROWS:     # an action tool shown as a quiet row, like a read
            return [ToolStart(call_id=ev.call_id, name=ev.name, effect="read", summary="",
                              label=line)]
        if ev.effect not in ("read", "network"):
            return [StatusLine(text=line)]
        return [ToolStart(call_id=ev.call_id, name=ev.name, effect=ev.effect,
                          summary=_summary(ev.args), label=line)]
    if isinstance(ev, ToolFinished):
        if ev.effect not in ("read", "network") and ev.name not in QUIET_ROWS:
            return []
        r = ev.result
        row = done_row(ev.name, args.get(ev.call_id, {}), r, names)
        return [ToolEnd(call_id=ev.call_id, ok=r.error is None, sources=r.sources, label=row.label,
                        group=row.group, group_label=row.group_label, items=row.items[:20],
                        refs=row.refs)]
    return [ev]  # type: ignore[list-item]


def _summary(args: dict[str, Any]) -> str:
    value = args.get("query") or args.get("url") or ""
    return value if isinstance(value, str) else str(value)


def tool_summary(args: dict[str, Any], r: ToolResult) -> str:
    """The tool line's subject: what the tool says it read, else the query / url, else the one
    source it returned (the page read_page read)."""
    if r.summary:
        return r.summary
    if s := _summary(args):
        return s
    return r.sources[0].title if len(r.sources) == 1 else ""


@dataclass
class _TurnLog:
    """What the turn has logged and handed out so far: every way it ends (answered, paused,
    stopped, error, generator closed) reads it to write its closing entries."""
    deps: TurnDeps
    sid: str
    pos: _Pos
    live: LiveSource | None
    cite: TurnCitations
    mid: str | None = None
    logged: bool = False              # the user entry is in the log: observe on any exit
    answered: bool = False            # the assistant entry is in the log
    failed: bool = False              # the error path ran (its turn_error is attempted there)
    confirmed: bool = False           # the turn ran `confirm` (Done.confirmed)
    tools_done: int = 0
    pending: list[TextDelta] = field(default_factory=list)   # committed text not yet handed out
    # what record_evidence wrote this turn (ToolResult.observed)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    observed_logged: bool = False

    def put(self, type_: EntryType, payload: dict[str, Any]) -> None:
        self.deps.store.append(self.sid, self.deps.new_id("ent"), type_, payload,
                               self.deps.clock())

    def observed_entry(self, mid: str) -> Observed | None:
        """This turn's evidence as one `observed` entry (logged once), or None."""
        if self.observed_logged or not self.evidence:
            return None
        self.observed_logged = True
        first: dict[str, str] = {}
        last: dict[str, str] = {}
        for e in self.evidence:
            for c in e.get("changes", ()):
                first.setdefault(c["cell"], c["from_band"])
                last[c["cell"]] = c["to_band"]
        out = Observed(observations=sum(int(e.get("observations", 0)) for e in self.evidence),
                       changes=tuple(CellChange(cell=c, from_band=first[c], to_band=last[c])
                                     for c in first if first[c] != last[c]))
        try:
            self.put("observed", {"message_id": mid,
                                  **out.model_dump(mode="json", exclude={"type"})})
        except Exception:  # noqa: BLE001 - best-effort logging or attachment refresh  # the evidence is in K already; only the log line is missing
            log.warning("could not log the observation of %s/%s", self.sid, mid, exc_info=True)
        return out

    def observe(self, mid: str) -> Iterator[AssistantEvent]:
        out = self.observed_entry(mid)
        if out is not None:
            yield out

    def checked(self, text: str) -> str:
        """The text with its citations checked: a recorded step, so a replay keeps the result even
        if a material was deleted since."""
        return (durable.step("assistant.citations", lambda: self.cite(text))
                if needs_check(text) else text)

    def flush(self) -> Iterator[AssistantEvent]:
        while self.pending:
            yield self.pending.pop(0)

    def cut_text(self, partial: object, asked: bool) -> Iterator[AssistantEvent]:
        """A model call that did not finish: what it streamed stays the turn's text. `asked`: a
        model call of the turn was started."""
        pos = self.pos
        if isinstance(partial, str) and partial.strip():
            seg = (SEGMENT_SEP if pos.at else "") + without_open_mark(self.checked(partial))
            yield TextDelta(at=pos.at, text=seg)
            pos.parts.append(seg)
            pos.at += len(seg)
        elif asked and self.live is not None:
            yield TextDelta(at=pos.at, text="")      # drops live text nobody committed

    def failed_turn(self, exc: Exception, *, asked: bool
                    ) -> Iterator[AssistantEvent]:
        """The error path: mapped to an ErrorEv code, logged as `turn_error`, the last event."""
        err = _error(exc)
        self.failed = True
        pos = self.pos
        # text already handed out (or streamed live) stays: the rest of the committed text,
        # then what the failed call streamed, then the error marked interrupted
        yield from self.flush()
        yield from self.cut_text(getattr(exc, "partial_text", None), asked)
        if pos.at:
            err = err.model_copy(update={"interrupted": True})
        if self.logged and self.mid is not None:
            yield from self.observe(self.mid)                  # the question is still evidence
            try:
                self.put("turn_error", {"message_id": self.mid, "code": err.code,
                                        "detail": err.detail,
                                        **({"partial": "".join(pos.parts)} if pos.at else {})})
            except Exception:  # noqa: BLE001 - best-effort logging or attachment refresh
                log.exception("could not log turn_error for %s/%s", self.sid, self.mid)
        yield err

    def closed(self) -> None:
        """The client went away (gen.close()): nothing may be yielded here. The question is
        still evidence, and a turn that never answered is closed in the log as cancelled
        ("cancelled" is a session-log code only, never an ErrorEv)."""
        if self.logged and self.mid is not None:
            self.observed_entry(self.mid)
            if not self.answered and not self.failed:
                try:
                    self.put("turn_error", {"message_id": self.mid, "code": "cancelled",
                                            "detail": "client disconnected"})
                except Exception:  # noqa: BLE001 - best-effort logging or attachment refresh
                    log.warning("could not log cancelled turn for %s/%s", self.sid, self.mid,
                                exc_info=True)


def _drive(gen: Generator[object, None, LoopResult], t: _TurnLog, mid: str,
           effects: dict[str, str | None], pausing: frozenset[str], names: StatusNames
           ) -> Generator[AssistantEvent, None, LoopResult]:
    """The agent loop's events as the turn's: committed text first, a question as its card (the
    turn ends on it), the other tools' lines; a stop request before a tool ends the turn."""
    started: dict[str, dict[str, Any]] = {}
    while True:
        try:
            ev = next(gen)
        except StopIteration as stop:
            return stop.value
        yield from t.flush()    # a call's text comes before the tools it called
        if isinstance(ev, ToolStarted) and t.deps.store.stop_requested(t.sid, mid):
            raise Cancelled("stopped")
        t.tools_done += isinstance(ev, ToolFinished)
        if isinstance(ev, LoopResult):  # a resumed grid supplied its own final answer
            gen.close()
            return ev
        if isinstance(ev, Paused):    # the turn ends on this question (its card)
            tc = ev.call
            t.put("tool", {"message_id": mid, "call_id": tc.id, "name": tc.name,
                           "effect": effects.get(tc.name), "args": tc.args,
                           "ok": True,
                           "summary": str(ev.pause.payload.get("question", ""))[:200],
                           "content": "", "sources": [],
                           "ask": ev.pause.model_dump(mode="json")})
            yield AskEvent(call_id=tc.id, kind=ev.pause.kind,
                           payload=ev.pause.payload)
        elif not (isinstance(ev, ToolStarted | ToolFinished) and ev.name in pausing):
            events = _translate(ev, started, names)   # an ask is its card only
            yield from events
            # A stop can arrive while the generator is paused on a tool's start event.
            if (isinstance(ev, ToolStarted) and events
                    and t.deps.store.stop_requested(t.sid, mid)):
                raise Cancelled("stopped")


def _attachment_cards(deps: TurnDeps, user_id: str, msg: MessageIn,
                      attached: _Attached | None, acted: bool
                      ) -> tuple[tuple[AttachmentOut, ...], tuple[AttachmentOut, ...]]:
    """8. this message's attachments as cards, and (a turn that acted) the session's earlier ones
    with their current uses."""
    atts = {} if attached is None else attached.atts
    earlier: tuple[AttachmentOut, ...] = ()
    if attached is not None and acted:
        atts = _with_current_uses(deps, user_id, atts, list(atts))
        earlier = tuple(attachment_out(a) for i, a in atts.items()
                        if i not in msg.attachments)
    cards = () if attached is None else tuple(
        attachment_out(atts[i], attached.plan.reads.get(i))
        for i in msg.attachments)
    return cards, earlier
