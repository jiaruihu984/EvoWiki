import { type App, TFile } from "obsidian";
import { describe, expect, it, vi } from "vitest";
import type { StreamTransport } from "../api/client";
import type { WikiHttp, WikiHttpRequest } from "./api";
import { FakeConn } from "./controller-test-kit";
import type { WikiNoteInput } from "./note";
import { renderWikiNote, WIKI_END } from "./note/format";
import { makeAssetFetcher, makeWikiController, type WikiWiringDeps } from "./wiring";
import type { PageOut } from "./schema";

const tfile = (path: string) => Object.assign(new TFile(), { path });

function makePage(pageId: string, title: string, body: string): PageOut {
  return {
    page_id: pageId, next_step: null, write: null, title, folder: "", parent_name: "", trashed: false,
    goal: "g", organized: true, source: null, profile: "", assumed: [],
    sections: [{
      id: "s1", heading: "公式", role: "explain", cue: "", body, keys: [],
      note_body: null, folded: false, fold_locked: false, foldable: false, pinned: false, changed: null, why: "",
      cells: [], lookups: [], citations: [], check: null, artifact_id: null, fingerprint: "fp1",
    }],
    diff: null, unresolved_conflicts: [], conflicts: [], budget_exceeded: false, collapsed: false,
    can_shelve: false, written_for: "", goal_notes: [], shelf_line: "", done: false, llm_calls: 0,
    writer: null, feedback: null, hand_edit: null, rewriting: false, source_changed: [], sources: [], page_version: "",
  };
}

describe("T03 #44 wiki note sync account boundary", () => {
  it("A->B: hand-edit read paused while switching to B sends zero hand-edits and writes zero notes into B's folder", async () => {
    const pageA = makePage("p1", "A的笔记", "原文。");
    const inputA: WikiNoteInput = {
      pageId: "p1", title: "A的笔记", goal: "g", diffText: null, collapsed: false,
      sections: [{ id: "s1", heading: "公式", role: "explain", cue: "", body: "原文。", folded: false }],
    };
    const editedNoteA = renderWikiNote(inputA).markdown.replace(`原文。\n${WIKI_END}`, `A手改的内容。\n${WIKI_END}`);

    const settings = { serverUrl: "http://srv:9", userId: "alice", notesFolder: "EvoWiki" };
    const requests: WikiHttpRequest[] = [];
    const http: WikiHttp = {
      request: (r) => {
        requests.push(r);
        if (r.method === "POST" && r.url.endsWith("/wiki/pages/p1/hand-edit")) {
          return Promise.resolve({ status: 200, text: JSON.stringify({ page: pageA }) });
        }
        return Promise.resolve({ status: 200, text: JSON.stringify(pageA) });
      },
    };
    const sse: StreamTransport = { stream: vi.fn(() => Promise.resolve()) } as unknown as StreamTransport;

    let releaseRead: ((text: string) => void) | null = null;
    const files: Record<string, string> = { "EvoWiki/A的笔记.md": editedNoteA };
    const app = {
      vault: {
        getMarkdownFiles: () => Object.keys(files).map(tfile),
        getAbstractFileByPath: (p: string) => (p in files ? tfile(p) : null),
        read: () => new Promise<string>((res) => { releaseRead = res; }),
        adapter: { exists: () => Promise.resolve(false), read: () => Promise.resolve("") },
      },
    } as unknown as App;

    const syncedCalls: { folder: string; pageId: string; title: string }[] = [];
    const syncWikiNote: WikiWiringDeps["syncWikiNote"] = vi.fn<WikiWiringDeps["syncWikiNote"]>((_app, folder, input) => {
      syncedCalls.push({ folder, pageId: input.pageId, title: input.title });
      return Promise.resolve("updated" as const);
    });

    const cA = makeWikiController({
      app, settings: () => settings, conn: new FakeConn(), http, sse, syncWikiNote,
      openExisting: () => true,
    }, false);

    // Trigger A's pageEditedElsewhere -> getPage -> enqueueSync -> pumpSync -> takeHandEdit -> paused on vault.read
    const pendingSync = cA.pageEditedElsewhere("p1");
    await vi.waitFor(() => expect(releaseRead).toBeTypeOf("function"));

    // Switch account A -> B (reinit disposes old controller and updates settings)
    settings.userId = "bob";
    settings.notesFolder = "EvoWiki (bob)";
    cA.dispose();

    // Release A's paused hand-edit read
    releaseRead!(editedNoteA);
    await pendingSync;

    expect(requests.filter((r) => r.url.includes("/hand-edit"))).toEqual([]);
    expect(requests.filter((r) => r.headers["X-EvoWiki-User"] === "bob")).toEqual([]);
    expect(syncedCalls).toEqual([]);
  });

  it("A->B->A: stale disposed A controller cannot write into A's folder after switching back to A", async () => {
    const pageA = makePage("p1", "旧A笔记", "旧原文。");
    const inputA: WikiNoteInput = {
      pageId: "p1", title: "旧A笔记", goal: "g", diffText: null, collapsed: false,
      sections: [{ id: "s1", heading: "公式", role: "explain", cue: "", body: "旧原文。", folded: false }],
    };
    const editedNoteA = renderWikiNote(inputA).markdown.replace(`旧原文。\n${WIKI_END}`, `旧A手改。\n${WIKI_END}`);

    const settings = { serverUrl: "http://srv:9", userId: "alice", notesFolder: "EvoWiki" };
    const requests: WikiHttpRequest[] = [];
    const http: WikiHttp = {
      request: (r) => {
        requests.push(r);
        if (r.url.endsWith("/hand-edit")) return Promise.resolve({ status: 200, text: JSON.stringify({ page: pageA }) });
        return Promise.resolve({ status: 200, text: JSON.stringify(pageA) });
      },
    };
    const sse: StreamTransport = { stream: vi.fn(() => Promise.resolve()) } as unknown as StreamTransport;

    let releaseRead: ((text: string) => void) | null = null;
    const files: Record<string, string> = { "EvoWiki/旧A笔记.md": editedNoteA };
    const app = {
      vault: {
        getMarkdownFiles: () => Object.keys(files).map(tfile),
        getAbstractFileByPath: (p: string) => (p in files ? tfile(p) : null),
        read: () => new Promise<string>((res) => { releaseRead = res; }),
        adapter: { exists: () => Promise.resolve(false), read: () => Promise.resolve("") },
      },
    } as unknown as App;

    const syncedCalls: { folder: string; pageId: string; title: string }[] = [];
    const syncWikiNote: WikiWiringDeps["syncWikiNote"] = vi.fn<WikiWiringDeps["syncWikiNote"]>((_app, folder, input) => {
      syncedCalls.push({ folder, pageId: input.pageId, title: input.title });
      return Promise.resolve("updated" as const);
    });

    const cA1 = makeWikiController({
      app, settings: () => settings, conn: new FakeConn(), http, sse, syncWikiNote,
      openExisting: () => true,
    }, false);

    const pendingSync = cA1.pageEditedElsewhere("p1");
    await vi.waitFor(() => expect(releaseRead).toBeTypeOf("function"));

    // Switch A -> B -> A
    settings.userId = "bob";
    settings.notesFolder = "EvoWiki (bob)";
    cA1.dispose();
    settings.userId = "alice";
    settings.notesFolder = "EvoWiki";

    releaseRead!(editedNoteA);
    await pendingSync;

    expect(requests.filter((r) => r.url.includes("/hand-edit"))).toEqual([]);
    expect(syncedCalls).toEqual([]);
  });

  it("WikiNoteInput carries accountId and accountGen to syncWikiNote, and A->B->A generation guard blocks stale sync", async () => {
    const pageA = makePage("p1", "A的笔记", "原文。");
    const settings = { serverUrl: "http://srv:9", userId: "alice", notesFolder: "EvoWiki" };
    let gen = 1;
    const http: WikiHttp = {
      request: () => Promise.resolve({ status: 200, text: JSON.stringify(pageA) }),
    };
    const sse: StreamTransport = { stream: vi.fn(() => Promise.resolve()) } as unknown as StreamTransport;
    const app = {
      vault: {
        getMarkdownFiles: () => [],
        getAbstractFileByPath: () => null,
        read: () => Promise.resolve(""),
        adapter: { exists: () => Promise.resolve(false), read: () => Promise.resolve("") },
      },
    } as unknown as App;

    const syncedInputs: WikiNoteInput[] = [];
    const syncWikiNote: WikiWiringDeps["syncWikiNote"] = vi.fn<WikiWiringDeps["syncWikiNote"]>((_app, _folder, input) => {
      syncedInputs.push(input);
      return Promise.resolve("created" as const);
    });

    const cA = makeWikiController({
      app, settings: () => settings, accountGen: () => gen, conn: new FakeConn(), http, sse, syncWikiNote,
      openExisting: () => true,
    }, false);
    await cA.pageEditedElsewhere("p1");
    expect(syncedInputs).toHaveLength(1);
    expect(syncedInputs[0]!.accountId).toBe(JSON.stringify(["http://srv:9", "alice"]));
    expect(syncedInputs[0]!.generation).toBe("acct:1");

    // Simulate A -> B -> A (same strings, bumped generation) without disposing cA yet:
    // generation guard alone still supersedes stale sync.
    gen = 3;
    const syncRes = await (cA as unknown as { core: { deps: { sync: { run(i: WikiNoteInput): Promise<string> } } } })
      .core.deps.sync.run(syncedInputs[0]!);
    expect(syncRes).toBe("superseded");
    expect(syncedInputs).toHaveLength(1);
  });

  it("makeAssetFetcher aborts mid-fetch across A->B and A->B->A without leaking headers, files, or inFlight promises", async () => {
    const settings = { serverUrl: "http://srv:9", userId: "alice", notesFolder: "EvoWiki" };
    let gen = 1;
    const requests: WikiHttpRequest[] = [];
    let releaseMetaA!: () => void;
    const http: WikiHttp = {
      request: (r) => {
        requests.push(r);
        if (r.url.endsWith("/meta") && r.headers["X-EvoWiki-User"] === "alice" && requests.length === 1) {
          return new Promise((res) => {
            releaseMetaA = () => res({ status: 200, text: JSON.stringify({ asset_id: "ia_1", sha256: "a".repeat(64), kind: "html" }) });
          });
        }
        return Promise.resolve({ status: 404, text: "{}" });
      },
    };
    const sse: StreamTransport = { stream: vi.fn(() => Promise.resolve()) } as unknown as StreamTransport;
    const created: string[] = [];
    const written: string[] = [];
    const app = {
      vault: {
        getAllLoadedFiles: () => [],
        getAbstractFileByPath: () => null,
        adapter: { exists: () => Promise.resolve(false) },
        create: (p: string) => { created.push(p); return Promise.resolve(); },
        createFolder: () => Promise.resolve(),
      },
    } as unknown as App;

    const fetcher = makeAssetFetcher({ app, settings: () => settings, accountGen: () => gen, http, sse }, (id) => written.push(id));
    const pA = fetcher.retrieve("ia_1", "html");
    await vi.waitFor(() => expect(releaseMetaA).toBeTypeOf("function"));

    // Switch A -> B -> A (generation bumped) while A's assetMeta is in flight
    settings.userId = "bob"; gen = 2;
    const pB = fetcher.retrieve("ia_1", "html");
    settings.userId = "alice"; gen = 3;
    releaseMetaA();

    expect(await pA).toBe("failed");
    await pB;
    // B did NOT join A's inFlight promise (sent its own request), and A sent zero assetHtml after scope changed
    expect(requests.filter((r) => r.url.endsWith("/html"))).toEqual([]);
    expect(created).toEqual([]);
    expect(written).toEqual([]);
  });
});
