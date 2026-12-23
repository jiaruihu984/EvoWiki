/**
 * Final-review fixes: a failed refresh GET after a successful write keeps the write's result line (Important 1);
 * 「写入库里」 for an organized page without a note (Important 2) and noteMissing in the note-sync area;
 * a stream transport that resolves normally after an abort counts as stopped (hardening).
 */
import { describe, expect, it, vi } from "vitest";
import { ApiError, OfflineError } from "../api/errors";
import type { StreamOpts } from "./api";
import { WIKI_COPY } from "./copy";
import { REFRESH_RETRY_MS } from "./controller/reads";
import { firstPage, flush, methods, setup, until, view, type Setup } from "./controller-test-kit";
import { FakeWikiApi } from "./fake";
import type { OrganizeEvent, PageOut } from "./schema";
import { type ResultNote } from "./state";
import { clearEwNotices, ewNotices } from "../../test/ew-notices";

const FAILED = new ApiError(500, "x");
const offline = (): OfflineError => new OfflineError();
const withSub = (n: ResultNote | null | undefined, sub: string): ResultNote => {
  if (!n) throw new Error("no main note");
  return { ...n, sub };
};
/** No note of the open page shows the offline (「…没有发送。」) text. */
function neverOffline(s: Setup): void {
  const v = view(s.c);
  const notes = [v.status, ...Object.values(v.sectionNotes), s.c.state.catalogNote, s.c.state.kNote];
  for (const n of notes) expect(n?.text).not.toBe(WIKI_COPY.offline);
}

describe("Important 1: a failed refresh GET keeps the write's result line", () => {
  it("a write says it is under way before its outline arrives (学点新的 offers no 重新生成 meanwhile)", async () => {
    const s = setup();
    const seen: { done: number; of: number; ended: boolean }[] = [];
    const off = s.c.onWriteProgress((p) => { seen.push({ done: p.done, of: p.of, ended: p.ended }); });
    await firstPage(s.c);
    off();
    expect(seen[0]).toEqual({ done: 0, of: 0, ended: false });
  });

  it("the foreground and reloaded note use the same server round and section counts and can stop that page", async () => {
    const s = setup();
    const write = { page_id: "p1", run_id: "r1", kind: "organize", state: "writing" as const, pass: 1, section: 2, of: 3, started_at: null, cost_usd: 0 };
    const snapshot = vi.spyOn(s.c, "writesSnapshot").mockReturnValue({ at: 1, writes: [write] });
    const ticks: number[] = [];
    const off = s.c.onWriteProgress((p) => {
      if (!p.ended) ticks.push(s.c.noteWriteProgress("p1")!.section!);
    });
    await firstPage(s.c);
    off();
    expect(ticks.length).toBeGreaterThan(0);
    expect([...new Set(ticks)]).toEqual([2]);
    expect(s.c.noteWriteProgress("p1")).toEqual({ pass: 1, section: 2, of: 3 });
    expect(s.c.writeRun("p1")).toBe("writing");
    snapshot.mockReturnValue({ at: 2, writes: [{ ...write, section: 3 }] });
    expect(s.c.noteWriteProgress("p1")?.section).toBe(3);
    snapshot.mockReturnValue({ at: 3, writes: [] });
    expect(s.c.noteWriteProgress("p1")).toBeUndefined();
    s.c.dispose();
  });

  it("每天最多: catalog GET offline → 已保存 stays, refreshOffline below it", async () => {
    const ref = setup();
    await firstPage(ref.c);
    await ref.c.setReviewPerDay(5);
    const s = setup();
    await firstPage(s.c);
    s.api.failNext("catalog", offline());
    await s.c.setReviewPerDay(5);
    expect(s.c.state.review.note).toEqual(withSub(ref.c.state.review.note, WIKI_COPY.refreshOffline));
    expect(s.c.state.busy).toBeNull();
    neverOffline(s);
  });

  it("a failed refresh (not offline) is tried once more in the background; when it answers, the refresh line goes", async () => {
    const ref = setup();
    await firstPage(ref.c);
    await ref.c.know("s3");
    const s = setup();
    await firstPage(s.c);
    s.api.failNext("openPage", FAILED);
    vi.useFakeTimers({ toFake: ["setTimeout"] });
    try {
      await s.c.know("s3");
      expect(view(s.c).sectionNotes.s3).toEqual(withSub(view(ref.c).sectionNotes.s3, WIKI_COPY.refreshFailed));
      await vi.advanceTimersByTimeAsync(REFRESH_RETRY_MS);
    } finally {
      vi.useRealTimers();
    }
    await until(() => view(s.c).sectionNotes.s3?.sub === undefined);
    expect(view(s.c).sectionNotes.s3).toEqual(view(ref.c).sectionNotes.s3);
  });

  it("declare: K re-GET fails → kNote keeps the declare line, refreshFailed below", async () => {
    const ref = setup();
    await ref.c.init();
    ref.c.setTab("k");
    await until(() => ref.c.state.k.kind === "ready");
    await ref.c.declareCell("c1.interpret", "know");
    const s = setup();
    await s.c.init();
    s.c.setTab("k");
    await until(() => s.c.state.k.kind === "ready");
    s.api.failNext("kGrid", FAILED);
    await s.c.declareCell("c1.interpret", "know");
    expect(s.c.state.kNote).toEqual(withSub(ref.c.state.kNote, WIKI_COPY.refreshFailed));
  });

  it("know: page GET fails → the section note stays with refreshFailed; status untouched", async () => {
    const ref = setup();
    await firstPage(ref.c);
    await ref.c.know("s3");
    const s = setup();
    await firstPage(s.c);
    const status = view(s.c).status;
    s.api.failNext("openPage", FAILED);
    await s.c.know("s3");
    expect(view(s.c).sectionNotes.s3).toEqual(withSub(view(ref.c).sectionNotes.s3, WIKI_COPY.refreshFailed));
    expect(view(s.c).status).toEqual(status);
    neverOffline(s);
  });

  it("know: catalog GET offline → refreshOffline on the section note; the catalog note is untouched", async () => {
    const ref = setup();
    await firstPage(ref.c);
    await ref.c.know("s3");
    const s = setup();
    await firstPage(s.c);
    const cat = s.c.state.catalogNote;
    s.api.failNext("catalog", offline());
    await s.c.know("s3");
    expect(view(s.c).sectionNotes.s3).toEqual(withSub(view(ref.c).sectionNotes.s3, WIKI_COPY.refreshOffline));
    expect(s.c.state.catalogNote).toEqual(cat);
    neverOffline(s);
  });

  it("done: page GET offline → the done line stays on the status line, refreshOffline below", async () => {
    const ref = setup();
    await firstPage(ref.c);
    await ref.c.done();
    const s = setup();
    await firstPage(s.c);
    s.api.failNext("openPage", offline());
    await s.c.done();
    expect(view(s.c).status).toEqual(withSub(view(ref.c).status, WIKI_COPY.refreshOffline));
    neverOffline(s);
  });

  it("reorganize done: page GET fails → organizeDone stays, refreshFailed below", async () => {
    const s = setup();
    await firstPage(s.c);
    s.api.failNext("openPage", FAILED);
    await s.c.organize();
    const st = view(s.c).status;
    expect(st?.text).toMatch(/^整页组织完成/);
    expect(st?.sub).toBe(WIKI_COPY.refreshFailed);
    expect(st?.tone).toBe("ok");
  });
});

/** sync.find never finds a note. */
function noNote(s: Setup): void {
  s.sync.find = (id: string) => { s.sync.finds.push(id); return Promise.resolve(null); };
}

describe("a page with no note in this vault: opening it writes the note, then opens it", () => {
  /** sync.find finds nothing until a sync.run wrote the note. */
  function lateNote(s: Setup): void {
    s.sync.find = (id: string) => { s.sync.finds.push(id); return Promise.resolve(s.sync.runs.some((r) => r.pageId === id) ? `Wiki/${id}.md` : null); };
  }

  it("one local sync of the page (no server request beyond the GET), then the note is opened", async () => {
    const s = setup();
    await firstPage(s.c);
    s.sync.runs.length = 0;
    lateNote(s);
    s.opened.length = 0;
    const calls = s.api.calls.length;
    await s.c.openWikiPage("p1");
    await flush();
    expect(s.sync.runs.map((r) => r.pageId)).toEqual(["p1"]);
    expect(s.opened).toEqual(["Wiki/p1.md"]);
    expect(view(s.c).noteSync).toEqual({ kind: "done", result: "created" });
    expect(s.api.calls.length).toBe(calls + 1);
  });

  it("a failed write says so in a notice; nothing is opened", async () => {
    const s = setup();
    await firstPage(s.c);
    noNote(s);
    s.opened.length = 0;
    s.sync.throwNext = true;
    await s.c.openWikiPage("p1");
    await flush();
    expect(view(s.c).noteSync).toEqual({ kind: "error" });
    expect(s.opened).toEqual([]);
    expect(s.notices).toContain(WIKI_COPY.noteSyncFailed);
  });

  it("nothing in demo", async () => {
    const d = setup({ demo: true });
    await firstPage(d.c);
    noNote(d);
    await d.c.openWikiPage("p1");
    expect(d.sync.runs).toEqual([]);
  });
});

describe("Task 7 hardening: a stream that resolves normally after abort is a stop", () => {
  it("organize: no error, page re-read", async () => {
    class Quiet extends FakeWikiApi {
      quiet = false;
      override organize(pageId: string, on: (e: OrganizeEvent) => void, o: StreamOpts = {}): Promise<void> {
        if (!this.quiet) return super.organize(pageId, on, o);
        this.calls.push({ method: "organize", args: [pageId] });
        return new Promise((r) => o.signal?.addEventListener("abort", () => r()));
      }
    }
    const api = new Quiet();
    const s = setup({ api });
    await firstPage(s.c);
    api.quiet = true;
    const p = s.c.organize();
    await until(() => s.c.state.busy?.abortable === true);
    await s.c.stop();
    await p;
    expect(view(s.c).status).toBeNull();
    expect(methods(api).slice(-3)).toEqual(["organize", "cancelRun", "openPage"]);
    expect(s.c.state.busy).toBeNull();
  });

});

describe("「停止」 cancels the page's run on the server; leaving the page does not", () => {
  class Held extends FakeWikiApi {
    held = false;
    cancelError: Error | null = null;
    override organize(pageId: string, on: (e: OrganizeEvent) => void, o: StreamOpts = {}): Promise<void> {
      if (!this.held) return super.organize(pageId, on, o);
      this.calls.push({ method: "organize", args: [pageId] });
      return new Promise((r) => o.signal?.addEventListener("abort", () => r()));
    }
    override cancelRun(pageId: string): Promise<void> {
      if (this.cancelError === null) return super.cancelRun(pageId);
      this.calls.push({ method: "cancelRun", args: [pageId] });
      return Promise.reject(this.cancelError);
    }
  }

  it("a cancel that fails keeps following the run and says why; one the server no longer has just stops", async () => {
    clearEwNotices();
    const api = new Held();
    const s = setup({ api });
    await firstPage(s.c);
    api.held = true;
    const p = s.c.organize();
    await until(() => s.c.state.busy?.abortable === true);
    api.cancelError = new ApiError(503, "请切换模型重试");
    await s.c.stop();
    expect(s.c.state.busy?.abortable).toBe(true);
    expect(methods(api).slice(-1)).toEqual(["cancelRun"]);
    expect(ewNotices()).toHaveLength(1);
    api.cancelError = new ApiError(404, "本页当前未在生成");
    await s.c.stop();
    await p;
    expect(methods(api).slice(-2)).toEqual(["cancelRun", "openPage"]);
    expect(s.c.state.busy).toBeNull();
  });

  it("停止 during a page's first write: the streamed file goes (the page holds nothing yet)", async () => {
    const s = setup({ delayMs: 15 });
    const p = firstPage(s.c);
    await until(() => s.sync.streamed.length > 0 && s.c.state.busy?.abortable === true);
    await s.c.stop();
    await p;
    for (let n = 0; n < 10; n++) await flush();
    expect(methods(s.api)).toContain("cancelRun");
    expect(s.sync.runs[s.sync.runs.length - 1]?.trashed).toBe(true);
  });

  it("停止 → the write reads stopped (writeRun); 重新写 writes the page again and clears it", async () => {
    const api = new Held();
    const s = setup({ api });
    await firstPage(s.c);
    api.held = true;
    const p = s.c.organize();
    await until(() => s.c.state.busy?.abortable === true);
    expect(s.c.writingPage()).toBe("p1");
    expect(s.c.writeRun("p1")).toBe("writing");
    expect(s.c.writeRun("p2")).toBeNull();
    await s.c.stop();
    await p;
    expect(s.c.writeRun("p1")).toBe("stopped");
    expect(s.c.state.stopped?.pageId).toBe("p1");
    api.held = false;
    const before = methods(api).filter((m) => m === "organize").length;
    await s.c.restart("p1");
    expect(methods(api).filter((m) => m === "organize").length).toBe(before + 1);
    expect(s.c.state.stopped).toBeNull();
    expect(s.c.writeRun("p1")).toBeNull();
  });

  it("停止 on a first write, then 重新写: the page is written as a new page again (its note opens)", async () => {
    const s = setup({ delayMs: 15 });
    const p = firstPage(s.c);
    await until(() => s.sync.streamed.length > 0 && s.c.state.busy?.abortable === true);
    const pid = s.c.writingPage()!;
    await s.c.stop();
    await p;
    expect(s.c.writeRun(pid)).toBe("stopped");
    await s.c.restart(pid);
    for (let n = 0; n < 10; n++) await flush();
    expect(s.c.writeRun(pid)).toBeNull();
    expect(s.c.state.page.kind === "open" && s.c.state.page.page.organized).toBe(true);
    expect(s.sync.runs[s.sync.runs.length - 1]?.trashed).not.toBe(true);
  });

  it("closing the view mid-write aborts the stream without cancelling the run", async () => {
    const api = new Held();
    const s = setup({ api });
    await firstPage(s.c);
    api.held = true;
    const p = s.c.organize();
    await until(() => s.c.state.busy?.abortable === true);
    s.c.dispose();
    await p;
    expect(methods(api)).not.toContain("cancelRun");
  });
});

describe("an existing note is re-rendered when its page is first viewed this session", () => {
  it("the first view syncs it once (an older renderer's text is rewritten); later views of the same page do not", async () => {
    const earlier = setup();
    await firstPage(earlier.c);                                   // the page and its note, written in an earlier session
    const s = setup({ api: earlier.api });
    s.sync.find = (id: string) => { s.sync.finds.push(id); return Promise.resolve(`Wiki/${id}.md`); };
    await s.c.openWikiPage("p1"); await flush();
    expect(s.sync.runs.map((r) => r.pageId)).toEqual(["p1"]);
    await s.c.openWikiPage("p1"); await flush();
    expect(s.sync.runs).toHaveLength(1);
  });
});

describe("a material deleted since re-syncs an existing note on open", () => {
  const src = { id: "s1", title: "讲义", current_title: "讲义", kind: "pdf" as const, origin: "EvoWiki/资料/讲义.pdf", deleted: false, page_offset: null };
  class WithSource extends FakeWikiApi {
    deleted = false;
    current = "讲义";
    override async openPage(pageId: string): Promise<PageOut> {
      return { ...(await super.openPage(pageId)), sources: [{ ...src, current_title: this.current, deleted: this.deleted }] };
    }
  }

  it("opening after the delete syncs the note once; a page without a note gets one", async () => {
    const api = new WithSource();
    const s = setup({ api });
    await firstPage(s.c);
    await s.c.openWikiPage("p1");
    const runs = s.sync.runs.length;
    await s.c.openWikiPage("p1");
    expect(s.sync.runs).toHaveLength(runs);                      // nothing deleted: plain viewing never syncs
    api.deleted = true;
    await s.c.openWikiPage("p1"); await flush();
    expect(s.sync.runs).toHaveLength(runs + 1);
    expect(s.sync.runs[runs]!.sources?.[0]?.deleted).toBe(true);
    await s.c.openWikiPage("p1"); await flush();
    expect(s.sync.runs).toHaveLength(runs + 1);                  // once per change
    noNote(s);
    api.current = "讲义（新）";                                    // another input, still a deleted material
    await s.c.openWikiPage("p1"); await flush();
    expect(s.sync.finds[s.sync.finds.length - 1]).toBe("p1");
    expect(s.sync.runs).toHaveLength(runs + 2);                  // no note in the vault: opening writes it
  });
});

describe("the wiki changed elsewhere (a chat goal, a background write, a merge settling, a path edit, 今天 shown)", () => {
  it("one GET /wiki/progress and one files pass (trashed pages go to the trash) for a burst; nothing before the pause", async () => {
    const s = setup();
    await s.c.init();
    const reads = s.api.progressReads;
    const files = vi.spyOn(s.c, "reconcileFiles");
    vi.useFakeTimers({ toFake: ["setTimeout"] });
    try {
      s.c.wikiChanged(); s.c.wikiChanged(); s.c.wikiChanged();
      expect(s.api.progressReads).toBe(reads);
      await vi.advanceTimersByTimeAsync(400);
    } finally {
      vi.useRealTimers();
    }
    await until(() => s.api.progressReads === reads + 1);
    await flush();
    expect(files).toHaveBeenCalledOnce();
    expect(s.api.progressReads).toBe(reads + 1);
  });
});

describe("page sync, ordering, stale file check, busy note write, reconnect", () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (error: Error) => void;
    const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
    return { promise, resolve, reject };
  }

  it("two checks answered concurrently on the same page — stale GET1 arriving after GET2 does NOT revert Q2 to unanswered", async () => {
    const s = setup();
    await firstPage(s.c);
    // Inject a second check section s6 into the page state & fake API
    const basePage = structuredClone(view(s.c).page);
    const s5 = basePage.sections.find((x) => x.id === "s5")!;
    const s6 = {
      ...structuredClone(s5),
      id: "s6",
      check: { ...structuredClone(s5.check!), stem: "第二题", answered: null, correct_index: null, correct: null, artifact_id: "art_000000000000000000000006" },
    };
    const twoCheckPage: PageOut = { ...basePage, sections: [...basePage.sections, s6] };
    vi.spyOn(s.api, "openPage").mockResolvedValueOnce(twoCheckPage);
    await s.c.openWikiPage("p1");
    expect(view(s.c).page.sections.find((x) => x.id === "s5")?.check?.answered).toBeNull();
    expect(view(s.c).page.sections.find((x) => x.id === "s6")?.check?.answered).toBeNull();

    // Stub answerCheck to succeed immediately for both s5 and s6
    vi.spyOn(s.api, "answerCheck").mockImplementation((_pid, sid, choice) => Promise.resolve({
      correct: choice === 1,
      correct_index: 1,
      misconception: null,
      answer_ref: `ref_${sid}`,
      band: { cell: "c1.interpret", from: "likely", to: "known" },
      change: { rewritten: [], inserted: [], moved: [], folded: [], unfolded: [], other_pages_stale: [], llm_calls: 0, unresolved_conflicts: [], conflicts: [], budget_exceeded: false },
    }));

    // Control openPage GET1 (from Q1, only s5 answered) and GET2 (from Q2, both s5 and s6 answered)
    const get1 = deferred<PageOut>();
    const get2 = deferred<PageOut>();
    const openReplies = [get1, get2];
    vi.spyOn(s.api, "openPage").mockImplementation(() => openReplies.shift()!.promise);

    const a1 = s.c.answerCheck("s5", 1);
    await until(() => openReplies.length === 1); // GET1 is now in flight
    const a2 = s.c.answerCheck("s6", 0);
    await until(() => openReplies.length === 0); // GET2 is now in flight

    const snapAfterQ1: PageOut = {
      ...structuredClone(twoCheckPage),
      sections: twoCheckPage.sections.map((x) => x.id === "s5" ? { ...x, check: { ...x.check!, answered: 1, correct_index: 1, correct: true } } : x),
    };
    const snapAfterQ2: PageOut = {
      ...structuredClone(twoCheckPage),
      sections: twoCheckPage.sections.map((x) => {
        if (x.id === "s5") return { ...x, check: { ...x.check!, answered: 1, correct_index: 1, correct: true } };
        if (x.id === "s6") return { ...x, check: { ...x.check!, answered: 0, correct_index: 1, correct: false } };
        return x;
      }),
    };

    // GET2 arrives FIRST, then stale GET1 arrives SECOND
    get2.resolve(snapAfterQ2);
    await a2;
    expect(view(s.c).page.sections.find((x) => x.id === "s5")?.check?.answered).toBe(1);
    expect(view(s.c).page.sections.find((x) => x.id === "s6")?.check?.answered).toBe(0);

    get1.resolve(snapAfterQ1);
    await a1;
    // Q2 MUST NOT be reverted to unanswered!
    expect(view(s.c).page.sections.find((x) => x.id === "s5")?.check?.answered).toBe(1);
    expect(view(s.c).page.sections.find((x) => x.id === "s6")?.check?.answered).toBe(0);
    s.c.dispose();
  });

  it("T09 #14 control: stale GET1 failing after GET2 succeeded does NOT attach spurious error note", async () => {
    const s = setup();
    await firstPage(s.c);
    const basePage = structuredClone(view(s.c).page);
    const s5 = basePage.sections.find((x) => x.id === "s5")!;
    const s6 = {
      ...structuredClone(s5),
      id: "s6",
      check: { ...structuredClone(s5.check!), stem: "第二题", answered: null, correct_index: null, correct: null, artifact_id: "art_000000000000000000000006" },
    };
    const twoCheckPage: PageOut = { ...basePage, sections: [...basePage.sections, s6] };
    vi.spyOn(s.api, "openPage").mockResolvedValueOnce(twoCheckPage);
    await s.c.openWikiPage("p1");

    vi.spyOn(s.api, "answerCheck").mockImplementation((_pid, sid, choice) => Promise.resolve({
      correct: choice === 1, correct_index: 1, misconception: null, answer_ref: `ref_${sid}`,
      band: { cell: "c1.interpret", from: "likely", to: "known" },
      change: { rewritten: [], inserted: [], moved: [], folded: [], unfolded: [], other_pages_stale: [], llm_calls: 0, unresolved_conflicts: [], conflicts: [], budget_exceeded: false },
    }));

    const get1 = deferred<PageOut>();
    const get2 = deferred<PageOut>();
    const openReplies = [get1, get2];
    vi.spyOn(s.api, "openPage").mockImplementation(() => openReplies.shift()!.promise);

    const a1 = s.c.answerCheck("s5", 1);
    await until(() => openReplies.length === 1);
    const a2 = s.c.answerCheck("s6", 0);
    await until(() => openReplies.length === 0);

    const snapAfterQ2: PageOut = {
      ...structuredClone(twoCheckPage),
      sections: twoCheckPage.sections.map((x) => {
        if (x.id === "s5") return { ...x, check: { ...x.check!, answered: 1, correct_index: 1, correct: true } };
        if (x.id === "s6") return { ...x, check: { ...x.check!, answered: 0, correct_index: 1, correct: false } };
        return x;
      }),
    };

    get2.resolve(snapAfterQ2);
    await a2;
    get1.reject(new ApiError(500, "stale error"));
    await a1;

    expect(view(s.c).page.sections.find((x) => x.id === "s6")?.check?.answered).toBe(0);
    expect(view(s.c).sectionNotes.s5).toBeUndefined();
    s.c.dispose();
  });

  it("T09 #15a: empty vault initial sync where one page fails -> retry backfills missing page while preserving already-synced/edited note", async () => {
    const s = setup();
    await firstPage(s.c);
    const page1 = await s.api.getPage("p1");
    const page2: PageOut = { ...structuredClone(page1), page_id: "p2", title: "第二页" };
    s.api.filesNow = [
      { page_id: "p1", title: "第一页", folder: "", parent_name: "", trashed: false, organized: true },
      { page_id: "p2", title: "第二页", folder: "", parent_name: "", trashed: false, organized: true },
    ];
    s.sync.pages = [];
    s.sync.runs.length = 0;
    vi.spyOn(console, "warn").mockImplementation(() => undefined);

    let failP2 = true;
    vi.spyOn(s.api, "getPage").mockImplementation((id) => {
      if (id === "p1") return Promise.resolve(page1);
      if (id === "p2" && failP2) return Promise.reject(new ApiError(503, "temp error"));
      return Promise.resolve(page2);
    });

    // First initial sync: p1 succeeds, p2 fails
    expect(await s.c.reconcileFiles()).toBe(false);
    expect(s.sync.runs.map((r) => r.pageId)).toEqual(["p1"]);

    // Vault now has p1 (and user may have edited p1)
    s.sync.pages = ["p1"];
    s.sync.runs.length = 0;
    failP2 = false;

    // Recovery/retry: p1 is only placed (placeOnly: true, body preserved), p2 is backfilled!
    expect(await s.c.reconcileFiles()).toBe(true);
    const p1Run = s.sync.runs.find((r) => r.pageId === "p1");
    const p2Run = s.sync.runs.find((r) => r.pageId === "p2");
    expect(p1Run?.placeOnly).toBe(true);
    expect(p2Run).toBeDefined();
    expect(p2Run?.placeOnly).toBeUndefined();
    s.c.dispose();
  });

  it("T09 #15b: empty vault initial sync where ALL pages fail -> retry backfills all pages (wroteAll does not block)", async () => {
    const s = setup();
    await firstPage(s.c);
    const page1 = await s.api.getPage("p1");
    const page2: PageOut = { ...structuredClone(page1), page_id: "p2", title: "第二页" };
    s.api.filesNow = [
      { page_id: "p1", title: "第一页", folder: "", parent_name: "", trashed: false, organized: true },
      { page_id: "p2", title: "第二页", folder: "", parent_name: "", trashed: false, organized: true },
    ];
    s.sync.pages = [];
    s.sync.runs.length = 0;
    vi.spyOn(console, "warn").mockImplementation(() => undefined);

    let failAll = true;
    vi.spyOn(s.api, "getPage").mockImplementation((id) => {
      if (failAll) return Promise.reject(new OfflineError());
      return Promise.resolve(id === "p1" ? page1 : page2);
    });

    expect(await s.c.reconcileFiles()).toBe(false);
    expect(s.sync.runs).toEqual([]);

    failAll = false;
    await s.c.retryConnection();
    expect(s.sync.runs.map((r) => r.pageId).sort()).toEqual(["p1", "p2"]);
    s.c.dispose();
  });

  it("switching from ungenerated page A to page B while A's file check is in flight does NOT pop up A's start page over B", async () => {
    const s = setup();
    await firstPage(s.c);
    const pageB = await s.api.getPage("p1");
    const pageA: PageOut = { ...structuredClone(pageB), page_id: "pA", title: "未生成A", organized: false, sections: [] };
    vi.spyOn(s.api, "openPage").mockImplementation((id) => Promise.resolve(id === "pA" ? pageA : pageB));

    const findA = deferred<string | null>();
    s.sync.find = (id: string) => {
      s.sync.finds.push(id);
      if (id === "pA") return findA.promise;
      return Promise.resolve(`Wiki/${id}.md`);
    };

    const openA = s.c.openWikiPage("pA");
    await until(() => s.sync.finds.includes("pA"));
    // Switch to page B before A's find resolves
    await s.c.openWikiPage("p1");
    expect(view(s.c).page.page_id).toBe("p1");

    // Now A's stale find resolves null (or anything)
    findA.resolve(null);
    await openA;

    expect(s.startPages).toEqual([]);
    expect(view(s.c).page.page_id).toBe("p1");
    s.c.dispose();
  });

  it("while writing page A, opening organized page B without a local file writes B's note and opens it", async () => {
    const s = setup();
    await firstPage(s.c);
    const pageA = await s.api.getPage("p1");
    const pageB: PageOut = { ...structuredClone(pageA), page_id: "pB", title: "服务端已有B", organized: true };
    vi.spyOn(s.api, "openPage").mockImplementation((id) => Promise.resolve(id === "pB" ? pageB : pageA));

    const orgGate = deferred<void>();
    s.api.organize = async (id, on) => {
      on({ event: "outline", data: { page_id: id, source: "organizer", profile: "", assumed: [], sections: pageA.sections.filter((x) => !x.check), dropped_checks: [] } });
      await orgGate.promise;
      on({ event: "done", data: { page_id: id, llm_calls: 0, cost_usd: 0, model: "fake", fallback: false, prefetched: false } });
    };

    // Start writing page A (busy is { what: "organize", abortable: true })
    const writingA = s.c.organize();
    await until(() => s.c.state.busy?.what === "organize" && s.c.state.writingPages.has("p1"));

    // Page B has no local file yet until sync.run writes it
    s.sync.runs.length = 0;
    s.opened.length = 0;
    s.sync.find = (id: string) => {
      s.sync.finds.push(id);
      return Promise.resolve(s.sync.runs.some((r) => r.pageId === id) ? `Wiki/${id}.md` : null);
    };

    await s.c.openWikiPage("pB");
    await flush();

    // B MUST have written its note and opened without being blocked by A's organize busy!
    expect(s.sync.runs.some((r) => r.pageId === "pB")).toBe(true);
    expect(s.opened).toContain("Wiki/pB.md");
    expect(s.c.state.busy?.what).toBe("organize");

    orgGate.resolve();
    await writingA;
    s.c.dispose();
  });

  it("first page GET fails offline -> retryConnection() recovers current page without closing/reopening", async () => {
    const s1 = setup();
    await firstPage(s1.c);
    // Fresh controller over same server where p1 hasn't been opened yet
    const s = setup({ api: s1.api });
    s.conn.emit("offline");
    s.api.failNext("openPage", offline());

    await s.c.followPage("p1");
    expect(s.c.state.page).toEqual({ kind: "error", pageId: "p1", message: WIKI_COPY.offline });

    // Reconnect and retryConnection() -> MUST recover current page without closing/reopening!
    s.conn.state = "online";
    await s.c.retryConnection();
    expect(s.c.state.page.kind).toBe("open");
    expect(view(s.c).page.page_id).toBe("p1");
    s1.c.dispose();
    s.c.dispose();
  });

  it("T09 #52 control: server connected (200) but page does not exist (404) -> retryConnection() does NOT retry endlessly", async () => {
    const s = setup();
    await s.c.init();
    const openSpy = vi.spyOn(s.api, "openPage").mockRejectedValue(new ApiError(404, "page not found"));

    await s.c.followPage("p_missing");
    expect(s.c.state.page.kind).toBe("error");
    expect(openSpy).toHaveBeenCalledTimes(1);

    // Calling retryConnection must NOT re-fetch a 404 page
    await s.c.retryConnection();
    await s.c.retryConnection();
    expect(openSpy).toHaveBeenCalledTimes(1);
    s.c.dispose();
  });

  it("failed auto-recovery stays retryable, and a subsequent 404 stops further auto-retries", async () => {
    const s1 = setup();
    await firstPage(s1.c);
    const s = setup({ api: s1.api });
    const openSpy = vi.spyOn(s.api, "openPage");
    openSpy.mockRejectedValueOnce(offline());
    await s.c.followPage("p1");
    expect(s.c.state.page).toEqual({ kind: "error", pageId: "p1", message: WIKI_COPY.offline });

    // First auto-recovery fails with 503 -> still retryable
    openSpy.mockRejectedValueOnce(FAILED);
    await s.c.retryConnection();
    expect(s.c.state.page.kind).toBe("error");
    expect(openSpy).toHaveBeenCalledTimes(2);

    // Second retry returns 404 -> permanent error, no further auto-retries
    openSpy.mockRejectedValueOnce(new ApiError(404, "gone"));
    await s.c.retryConnection();
    expect(s.c.state.page.kind).toBe("error");
    expect(openSpy).toHaveBeenCalledTimes(3);

    await s.c.retryConnection();
    expect(openSpy).toHaveBeenCalledTimes(3);
    s1.c.dispose();
    s.c.dispose();
  });
});
