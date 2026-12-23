/** unit tests: CardActions.insertVisual hand-edit sync, page/section version forwarding, account generation (A→B→A), session/card staleness, rapid page switch, double-click deduplication, and offline/locked-page recovery. */
import { describe, expect, it, vi } from "vitest";
import { ApiError, OfflineError, apiErrorOf } from "../../api/errors";
import { AssistantController } from "./index";
import { CardActions } from "./cards";
import type { ControllerContext } from "./context";
import type { AssistantApi } from "../client";
import { ASSISTANT_COPY } from "../copy";
import { FakeAssistantApi } from "../fake-api";
import { recordStore, type ActiveNote, type Identity } from "../session-store";
import { applyEvent, newTurn, type VisualCardState } from "../turn";
import type { VisualInsertIn, VisualInsertOut } from "../types";
import { firstPage, setup as setupWiki } from "../../wiki/controller-test-kit";
import type { PageOut } from "../../wiki/schema";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const SAMPLE_BLOCK = {
  type: "evoui",
  title: "示例图",
  question: "看变化",
  state: { x: 1 },
  derived: {},
  body: { kind: "box", children: [{ kind: "text", text: "{x}" }] },
  fallback: "回退说明",
};

const ALICE: Identity = { server: "http://srv", user: "alice" };
const BOB: Identity = { server: "http://srv", user: "bob" };
const PAGE_A: ActiveNote = { kind: "page", pageId: "p1", title: "页面 A" };
const PAGE_B: ActiveNote = { kind: "page", pageId: "p2", title: "页面 B" };

function makeVisualCard(over: Partial<VisualCardState> = {}): VisualCardState {
  return {
    visualId: "vis_1",
    title: "示例图",
    block: SAMPLE_BLOCK,
    fallback: "回退说明",
    pageId: "p1",
    sectionId: "sec_1",
    status: "idle",
    note: "",
    actionId: "",
    ...over,
  };
}

function makeControllerRig(opts: {
  handEditFirst?: (pageId: string) => Promise<boolean>;
  pageVersions?: (pageId: string, sectionId: string | null) => Promise<{ pageVersion?: string | null; sectionVersion?: string | null } | null>;
  insertVisual?: (body: VisualInsertIn) => Promise<VisualInsertOut>;
  accountGen?: () => number;
} = {}) {
  let id: Identity = ALICE;
  const insertCalls: VisualInsertIn[] = [];
  const api: AssistantApi = Object.assign(new FakeAssistantApi(), {
    insertVisual: vi.fn(async (body: VisualInsertIn) => {
      insertCalls.push(body);
      if (opts.insertVisual) return opts.insertVisual(body);
      return {
        page_id: body.page_id,
        section_id: body.section_id ?? "sec_1",
        block_id: "blk_1",
        asset_id: "ast_1",
        action_id: "act_1",
        can_undo: true,
      };
    }),
  });
  const mem: Record<string, string> = {};
  const pageEdited = vi.fn();
  const ledgerChanged = vi.fn();
  const handEditFirst = vi.fn(opts.handEditFirst ?? (() => Promise.resolve(true)));
  const pageVersions = opts.pageVersions ? vi.fn(opts.pageVersions) : undefined;
  let seq = 0;
  const ctl = new AssistantController({
    api,
    store: recordStore(() => mem, () => Promise.resolve()),
    identity: () => id,
    newId: () => `id_${++seq}`,
    pageEdited,
    ledgerChanged,
    handEditFirst,
    ...(pageVersions ? { pageVersions } : {}),
    ...(opts.accountGen ? { accountGen: opts.accountGen } : {}),
  });
  ctl.show(PAGE_A);
  const conv = ctl.state.conv!;
  conv.sessionId = "ses_1";
  const turn = newTurn("t1", "画图", null);
  applyEvent(turn, {
    type: "visual",
    visual_id: "vis_1",
    title: "示例图",
    block: SAMPLE_BLOCK,
    fallback: "回退说明",
    page_id: "p1",
    section_id: "sec_1",
  });
  applyEvent(turn, {
    type: "done",
    message_id: "m1",
    tool_calls: 1,
    llm_calls: 1,
    cost_usd: null,
    attachments: [],
    session_attachments: [],
    stopped: false,
    confirmed: false,
  });
  conv.turns.push(turn);
  const card = turn.visuals[0]!;
  return {
    ctl,
    api,
    conv,
    turn,
    card,
    insertCalls,
    pageEdited,
    ledgerChanged,
    handEditFirst,
    pageVersions,
    setIdentity: (next: Identity) => { id = next; ctl.identityChanged(); },
    setRawIdentity: (next: Identity) => { id = next; },
  };
}

describe("P0-06 CardActions.insertVisual guards", () => {
  it("blocks insertion on dirty page when handEditFirst returns false and allows retry once resolved", async () => {
    let allow = false;
    const rig = makeControllerRig({ handEditFirst: () => Promise.resolve(allow) });

    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.handEditFirst).toHaveBeenCalledWith("p1");
    expect(rig.insertCalls).toHaveLength(0);
    expect(rig.card.status).toBe("error");
    expect(rig.card.note).toBe(ASSISTANT_COPY.proposalHandBlocked);
    expect(rig.pageEdited).not.toHaveBeenCalled();
    expect(rig.ledgerChanged).not.toHaveBeenCalled();

    // User resolves hand edit and clicks again -> recovers and succeeds
    allow = true;
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(1);
    expect(rig.card.status).toBe("inserted");
    expect(rig.pageEdited).toHaveBeenCalledWith("p1", ["sec_1"]);
    expect(rig.ledgerChanged).toHaveBeenCalledTimes(1);
  });

  it("recovers cleanly when handEditFirst throws without calling api.insertVisual", async () => {
    let fail = true;
    const rig = makeControllerRig({
      handEditFirst: () => {
        if (fail) return Promise.reject(new OfflineError());
        return Promise.resolve(true);
      },
    });

    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(0);
    expect(rig.card.status).toBe("error");
    expect(rig.card.note).not.toBe("");

    fail = false;
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(1);
    expect(rig.card.status).toBe("inserted");
  });

  it("forwards synchronized expected_page_version and expected_section_version after handEditFirst", async () => {
    const order: string[] = [];
    const rig = makeControllerRig({
      handEditFirst: (pid) => {
        order.push(`handEdit:${pid}`);
        return Promise.resolve(true);
      },
      pageVersions: (pid, sid) => {
        order.push(`versions:${pid}:${sid}`);
        return Promise.resolve({ pageVersion: "pv_sync_42", sectionVersion: "sv_sync_7" });
      },
      insertVisual: (body) => {
        order.push(`insert:${body.page_id}`);
        return Promise.resolve({
          page_id: body.page_id,
          section_id: body.section_id ?? "sec_1",
          block_id: "b1",
          asset_id: "a1",
          action_id: "act_42",
          can_undo: true,
        });
      },
    });

    await rig.ctl.insertVisual("t1", "vis_1");
    expect(order).toEqual(["handEdit:p1", "versions:p1:sec_1", "insert:p1"]);
    expect(rig.insertCalls).toEqual([
      expect.objectContaining({
        page_id: "p1",
        section_id: "sec_1",
        expected_page_version: "pv_sync_42",
        expected_section_version: "sv_sync_7",
      }),
    ]);
    expect(rig.card.status).toBe("inserted");
  });

  it("falls back to card.pageVersion / card.sectionVersion when pageVersions dep is absent and omits empty strings", async () => {
    const rig = makeControllerRig();
    rig.card.pageVersion = "pv_card";
    rig.card.sectionVersion = "";

    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls[0]).toMatchObject({
      page_id: "p1",
      expected_page_version: "pv_card",
    });
    expect("expected_section_version" in rig.insertCalls[0]!).toBe(false);
  });

  it("deduplicates double-clicks while handEditFirst or api.insertVisual is in flight, and ignores clicks after inserted", async () => {
    const handGate = deferred<boolean>();
    const insertGate = deferred<VisualInsertOut>();
    const rig = makeControllerRig({
      handEditFirst: () => handGate.promise,
      insertVisual: () => insertGate.promise,
    });

    const first = rig.ctl.insertVisual("t1", "vis_1");
    const second = rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.handEditFirst).toHaveBeenCalledTimes(1);

    handGate.resolve(true);
    await vi.waitFor(() => expect(rig.insertCalls).toHaveLength(1));

    // Another double-click while api.insertVisual is in flight
    const third = rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.handEditFirst).toHaveBeenCalledTimes(1);
    expect(rig.insertCalls).toHaveLength(1);

    insertGate.resolve({
      page_id: "p1",
      section_id: "sec_1",
      block_id: "b1",
      asset_id: "a1",
      action_id: "act_1",
      can_undo: true,
    });
    await Promise.all([first, second, third]);
    expect(rig.card.status).toBe("inserted");

    // Clicking again after inserted is a no-op
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.handEditFirst).toHaveBeenCalledTimes(1);
    expect(rig.insertCalls).toHaveLength(1);
  });

  it("ignores a late response after A→B→A account switch and lets the returned account retry cleanly", async () => {
    const firstInsert = deferred<VisualInsertOut>();
    const secondInsert = deferred<VisualInsertOut>();
    let callNum = 0;
    const rig = makeControllerRig({
      insertVisual: () => (++callNum === 1 ? firstInsert.promise : secondInsert.promise),
    });

    // Account A (gen 0): start visual insert
    const staleWork = rig.ctl.insertVisual("t1", "vis_1");
    await vi.waitFor(() => expect(rig.insertCalls).toHaveLength(1));
    expect(rig.card.status).toBe("inserting");

    // Switch A -> B -> A (same identity string ALICE, but accountGen bumped twice!)
    rig.setIdentity(BOB);
    rig.setIdentity(ALICE);
    expect(rig.ctl.state.conv).toBe(rig.conv);
    // Card is reset from "inserting" so returning to A does not leave it wedged
    expect(rig.card.status).toBe("idle");

    const sub = vi.fn();
    rig.ctl.subscribe(sub);

    // Late response from gen-0 arrives while back on ALICE (gen 2)
    firstInsert.resolve({
      page_id: "p1",
      section_id: "sec_1",
      block_id: "b_old",
      asset_id: "a_old",
      action_id: "act_old",
      can_undo: true,
    });
    await staleWork;

    // Must NOT mutate card, NOT call edited/ledgerChanged, NOT notify
    expect(rig.card.status).toBe("idle");
    expect(rig.card.actionId).toBe("");
    expect(rig.pageEdited).not.toHaveBeenCalled();
    expect(rig.ledgerChanged).not.toHaveBeenCalled();
    expect(sub).not.toHaveBeenCalled();

    // Fresh click in gen-2 succeeds independently
    const freshWork = rig.ctl.insertVisual("t1", "vis_1");
    await vi.waitFor(() => expect(rig.insertCalls).toHaveLength(2));
    secondInsert.resolve({
      page_id: "p1",
      section_id: "sec_1",
      block_id: "b_new",
      asset_id: "a_new",
      action_id: "act_new",
      can_undo: true,
    });
    await freshWork;
    expect(rig.card.status).toBe("inserted");
    expect(rig.card.actionId).toBe("act_new");
    expect(rig.pageEdited).toHaveBeenCalledTimes(1);
    expect(rig.ledgerChanged).toHaveBeenCalledTimes(1);
  });

  it("rejects stale completion when deps.accountGen bumps before identityChanged (A→B→A settings reinit window)", async () => {
    let extGen = 10;
    const insertGate = deferred<VisualInsertOut>();
    const rig = makeControllerRig({
      accountGen: () => extGen,
      insertVisual: () => insertGate.promise,
    });

    const work = rig.ctl.insertVisual("t1", "vis_1");
    await vi.waitFor(() => expect(rig.insertCalls).toHaveLength(1));

    // Simulate settings reinit incrementing external accountGen and switching A->B->A before assistant.identityChanged()
    extGen++;
    rig.setRawIdentity(BOB);
    extGen++;
    rig.setRawIdentity(ALICE);

    const sub = vi.fn();
    rig.ctl.subscribe(sub);
    insertGate.resolve({
      page_id: "p1",
      section_id: "sec_1",
      block_id: "b1",
      asset_id: "a1",
      action_id: "act_stale",
      can_undo: true,
    });
    await work;

    expect(rig.card.status).not.toBe("inserted");
    expect(rig.pageEdited).not.toHaveBeenCalled();
    expect(rig.ledgerChanged).not.toHaveBeenCalled();
    expect(sub).not.toHaveBeenCalled();
  });

  it("aborts before calling api.insertVisual on rapid page switch during handEditFirst and does not wedge card", async () => {
    const handGate = deferred<boolean>();
    const rig = makeControllerRig({ handEditFirst: () => handGate.promise });

    const work = rig.ctl.insertVisual("t1", "vis_1");
    await vi.waitFor(() => expect(rig.handEditFirst).toHaveBeenCalledWith("p1"));

    // User rapidly switches to Page B while handEditFirst is still pending
    rig.ctl.show(PAGE_B);
    const sub = vi.fn();
    rig.ctl.subscribe(sub);
    handGate.resolve(true);
    await work;

    expect(rig.insertCalls).toHaveLength(0);
    expect(rig.pageEdited).not.toHaveBeenCalled();
    expect(rig.ledgerChanged).not.toHaveBeenCalled();
    // Should not trigger refresh on Page B's session
    expect(sub).not.toHaveBeenCalled();
    // Returning to Page A finds the card recovered (not stuck in "inserting")
    expect(rig.card.status).toBe("idle");
  });

  it("ignores late response on rapid viewing page switch while api.insertVisual is in flight", async () => {
    const card = makeVisualCard({ pageId: null, sectionId: null });
    const conv = { sessionId: "s", turns: [{ id: "t", visuals: [card], rev: 0 }] };
    const gate = deferred<VisualInsertOut>();
    const insertVisual = vi.fn(() => gate.promise);
    const edited = vi.fn();
    const ledgerChanged = vi.fn();
    const notify = vi.fn();
    const ctx = {
      sessions: { conv: () => conv, live: () => true },
      viewing: "p1" as string | null,
      notify,
      writesPoll: { edited },
      deps: { handEditFirst: vi.fn(() => Promise.resolve(true)), ledgerChanged, api: { insertVisual } },
    };
    const actions = new CardActions(ctx as unknown as ControllerContext);

    const work = actions.insertVisual("t", "vis_1");
    await vi.waitFor(() => expect(insertVisual).toHaveBeenCalledTimes(1));
    notify.mockClear();

    // User switches viewing note to p2 while request is in flight
    ctx.viewing = "p2";
    gate.resolve({ page_id: "p1", section_id: "s1", block_id: "b1", asset_id: "a1", action_id: "a1", can_undo: true });
    await work;

    expect(card.status).toBe("idle");
    expect(edited).not.toHaveBeenCalled();
    expect(ledgerChanged).not.toHaveBeenCalled();
    expect(notify).not.toHaveBeenCalled();
  });

  it("ignores late response after session is replaced (newSession) or disposed", async () => {
    const insertGate = deferred<VisualInsertOut>();
    const rig = makeControllerRig({ insertVisual: () => insertGate.promise });

    const work = rig.ctl.insertVisual("t1", "vis_1");
    await vi.waitFor(() => expect(rig.insertCalls).toHaveLength(1));

    await rig.ctl.newSession();
    const sub = vi.fn();
    rig.ctl.subscribe(sub);

    insertGate.resolve({
      page_id: "p1",
      section_id: "sec_1",
      block_id: "b1",
      asset_id: "a1",
      action_id: "act_1",
      can_undo: true,
    });
    await work;

    expect(rig.card.status).not.toBe("inserted");
    expect(rig.pageEdited).not.toHaveBeenCalled();
    expect(rig.ledgerChanged).not.toHaveBeenCalled();
    expect(sub).not.toHaveBeenCalled();
  });

  it("recovers from offline, locked-section 409 JSON, and stale-version 409 errors so retries work", async () => {
    let attempt = 0;
    const rig = makeControllerRig({
      insertVisual: (body) => {
        attempt++;
        if (attempt === 1) return Promise.reject(new OfflineError());
        if (attempt === 2) {
          return Promise.reject(apiErrorOf(409, JSON.stringify({
            detail: { code: "section_locked", message: "该段落已被锁定，不能插入" },
          })));
        }
        if (attempt === 3) {
          return Promise.reject(new ApiError(409, "该页面在你预览后已发生变化，请刷新后再插入"));
        }
        return Promise.resolve({
          page_id: body.page_id,
          section_id: body.section_id ?? "sec_1",
          block_id: "b_ok",
          asset_id: "a_ok",
          action_id: "act_ok",
          can_undo: true,
        });
      },
    });

    // 1. Offline error -> recoverable error state
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.card.status).toBe("error");
    expect(rig.card.note).not.toBe("");
    expect(rig.pageEdited).not.toHaveBeenCalled();

    // 2. Locked section 409 with structured JSON -> clean message (not raw JSON), recoverable
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.card.status).toBe("error");
    expect(rig.card.note).toBe("该段落已被锁定，不能插入");

    // 3. Stale version 409 -> clean message, recoverable
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.card.status).toBe("error");
    expect(rig.card.note).toBe("该页面在你预览后已发生变化，请刷新后再插入");

    // 4. Retry succeeds
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.card.status).toBe("inserted");
    expect(rig.card.actionId).toBe("act_ok");
    expect(rig.pageEdited).toHaveBeenCalledWith("p1", ["sec_1"]);
    expect(rig.ledgerChanged).toHaveBeenCalledTimes(1);
  });

  it("WikiController.pageVersions returns post-handEditFirst synchronized page & section fingerprints (skipping pinned/check when sectionId is null)", async () => {
    const wiki = setupWiki();
    await firstPage(wiki.c);
    const origGet = wiki.api.getPage.bind(wiki.api);
    vi.spyOn(wiki.api, "getPage").mockImplementation(async (pid: string): Promise<PageOut> => {
      const base = await origGet(pid);
      return {
        ...base,
        sections: base.sections.map((s, idx) => ({
          ...s,
          pinned: idx === 0,
          fingerprint: `fp_${s.id}_synced`,
        })),
        page_version: "pv_synced_99",
      };
    });
    wiki.sync.hand = { path: "note.md", text: "unchanged", plan: { kind: "none" } };

    const rig = makeControllerRig({
      handEditFirst: (pid) => wiki.c.handEditFirst(pid),
      pageVersions: (pid, sid) => wiki.c.pageVersions(pid, sid),
    });
    // Target sectionId = null -> should select the first non-check, non-pinned section's fingerprint
    rig.card.sectionId = null;

    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(1);
    expect(rig.insertCalls[0]).toMatchObject({
      page_id: "p1",
      expected_page_version: "pv_synced_99",
    });
    const sentSecVer = rig.insertCalls[0]!.expected_section_version;
    expect(typeof sentSecVer).toBe("string");
    expect(sentSecVer).toMatch(/^fp_.+_synced$/);
    // Must not have selected the pinned first section
    const firstSecId = (await origGet("p1")).sections[0]!.id;
    expect(sentSecVer).not.toBe(`fp_${firstSecId}_synced`);
  });

  it("blocks unversioned write when pageVersions returns null and succeeds after refresh retry", async () => {
    let resolved: { pageVersion: string | null; sectionVersion: string | null } | null = null;
    const rig = makeControllerRig({
      pageVersions: () => Promise.resolve(resolved),
    });
    rig.card.sectionId = null;

    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(0);
    expect(rig.card.status).toBe("error");
    expect(rig.card.note).toContain("刷新");
    expect(rig.pageEdited).not.toHaveBeenCalled();

    // User refreshes page -> version lookup now succeeds -> retry proceeds with expected versions
    resolved = { pageVersion: "pv_after_refresh", sectionVersion: "sv_after_refresh" };
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(1);
    expect(rig.insertCalls[0]).toMatchObject({
      page_id: "p1",
      expected_page_version: "pv_after_refresh",
      expected_section_version: "sv_after_refresh",
    });
    expect(rig.card.status).toBe("inserted");
  });

  it("blocks write for explicit section card when pageVersions returns empty versions or null, even if card had stale metadata", async () => {
    let resolved: { pageVersion: string | null; sectionVersion: string | null } | null = {
      pageVersion: null,
      sectionVersion: null,
    };
    const rig = makeControllerRig({
      pageVersions: () => Promise.resolve(resolved),
    });
    rig.card.sectionId = "sec_1";
    rig.card.pageVersion = "pv_stale";

    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(0);
    expect(rig.card.status).toBe("error");

    resolved = null;
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(0);
    expect(rig.card.status).toBe("error");

    resolved = { pageVersion: null, sectionVersion: "sv_exact" };
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(1);
    expect(rig.insertCalls[0]).toMatchObject({
      page_id: "p1",
      section_id: "sec_1",
      expected_section_version: "sv_exact",
    });
    expect(rig.card.status).toBe("inserted");
  });

  it("reuses the exact idempotency_key on retry after a lost insertVisual response", async () => {
    let attempt = 0;
    let ver = "pv_1";
    const rig = makeControllerRig({
      pageVersions: () => Promise.resolve({ pageVersion: ver, sectionVersion: "sv_1" }),
      insertVisual: (body) => {
        attempt++;
        if (attempt === 1) return Promise.reject(new OfflineError());
        return Promise.resolve({
          page_id: body.page_id,
          section_id: body.section_id ?? "sec_1",
          block_id: "blk_replay",
          asset_id: "ast_replay",
          action_id: "act_replay",
          can_undo: true,
        });
      },
    });

    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.card.status).toBe("error");
    expect(rig.insertCalls).toHaveLength(1);
    const firstKey = rig.insertCalls[0]!.idempotency_key;

    // Server committed and page version advanced before retry; retry sends identical idempotency_key
    ver = "pv_2";
    await rig.ctl.insertVisual("t1", "vis_1");
    expect(rig.insertCalls).toHaveLength(2);
    expect(rig.insertCalls[1]!.idempotency_key).toBe(firstKey);
    expect(rig.insertCalls[1]!.expected_page_version).toBe("pv_2");
    expect(rig.card.status).toBe("inserted");
    expect(rig.card.actionId).toBe("act_replay");
  });
});
