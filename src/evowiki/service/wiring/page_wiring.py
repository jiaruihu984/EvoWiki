"""Page workflows and assistant action adapters."""

import logging
import os
import uuid
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from evowiki.actions.ledger import ActionLedger, ActionRefused, ActionRow
from evowiki.assistant.loop.prompts import PURPOSE as ASSISTANT_PURPOSE
from evowiki.assistant.tools.actions.common import Imported, ImportFailed, ImportRequest
from evowiki.bot.executors_assistant import register_assistant_executors
from evowiki.bot.executors_hand import HandEditExecutor
from evowiki.bot.executors_revise import PageReviseExecutor
from evowiki.bot.executors_write import BotWriteExecutor
from evowiki.bot.path_actions import PathEditExecutor
from evowiki.bot.practice import DeepPracticeWriter, PracticeDraft
from evowiki.bot.revise_schemas import revise_source_ids
from evowiki.llm.usage import Account
from evowiki.service.wiring.llm_wiring import (
    _sees,
)
from evowiki.service.wiring.store_wiring import (
    Services,
)
from evowiki.sources.add_source import AddRefused, NotOneInput, Unreadable, add_source
from evowiki.sources.importer import ImportDeps, LayoutParser
from evowiki.sources.parse import default_fetcher
from evowiki.sources.reader import PooledSourceReader
from evowiki.sources.uses import RunNotStarted, await_layout
from evowiki.sources.vision import NoVision, VisionReader
from evowiki.store import bot as bot_store
from evowiki.store import pinned
from evowiki.wikiapp import source_events
from evowiki.wikiapp.hand_edit import KIND as HAND_EDIT
from evowiki.wikiapp.llm import GatewayJsonLLM, require
from evowiki.wikiapp.reading import reanchor_readings
from evowiki.wikiapp.repo import PgRepo
from evowiki.wikiapp.revise import KIND as PAGE_REVISE
from evowiki.wikiapp.source_exam_flow import ExamDeps
from evowiki.wikiapp.source_freshness_flow import check_freshness

if TYPE_CHECKING:
    from evowiki.wikiapp.group_naming import NamingDeps
    from evowiki.wikiapp.page_flows import PageDeps
    from evowiki.wikiapp.source_match_flow import MatchDeps

log = logging.getLogger("evowiki.service")


def page_deps(svc: Services) -> "PageDeps":
    """What the page workflows need from the service (`page_flows.install`; recovery uses it too).
    The writing kit is fixed here, at launch; the gateway is read live."""
    from evowiki.wikiapp.page_flows import PageDeps
    from evowiki.wikiapp.source_match_flow import match_new_page

    return PageDeps(
        repo=PgRepo(svc.pool),
        gateway=lambda uid: require(svc.gateway, uid) if svc.gateway is not None else None,
        writing=svc.writing(), store=svc.runs.store, clock=svc.clock, new_id=svc.new_id,
        deep=svc.deep,
        on_write=svc.write_queue.after_write if svc.write_queue is not None else None,
        after=svc.write_queue.kick if svc.write_queue is not None else None,
        on_first_text=match_new_page if svc.durable is not None else None,
        sources=PooledSourceReader(svc.pool, svc.material_embedder), ledger=svc.actions)


def import_deps(svc: Services, *, local: "VisionReader | None" = None,
                claude: "VisionReader | None" = None,
                layout: "LayoutParser | None" = None) -> "ImportDeps":
    """What a source import needs from the service; the gateway is read live (None: no LLM,
    the toc falls back to page groups and summaries are skipped with a note). `local` / `claude`
    read pages from their images (None: NoVision; `build_services` passes the LayoutWorker and
    ClaudePages when they are configured); `layout` parses whole PDFs (None: no layout step). The assistant sees images when its turns are routed
    to Anthropic for that user. With a durable runtime a finished import starts the supplement
    match (`source_match_flow.start_match`) and the exam extraction (`source_exam_flow.start_exam`), each
    on its own (one failing to start never keeps the other from starting)."""
    from evowiki.wikiapp.source_exam_flow import (
        start_exam,  # workflow modules: read when the deps are built
    )
    from evowiki.wikiapp.source_match_flow import start_match

    def assistant_sees_images(uid: str) -> bool:
        gw = svc.gateway
        if gw is None:
            return False
        account = Account(user_id=uid, group="assistant") if gw.metered else None
        ref = gw.route_ref("generator", account, ASSISTANT_PURPOSE)
        return _sees(svc.models, ref, os.environ)

    def on_ready(uid: str, sid: str) -> None:
        # A full reparse can replace the outline without swap_reads or its list of changed ids.
        check_freshness(PgRepo(svc.pool), svc.pool, uid, sid, None, now=svc.clock(), new_id=svc.new_id)
        if svc.durable is None:
            return
        for name, hook in (("match", start_match), ("exam", start_exam)):
            try:
                hook(uid, sid)
            except Exception:      # both never raise; kept apart all the same
                log.exception("source %s/%s: the %s start after the import failed", uid, sid,
                              name)

    def on_text_changed(uid: str, sid: str, changed: list[str]) -> None:
        try:
            reanchor_readings(PgRepo(svc.pool), svc.pool, uid, sid, changed, now=svc.clock(),
                              new_id=svc.new_id)
        except Exception:
            log.exception("source %s/%s: reanchoring readings after OCR failed", uid, sid)
        check_freshness(PgRepo(svc.pool), svc.pool, uid, sid, changed, now=svc.clock(), new_id=svc.new_id)

    return ImportDeps(pool=svc.pool, embedder=svc.material_embedder, llm_for=_sources_llm(svc),
                      local=local or NoVision(), vision=claude or NoVision(),
                      assistant_sees_images=assistant_sees_images, clock=svc.clock,
                      new_id=lambda: uuid.uuid4().hex,
                      on_ready=on_ready,
                      on_text_changed=on_text_changed, layout=layout)


def _sources_llm(svc: Services) -> Callable[[str], Any]:
    """user_id -> the materials' JsonLLM over the live gateway (None: no LLM)."""

    def llm_for(uid: str):
        gw = svc.gateway
        return None if gw is None else GatewayJsonLLM(require(gw, uid), subject=f"sources:{uid}")
    return llm_for


def match_deps(svc: Services) -> "MatchDeps":
    """What the supplement match needs (`source_match_flow.install`); the gateway and the Bot's
    wake-up (`svc.bot_notify`, on once the Bot is registered) are read live."""
    from evowiki.wikiapp.source_match_flow import MatchDeps

    def notify(uid: str) -> None:
        if svc.bot_notify is not None:
            svc.bot_notify(uid)

    return MatchDeps(pool=svc.pool, repo=PgRepo(svc.pool), embedder=svc.material_embedder,
                     llm_for=_sources_llm(svc), clock=svc.clock, notify=notify)


def exam_deps(svc: Services, *, claude: "VisionReader | None" = None) -> "ExamDeps":
    """What the exam extraction needs (`source_exam_flow.install`); its own fast-tier JsonLLM field
    (an end-to-end backend scripts only it), the gateway read live. `claude`: the import's
    Claude page reader (None: NoVision), which re-reads pages whose items the model could not
    trust."""

    return ExamDeps(pool=svc.pool, repo=PgRepo(svc.pool), embedder=svc.material_embedder,
                    llm_for=_sources_llm(svc), clock=svc.clock, new_id=svc.new_id,
                    claude=claude or NoVision())


def naming_deps(svc: Services) -> "NamingDeps":
    """What the background group naming needs (`group_naming.install`); the gateway is read live
    (None: no LLM, a naming run logs the failure and the groups keep their fallback names)."""
    from evowiki.wikiapp.group_naming import NamingDeps

    return NamingDeps(
        repo=PgRepo(svc.pool),
        gateway=lambda uid: require(svc.gateway, uid) if svc.gateway is not None else None,
        clock=svc.clock, new_id=svc.new_id)


def _merged(svc: "Services", user_id: str, page_id: str) -> bool:
    """The page is the result of an executed merge (its undo is the merge's own)."""
    with pinned.wiki_connection(svc.pool) as conn:
        return bot_store.merge_making(conn, user_id, page_id) is not None


def register_page_actions(svc: Services, ledger: "ActionLedger") -> None:
    """The assistant's page / path / goal actions (`bot.executors_assistant`) and the Bot's page
    writes (`bot_write`). Body writes go to the user's write queue (`wikiapp.write_queue`: one page
    at a time, the user's own requests first); cancelling discards the page's live runs. A merge's
    originals go to the trash when its merged page is committed."""

    queue = svc.write_queue
    if queue is None:
        raise RuntimeError("register_page_actions needs Services.write_queue")

    def request_write(user_id: str, page_ids: list[str]) -> list[str]:
        return queue.request(user_id, page_ids)

    def cancel_writes(user_id: str, page_ids: list[str]) -> None:
        queue.cancel(user_id, page_ids)

    def forget_write(user_id: str, page_id: str) -> None:
        queue.forget(user_id, page_id)

    def gateway(uid):
        return require(svc.gateway, uid) if svc.gateway is not None else None

    practice = practice_writer(svc)
    executors = register_assistant_executors(
        ledger, PgRepo(svc.pool), svc.clock, svc.new_id,
        request_write=request_write, cancel_writes=cancel_writes, gateway=gateway,
        pool=svc.pool,
        practice=practice,
        source_runs=lambda: svc.sources,     # read at use: tests set their runner later
        bot_path=PathEditExecutor(PgRepo(svc.pool), svc.clock, svc.new_id))  # B5b, same kind
    write_exec = BotWriteExecutor(
        PgRepo(svc.pool), svc.clock, svc.new_id,
        lambda uid, picks: queue.write_batch(uid, picks), cancel_writes, forget_write,
        merged_by=lambda uid, pid: _merged(svc, uid, pid))
    ledger.register("bot_write", write_exec)
    ledger.register("user_write", write_exec)       # one page written for the learner: same undo
    register_revise(svc, ledger)
    merge = executors["page_merge"]

    def settle_merges(user_id: str, page_id: str) -> None:
        """The merged page was committed: its merge's originals go to the trash."""
        with svc.pool.connection() as conn:
            rows = bot_store.unsettled_merges(conn, user_id, page_id)
        for row in rows:
            merge.settle(user_id, row)
    queue.on_committed(settle_merges)


def register_revise(svc: Services, ledger: "ActionLedger") -> None:
    """`page_revise` (D): a whole-page draft from materials, swapped in when the
    learner confirms it; its interactives go to the deep tier's asset store (none without one: a
    draft with interactives is then refused)."""
    assets = svc.deep.assets if svc.deep is not None else None
    ledger.register(PAGE_REVISE, PageReviseExecutor(PgRepo(svc.pool), assets, svc.clock, svc.new_id))
    ledger.register(HAND_EDIT, HandEditExecutor(PgRepo(svc.pool), svc.clock, svc.new_id))


def assistant_import(svc: Services, user_id: str, req: "ImportRequest") -> "Imported":
    """The assistant's add_source: `sources.add_source` (stored, deduplicated by content, the use
    recorded, the `ImportJob` started), as the `/wiki/sources` upload does, with the guarded
    fetcher. A refusal is `ImportFailed` (a URL that cannot be read: `fetch=True`). The tool runs
    inside the turn's DBOS step, where no workflow can start: the import runs
    `durable.outside_dbos`."""
    from evowiki.agent import durable

    fields = {"url": req.url} if req.url else {"text": req.text or ""}
    fields.update({k: v for k, v in (("title", req.title), ("page_id", req.page_id),
                                      ("session_id", req.session_id)) if v})
    try:
        row, _created = durable.outside_dbos(
            lambda: add_source(svc.pool, svc.sources, user_id, fetcher=default_fetcher(),
                               upload=None, fields=fields, use=req.use, clock=svc.clock,
                               new_id=svc.new_id, source_added=source_events.source_added,
                               named_by="document"))
    except AddRefused as e:
        raise ImportFailed(str(e.detail), fetch=bool(req.url)
                           and isinstance(e, NotOneInput | Unreadable)) from e
    except RunNotStarted as e:
        raise ImportFailed(e.detail) from e
    return Imported(source_id=row.source_id, title=row.title, status=row.status, error=row.error)


def assistant_await_materials(svc: Services, layout: Any, user_id: str,
                              source_ids: "Sequence[str]", parse: bool,
                              say: "Callable[[str], None] | None") -> None:
    """new_goal's wait for its materials (`uses.await_layout`): no parse without a parser. The
    tool runs inside the turn's DBOS step, where no workflow can start."""
    from evowiki.agent import durable
    from evowiki.llm.deadline import RequestCancelled, cancel_requested

    def run() -> None:
        if cancel_requested():
            raise RequestCancelled("cancelled while waiting for materials")
        can_parse = False
        if parse and layout is not None:
            try:
                can_parse = bool(layout.available())
            except Exception:
                log.warning("layout parser availability check failed; using text layer",
                            exc_info=True)
                can_parse = False
                if say is not None:
                    say("版面解析服务暂时不可用，将先使用已有文本")
            else:
                if not can_parse and say is not None:
                    say("版面解析服务暂时不可用，将先使用已有文本")
        await_layout(svc.pool, svc.sources, user_id, source_ids, parse=can_parse, say=say)

    durable.outside_dbos(run)


def assistant_revise(svc: Services, user_id: str, page_id: str, source_ids: "Sequence[str]",
                     key: str) -> "tuple[ActionRow, str]":
    """The assistant's revise_page: `start_revise` with source "assistant" (raises as it does),
    `durable.outside_dbos` like `assistant_import` (the page run is a workflow)."""
    from evowiki.agent import durable
    from evowiki.service import deps

    ledger = svc.actions
    if ledger is None:
        raise LookupError("缺少操作记录，无法生成草稿")
    return durable.outside_dbos(lambda: deps.start_revise(
        ledger=ledger, repo=PgRepo(svc.pool), runs=svc.runs, deps=lambda: page_deps(svc),
        user_id=user_id, page_id=page_id, source_ids=source_ids, source="assistant", key=key,
        now=svc.clock(), origin="open"))


def restart_revise(svc: Services, user_id: str, row: "ActionRow") -> "ActionRow":
    """重试 on a materials draft that no longer fits its page (a whole-page swap is never
    re-anchored: it would overwrite what changed): the old draft is dropped (rejected while it
    waits) and a new one is written from the same materials against the page as it is now (a new
    `page_revise` row, being written). Raises as `start_revise`."""
    from evowiki.agent import durable
    from evowiki.service import deps

    ledger = svc.actions
    if ledger is None:
        raise LookupError("缺少操作记录，无法生成草稿")
    # A failed materials draft does not block a replacement. Keep its retry available if the
    # replacement cannot start (e.g. another draft is open); a ready draft must be dropped first.
    retry_failed = row.status == "proposed" and row.content.get("state") == "failed"
    if row.status == "proposed" and not retry_failed:
        ledger.reject(user_id, row.action_id, expected_hash=row.content_hash)
    page_id = str(row.content.get("page_id") or row.page_id or "")
    sid = row.content.get("session_id")
    illustration = row.content.get("illustration")
    if isinstance(illustration, dict):
        key = f"section-visual:{page_id}:{svc.new_id('rv')}"
        draft = deps.assistant_illustrate(svc, user_id, page_id, str(illustration["section_id"]),
                                     str(illustration["request"]), key)
        new, created = ledger.propose_unless(
            user_id, lambda conn: bot_store.open_page_revise(conn, user_id, page_id),
            kind="page_revise", scope="page_body", source=row.source, summary=row.summary,
            why=row.why, content={"page_id": page_id, "state": "ready", "confirm": True,
                                  **({"session_id": sid} if sid else {}),
                                  "source_ids": [], "illustration": illustration,
                                  "draft": draft.model_dump(mode="json")},
            key=key, page_id=page_id, page_version=draft.base_version, level="ask")
        if not created:
            raise ActionRefused("这一页已经有一份草稿，请先确认或取消")
    else:
        key = (f"redraft:{row.action_id}:{row.content_hash}" if retry_failed
               else f"revise:{page_id}:{svc.new_id('rv')}")
        new, _ = durable.outside_dbos(lambda: deps.start_revise(
            ledger=ledger, repo=PgRepo(svc.pool), runs=svc.runs, deps=lambda: page_deps(svc),
            user_id=user_id, page_id=page_id, source_ids=revise_source_ids(row), source=row.source,
            key=key, now=svc.clock(), origin="open"))
        if sid:
            ledger.set_content_keys(user_id, new.action_id, {"session_id": sid})
            new = ledger.get(user_id, new.action_id) or new
    if retry_failed:
        ledger.reject(user_id, row.action_id, expected_hash=row.content_hash)
    return new


def practice_writer(svc: Services) -> "DeepPracticeWriter | None":
    """`page_practice`'s writer over the deep tier's asset store, composing with the page writer's
    practice run (`svc.writing()`; on DBOS the page workflows' installed kit); None without the
    deep tier."""
    if svc.deep is None:
        return None
    return DeepPracticeWriter(PgRepo(svc.pool), svc.writing, svc.deep.assets, svc.clock,
                              svc.new_id, on_dbos=svc.durable is not None)


def assistant_practice(svc: Services, user_id: str, page_id: str, kind: str, covers: str,
                       key: str) -> "PracticeDraft":
    """The assistant's add_practice: the practice composed and render-checked now (the writer's
    practice run, keyed by the tool step's `key`), so the draft shows in the page before the
    learner decides. ActionRefused as `compose` raises it; without the deep tier there is no
    writer, so nothing is composed."""
    writer = practice_writer(svc)
    if writer is None:
        raise ActionRefused("添加练习的写作功能未接入")
    return writer.compose(user_id, page_id, kind, covers, key)


def assistant_illustrate(svc: Services, user_id: str, page_id: str, section_id: str,
                        request: str, key: str):
    from evowiki.bot.section_visual import VisualJob, compose
    return compose(VisualJob(user_id=user_id, page_id=page_id, section_id=section_id,
                             request=request, key=key, now=svc.clock()),
                   repo=PgRepo(svc.pool), writing=svc.writing(), on_dbos=svc.durable is not None,
                   new_id=svc.new_id)
