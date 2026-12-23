/**
 * The organize stream and the new-page chain (a chat goal's page / path next / 开始生成 → organize → GETs, sync, open the note),
 * and the streamed-section helpers the section rewrite stream uses too.
 */
import { streamSections } from "../stream-outline";
import { WIKI_COPY } from "../copy";
import { ApiError } from "../../api/errors";
import { errorText, opLine } from "../format";
import type { WriteStage } from "../learn/page-progress";
import type { PageOut, SectionDeltaEvent, SectionOut, WriteEvent } from "../schema";
import type { PageView } from "../state";
import {
  type StreamEnd, type StreamOpen, type Seed, RETRY_ORGANIZE, isAbort, ok, bad, thrownNote, eventNote, emptyPage, without,
} from "./helpers";
import type { WikiCore } from "./core";
import type { Notes } from "./notes";
import type { Reads } from "./reads";

/** A view patch, applied to the open page view and to the stream's own copy alike. */
type Mirror = Pick<PageView, "page" | "streaming">;
type Patch = (v: Mirror) => Partial<Mirror>;

export class Streams {
  constructor(private readonly core: WikiCore, private readonly notes: Notes, private readonly reads: Reads) {}

  /**
   * section_done: the streamed cue / body (and heading, when the writer sent one) land in the section (a cached one gets
   * no marker). The same id may come again later (the writer revised it): the last one wins.
   */
  static land(sid: string, cached: boolean): Patch {
    return (v) => {
      const st = v.streaming[sid];
      const sections = v.page.sections.map((x) => (x.id !== sid ? x : {
        // the fingerprint named the text before this one: a note written from it would refuse his hand edit as a conflict
        ...x, ...(st ? { cue: st.cue, body: st.body, fingerprint: "", ...(st.heading !== null ? { heading: st.heading } : {}) } : {}),
        ...(cached ? { changed: "cached" as const } : {}),
      }));
      return { page: { ...v.page, sections }, streaming: without(v.streaming, sid) };
    };
  }

  /** section_delta: the section's live text (replaces any earlier delta of the same id: the last one wins). */
  static delta(d: SectionDeltaEvent): Patch {
    const { section_id: sid, cue, body, heading } = d;
    return (v) => ({ streaming: { ...v.streaming, [sid]: { cue, body, heading: heading ?? null } } });
  }

  /** section_added: a section the writer inserted goes in after `after` (null = page top; unknown = the end); a known id is replaced. */
  static add(sec: SectionOut, after: string | null): Patch {
    return (v) => {
      const rest = v.page.sections.filter((x) => x.id !== sec.id);
      const found = after === null ? 0 : rest.findIndex((x) => x.id === after) + 1;
      const i = after !== null && found === 0 ? rest.length : found;
      return { page: { ...v.page, sections: [...rest.slice(0, i), sec, ...rest.slice(i)] } };
    };
  }

  /**
   * While a stream runs: the note gets the page as written so far, through the usual sync queue (per page only the
   * latest waiting input is kept). `only` (organize): the sections written in this stream plus previously committed checks, in page order; null (a section rewrite): every section. With `open.pending` (a new
   * page) the first such write opens the note. The GET after `done` syncs the whole page as before.
   */
  syncStreamed(pageId: string, token: number, sofar: PageOut, only: ReadonlySet<string> | null, open: StreamOpen | null): void {
    const sync = this.core.deps.sync;
    // Not gated on the page token: a write keeps its note in step while the user reads (or starts) another page.
    if (sync === null || this.core.disposed || sofar.page_id !== pageId || !sofar.organized) return;
    const page = only === null ? sofar : { ...sofar, sections: sofar.sections.filter((x) => x.role === "check" ? !sofar.write?.draft : only.has(x.id)) };
    const input = { ...this.notes.noteInput(page), status: "writing" as const };
    const json = JSON.stringify(input);
    if (this.notes.lastSynced.get(pageId) === json) return;
    const written = this.notes.enqueueSync(sync, pageId, input, json, true);
    if (open === null || !open.pending || token !== this.core.pageToken) return;
    open.pending = false;
    void written.then(async () => { if (await this.notes.findAndOpen(pageId, token)) open.opened = true; });
  }

  /**
   * New page chain (a chat goal's page, POST path next, 开始生成): organize stream straight away, then GETs, sync, open
   * note.
   */
  async runCreate(pageId: string, draftTitle: string, goal: string, openNote = true, fresh = false): Promise<void> {
    const token = ++this.core.pageToken;
    const seed: Seed = (organized) => emptyPage(pageId, draftTitle || this.core.names.page(pageId) || WIKI_COPY.unnamedPage, goal, organized);
    this.core.set({ page: { kind: "loading", pageId } });
    this.core.beginWrite(pageId);
    const open: StreamOpen = { pending: openNote, opened: false };
    const end = await this.stream(pageId, token, seed, open, fresh);
    // openNote false (学点新的 stays in front, its page card fills): the note is not opened
    await this.afterStream(pageId, token, end, seed, openNote && !open.opened);
  }

  /**
   * Runs POST organize. Progress (planned / written) and the note's per-section sync follow the stream itself, whichever
   * page is open; only the open page view's patches land only while `token` is current.
   */
  async stream(pageId: string, token: number, seed: Seed, open: StreamOpen | null = null, fresh = false): Promise<StreamEnd> {
    const ac = new AbortController();
    this.core.aborts.set(pageId, ac);
    this.core.set({});            // the derived busy now says 「停止」 can end this write
    this.core.watcher?.kick();
    // (also tells the subscribers that this page's write can now be stopped)
    const stopped = this.core.state.stopped;
    this.core.set({ stopped: stopped?.pageId === pageId ? null : stopped });
    this.notes.streaming.add(pageId);
    this.notes.foregroundResult.delete(pageId);
    this.notes.dropBackgroundSync(pageId);
    let end = null as StreamEnd | null;
    const live = (): boolean => !this.core.disposed && token === this.core.pageToken;
    /** Sections written in this stream (the note shows these while it runs). */
    const written = new Set<string>();
    let planned = new Set<string>();
    const completed = (): number => [...planned].filter((id) => written.has(id)).length;
    let stage: WriteStage | null = null, attempt: number | null = null;
    /** The page as this stream wrote it so far (the open view is a copy of it only while `live`). */
    const initial = seed(false);
    const isFirstWrite = !initial.organized || initial.write?.draft === true;
    let mine: Mirror | null = null;
    const apply = (f: Patch): void => {
      if (mine !== null) mine = { ...mine, ...f(mine) };
      if (live()) this.core.patchView(pageId, f);
    };
    const emit = (ended: boolean, okEnd: boolean, of = planned.size): void => {
      this.core.emitWriteProgress({ pageId, done: completed(), of, ended, ok: okEnd, stage: ended ? null : stage, attempt });
    };
    // writing from its first moment (planning can take minutes): no view offers 重新生成 for it meanwhile
    emit(false, false, 0);
    const on = (e: WriteEvent): void => {
      if (end !== null) return;
      switch (e.event) {
        case "planning":
          this.core.watcher?.kick();
          stage = "outline"; attempt = null;
          emit(false, false);
          return;
        case "stage":
          // C7: what the write is doing now (also 上游繁忙 · 第 N 次重试); a plain stage clears an earlier retry
          stage = e.data.stage; attempt = e.data.attempt ?? null;
          emit(false, false);
          return;
        case "outline": {
          const { sections, profile, assumed, source } = e.data;
          planned = new Set(sections.filter((s) => s.role !== "check").map((s) => s.id));
          written.clear();
          stage = "section_delta"; attempt = null;
          emit(false, false);
          const shown = this.core.state.page;
          const base = mine?.page ?? (live() && shown.kind === "open" && shown.page.page_id === pageId ? shown.page : seed(true));
          const outline = (page: PageOut): PageOut => ({
            ...page, organized: true, sections: streamSections(page, sections, isFirstWrite), profile, assumed, source,
            write: isFirstWrite ? { state: "writing", draft: true, failure: null, progress: null } : page.write,
          });
          mine = { page: outline(base), streaming: {} };
          if (!live()) return;
          this.core.patchView(pageId, (v) => ({
            page: outline(v.page),
            streaming: {}, status: ok(WIKI_COPY.writing), streamWriter: null,
          }), () => seed(true));
          const s = this.core.state.page;
          // The view's title may still be the draft-title seed: it only fills a gap in the name book.
          if (s.kind === "open") this.core.names.addPage(s.page, false);
          return;
        }
        case "writer": {
          if (!live()) return;
          const { fallback, reason } = e.data;
          this.core.patchView(pageId, () => ({ streamWriter: { fallback, reason } }));
          return;
        }
        case "section_added":
          apply(Streams.add(e.data.section, e.data.after));
          return;
        case "section_delta":
          apply(Streams.delta(e.data));
          return;
        case "section_done": {
          apply(Streams.land(e.data.section_id, e.data.cached));
          written.add(e.data.section_id);
          emit(false, false);
          if (mine !== null) this.syncStreamed(pageId, token, mine.page, written, open);
          return;
        }
        case "done": {
          end = { kind: "done" };
          if (live()) {
            const line = opLine({ message: WIKI_COPY.organizeDone, llmCalls: e.data.llm_calls, changed: 0 }, false);
            this.core.patchView(pageId, () => ({ status: ok(line), streaming: {} }));
          }
          return;
        }
        case "error": {
          const d = e.data;
          end = { kind: "failed", note: eventNote(d, RETRY_ORGANIZE), failure: d.code };
          return;
        }
      }
    };
    try {
      await this.core.call(() => this.core.deps.api.organize(pageId, on, { signal: ac.signal, ...(fresh ? { fresh } : {}) }));
    } catch (e) {
      if (end === null) end = isAbort(e) || ac.signal.aborted ? { kind: "aborted" }
        : { kind: "failed", note: thrownNote(e), failure: e instanceof ApiError ? (e.code ?? (e.status === 503 ? "llm_unavailable" : null)) : null };
    } finally {
      if (this.core.aborts.get(pageId) === ac) { this.core.aborts.delete(pageId); this.core.set({}); }
      this.notes.streaming.delete(pageId);
    }
    // A transport that resolves normally after 「停止」 is a stop too, not a failure.
    if (end === null && ac.signal.aborted) end = { kind: "aborted" };
    emit(true, end?.kind === "done");
    // A 2xx stream that ended without done / error is a failure too.
    this.notes.foregroundResult.set(pageId, end?.kind === "done");
    return end ?? { kind: "failed", note: { ...bad(WIKI_COPY.failed), retry: RETRY_ORGANIZE }, failure: null };
  }

  /** P5 after an organize stream: done → GET page (same page) + catalog (+ K), sync, maybe open the note. */
  async afterStream(pageId: string, token: number, end: StreamEnd, seed: Seed, openNote: boolean): Promise<void> {
    if (this.core.disposed) return;
    const live = token === this.core.pageToken;
    // The stream is over: 「停止」 can no longer do anything during the follow-up GETs.
    if (end.kind === "failed") {
      const p = this.core.state.page;
      const initial = seed(false);
      let page = !initial.organized && p.kind === "open" && p.page.page_id === pageId ? p.page : initial;
      // A failed rewrite leaves the previous finished body intact. A disconnected stream
      // can still have a live server run. Read both from its read-only snapshot.
      try { page = await this.core.call(() => this.core.deps.api.getPage(pageId)); }
      catch (e) { if (!this.core.disposed) this.core.deps.notice?.(errorText(e)); }
      if (this.core.disposed) return;
      page = { ...page, write: page.write ?? { state: "failed", failure: end.failure, progress: null, draft: !initial.organized } };
      if (token === this.core.pageToken) {
        this.notes.land(page, false);
        this.core.patchView(pageId, () => ({ status: end.note, streaming: {} }));
      }
      await this.notes.syncLanded(page, true);
      this.core.endWrite(pageId);
      if (openNote) await this.notes.findAndOpen(pageId, token);
      await this.reads.loadProgress();
      this.core.watcher?.kick();
      return;
    }
    if (end.kind === "aborted") {
      if (live) {
        this.core.patchView(pageId, () => ({ status: null, streaming: {} }));
        const page = await this.reads.getAndLand(pageId, token, false);
        this.core.endWrite(pageId);
        // A stopped attempt keeps its note and recovery controls, including before the first section.
        if (page !== null && (page.organized || page.write)) await this.notes.syncLanded(page, page.diff !== null || page.llm_calls > 0);
        else if (this.notes.streamedNotes.has(pageId)) void this.notes.pageEditedElsewhere(pageId);
      } else {
        this.core.endWrite(pageId);
        if (this.notes.streamedNotes.has(pageId)) void this.notes.pageEditedElsewhere(pageId);
      }
      return;
    }
    // done
    if (!live) this.notes.pendingSync.add(pageId); // the user switched away: sync when the page next lands
    const fail = this.core.refreshFail({ kind: "page", pageId, spot: { kind: "status" } });
    const page = live ? await this.reads.getAndLand(pageId, token, false, fail) : null;
    await this.reads.loadCatalog(fail);
    await this.reads.loadK(this.core.state.k.kind === "idle" ? null : fail);   // today's star map reads K
    this.core.endWrite(pageId);
    // Opened or left while it wrote: the note holds the streamed copy, whose fingerprints are from before the text, and a
    // hand edit would be refused as a conflict with nothing. It is brought to the page now.
    if (page === null) { if (!live) await this.notes.pageEditedElsewhere(pageId); return; }
    await this.notes.syncLanded(page, true);
    if (openNote && token === this.core.pageToken && !this.core.disposed) await this.notes.findAndOpen(pageId, token);
  }
}
