/** (R-09 / R-10) regression tests: account/generation guards across CardActions and WritesPoller. */
import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../../api/errors";
import type { HttpRequest } from "../../api/client";
import type { ActionOut } from "../../wiki/bot/bot-schema";
import { DraftDecisions } from "../../wiki/revise/decisions";
import { AssistantClient } from "../client";
import { newActionCard } from "../card-state";
import { recordStore, type ActiveNote, type Identity } from "../session-store";
import { newTurn, type ProposalCard } from "../turn";
import { AssistantController } from "./index";
import { WritesPoller } from "./writes";
import type { ControllerContext } from "./context";

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e?: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const PAGE_A: ActiveNote = { kind: "page", pageId: "pageA", title: "Page A" };
const ALICE_A: Identity = { server: "https://a.invalid", user: "alice" };
const BOB_B: Identity = { server: "https://b.invalid", user: "bob" };
const BOB_A: Identity = { server: "https://a.invalid", user: "bob" };
const ALICE_B: Identity = { server: "https://b.invalid", user: "alice" };

function makeProposal(over: Partial<ProposalCard> = {}): ProposalCard {
  return {
    proposalId: "proposalA",
    draft: { kind: "rewrite_section", page_id: "pageA", section_id: "secA", heading: "T", cells: [], text: "B", why: "R", cue: "", answer: "" },
    status: "open",
    applied: [],
    error: null,
    detail: "",
    change: null,
    actionId: "actionA",
    canUndo: true,
    undoing: false,
    note: "",
    ...over,
  };
}

function makeActionRow(over: Partial<ActionOut> = {}): ActionOut {
  return {
    action_id: "actA",
    content_hash: "h1",
    kind: "page_revise",
    status: "proposed",
    summary: "改一节",
    detail: "",
    can_undo: true,
    page_id: "pageA",
    revise: { page_id: "pageA", state: "ready", summary: "s" },
    ...over,
  } as ActionOut;
}

function makeRig(opts: {
  handEditFirst?: (pageId: string) => Promise<boolean>;
  transport?: (req: HttpRequest) => Promise<{ status: number; text: string }>;
  decisions?: DraftDecisions;
} = {}) {
  let id: Identity = ALICE_A;
  let gen = 1;
  const requests: HttpRequest[] = [];
  const request = vi.fn(async (req: HttpRequest) => {
    if (req.url.endsWith("/assistant/models")) {
      return { status: 200, text: JSON.stringify({ models: [], current: null, reasoning: null, areas: [] }) };
    }
    requests.push(req);
    if (opts.transport) return opts.transport(req);
    return { status: 200, text: "{}" };
  });
  const api = new AssistantClient(() => ({ baseUrl: id.server, userId: id.user }), { request }, {} as never);
  const mem: Record<string, string> = {};
  const pageEdited = vi.fn();
  const ledgerChanged = vi.fn();
  const handEditFirst = vi.fn(opts.handEditFirst ?? (() => Promise.resolve(true)));
  let seq = 0;
  const ctl = new AssistantController({
    api,
    store: recordStore(() => mem, () => Promise.resolve()),
    identity: () => id,
    accountGen: () => gen,
    newId: () => `id_${++seq}`,
    pageEdited,
    ledgerChanged,
    handEditFirst,
    ...(opts.decisions ? { decisions: opts.decisions } : {}),
  });
  ctl.show(PAGE_A);
  const conv = ctl.state.conv!;
  conv.sessionId = "sesA";
  const turn = newTurn("turnA", "请改这一页", null);
  turn.status = "done";
  turn.answerId = "ansA";
  const proposal = makeProposal();
  turn.proposals.push(proposal);
  const action = newActionCard({
    action_id: "actA",
    content_hash: "h1",
    kind: "page_revise",
    title: "改一节",
    goal_title: null,
    items: [],
    status: "proposed",
    confirm: true,
    can_undo: true,
    detail: "",
    replaces: "",
    result: {},
    page_id: "pageA",
    section_id: null,
  });
  action.revise = { pageId: "pageA", state: "ready", n: 1, newer: false, stale: false };
  turn.actions.push(action);
  conv.turns.push(turn);

  const switchTo = (next: Identity, notifyController = true): void => {
    id = next;
    gen++;
    if (notifyController) ctl.identityChanged();
  };

  return { ctl, api, conv, turn, proposal, action, requests, request, pageEdited, ledgerChanged, handEditFirst, switchTo, currentGen: () => gen };
}

describe("Card A4 (R-09 / R-10): CardActions account & generation guards", () => {
  const switchCases: { name: string; run: (r: ReturnType<typeof makeRig>) => void }[] = [
    { name: "different server & user (A → B)", run: (r) => r.switchTo(BOB_B) },
    { name: "same server, different user (alice → bob)", run: (r) => r.switchTo(BOB_A) },
    { name: "different server, same user (a.invalid → b.invalid)", run: (r) => r.switchTo(ALICE_B) },
    { name: "round-trip A → B → A (generation bumped)", run: (r) => { r.switchTo(BOB_B); r.switchTo(ALICE_A); } },
    { name: "raw settings/gen switch before identityChanged", run: (r) => r.switchTo(BOB_B, false) },
  ];

  for (const op of ["accept", "undo"] as const) {
    for (const sc of switchCases) {
      it(`R-09: ${op} aborts before network request on ${sc.name} and clears busy state`, async () => {
        const gate = deferred<boolean>();
        const r = makeRig({ handEditFirst: () => gate.promise });
        if (op === "undo") { r.proposal.status = "accepted"; r.proposal.canUndo = true; }
        const pending = op === "accept"
          ? r.ctl.decide("turnA", "proposalA", "accept")
          : r.ctl.undoProposal("turnA", "proposalA");

        sc.run(r);
        gate.resolve(true);
        await pending;

        expect(r.requests).toHaveLength(0);
        expect(r.pageEdited).not.toHaveBeenCalled();
        expect(r.ledgerChanged).not.toHaveBeenCalled();
        if (op === "accept") expect(r.proposal.status).toBe("open");
        else expect(r.proposal.undoing).toBe(false);
      });
    }
  }

  for (const op of ["accept", "undo"] as const) {
    it(`R-10: ${op} late success after account switch does not refresh or mutate new account`, async () => {
      const http = deferred<{ status: number; text: string }>();
      const r = makeRig({ transport: () => http.promise });
      if (op === "undo") { r.proposal.status = "accepted"; r.proposal.canUndo = true; }
      const pending = op === "accept"
        ? r.ctl.decide("turnA", "proposalA", "accept")
        : r.ctl.undoProposal("turnA", "proposalA");
      await vi.waitFor(() => expect(r.requests).toHaveLength(1));
      expect(r.requests[0]!.url).toMatch(/^https:\/\/a\.invalid\//);
      expect(r.requests[0]!.headers["X-EvoWiki-User"]).toBe("alice");

      r.switchTo(BOB_B);
      // Let account B's own initial model-list read settle before spying on stale A notifications.
      for (let i = 0; i < 4; i++) await Promise.resolve();
      const notifySpy = vi.fn();
      r.ctl.subscribe(notifySpy);
      http.resolve({
        status: 200,
        text: JSON.stringify(op === "accept"
          ? { proposal_id: "proposalA", status: "accepted", applied: ["secA"], detail: "", action_id: "act1", can_undo: true }
          : makeActionRow({ status: "undone", can_undo: false })),
      });
      await pending;

      expect(r.pageEdited).not.toHaveBeenCalled();
      expect(r.ledgerChanged).not.toHaveBeenCalled();
      expect(notifySpy).not.toHaveBeenCalled();
      if (op === "accept") expect(r.proposal.status).toBe("open");
      else expect(r.proposal.undoing).toBe(false);
    });

    it(`R-10 control: ${op} on same account sends to A and triggers refresh hooks`, async () => {
      const r = makeRig({
        transport: () => Promise.resolve({
          status: 200,
          text: JSON.stringify(op === "accept"
            ? { proposal_id: "proposalA", status: "accepted", applied: ["secA"], detail: "", action_id: "act1", can_undo: true }
            : makeActionRow({ status: "undone", can_undo: false })),
        }),
      });
      if (op === "undo") { r.proposal.status = "accepted"; r.proposal.canUndo = true; r.proposal.applied = ["secA"]; }
      if (op === "accept") await r.ctl.decide("turnA", "proposalA", "accept");
      else await r.ctl.undoProposal("turnA", "proposalA");

      expect(r.requests).toHaveLength(1);
      expect(r.requests[0]!.url).toMatch(/^https:\/\/a\.invalid\//);
      expect(r.requests[0]!.headers["X-EvoWiki-User"]).toBe("alice");
      expect(r.pageEdited).toHaveBeenCalledOnce();
      expect(r.pageEdited).toHaveBeenCalledWith("pageA", ["secA"]);
      if (op === "undo") expect(r.ledgerChanged).toHaveBeenCalledOnce();
    });
  }

  it("R-09/R-10: A → B → A allows clean retry on A without stale gen-1 completion clobbering gen-3", async () => {
    const firstGate = deferred<boolean>();
    const secondGate = deferred<boolean>();
    let calls = 0;
    const r = makeRig({
      handEditFirst: () => (++calls === 1 ? firstGate.promise : secondGate.promise),
      transport: () => Promise.resolve({ status: 200, text: JSON.stringify({ proposal_id: "proposalA", status: "accepted", applied: ["secA"], detail: "", action_id: "act2", can_undo: true }) }),
    });

    const stale = r.ctl.decide("turnA", "proposalA", "accept");
    r.switchTo(BOB_B);
    r.switchTo(ALICE_A);
    expect(r.proposal.status).toBe("open");

    const fresh = r.ctl.decide("turnA", "proposalA", "accept");
    expect(r.proposal.status).toBe("sending");

    // Stale handEditFirst resolves while fresh attempt is still waiting: must NOT clear fresh attempt or send.
    firstGate.resolve(true);
    await stale;
    expect(r.requests).toHaveLength(0);
    expect(r.proposal.status).toBe("sending");

    secondGate.resolve(true);
    await fresh;
    expect(r.requests).toHaveLength(1);
    expect(r.proposal.status).toBe("accepted");
    expect(r.pageEdited).toHaveBeenCalledOnce();
  });

  it("R-09/R-10: decideAction (approve/undo) guards handEditFirst, network reply, 409 reload, and DraftDecisions", async () => {
    const decisions = new DraftDecisions();
    const gate = deferred<boolean>();
    const r = makeRig({ handEditFirst: () => gate.promise, decisions });

    const pending = r.ctl.confirmAction("actA");
    expect(r.action.busy).toBe("approve");
    expect(decisions.get("actA").busy).toBe("approve");

    r.switchTo(BOB_A);
    gate.resolve(true);
    await pending;

    expect(r.requests).toHaveLength(0);
    expect(r.pageEdited).not.toHaveBeenCalled();
    expect(r.ledgerChanged).not.toHaveBeenCalled();
    expect(r.action.busy).toBeNull();
    expect(decisions.get("actA").busy).toBeNull();
  });

  it("R-10: decideAction late 409 action_changed after switch does not call listActions on new account", async () => {
    const http = deferred<{ status: number; text: string }>();
    const r = makeRig({ transport: () => http.promise });

    const pending = r.ctl.confirmAction("actA");
    await vi.waitFor(() => expect(r.requests).toHaveLength(1));

    r.switchTo(BOB_B);
    http.reject(new ApiError(409, "changed", "action_changed"));
    await pending;

    expect(r.requests).toHaveLength(1); // no listActions GET sent to B
    expect(r.action.busy).toBeNull();
    expect(r.action.error).toBe("");
    expect(r.ledgerChanged).not.toHaveBeenCalled();
  });

  it("R-10: redraftAction late response after switch drops side effects and clears busy state", async () => {
    const decisions = new DraftDecisions();
    const http = deferred<{ status: number; text: string }>();
    const r = makeRig({ transport: () => http.promise, decisions });

    const pending = r.ctl.redraftAction("actA");
    await vi.waitFor(() => expect(r.requests).toHaveLength(1));
    expect(r.action.busy).toBe("redraft");

    r.switchTo(ALICE_B);
    http.resolve({ status: 200, text: JSON.stringify(makeActionRow({ status: "proposed", content_hash: "h2" })) });
    await pending;

    expect(r.action.busy).toBeNull();
    expect(r.action.contentHash).toBe("h1");
    expect(decisions.get("actA").busy).toBeNull();
    expect(r.ledgerChanged).not.toHaveBeenCalled();
  });

  it("R-10: redraftAction normal same-account control updates card and notifies ledger", async () => {
    const decisions = new DraftDecisions();
    const r = makeRig({
      transport: () => Promise.resolve({ status: 200, text: JSON.stringify(makeActionRow({ status: "proposed", content_hash: "h2" })) }),
      decisions,
    });

    await r.ctl.redraftAction("actA");
    expect(r.requests).toHaveLength(1);
    expect(r.requests[0]!.url).toBe("https://a.invalid/wiki/bot/actions/actA/redraft");
    expect(r.action.busy).toBeNull();
    expect(r.action.contentHash).toBe("h2");
    expect(r.ledgerChanged).toHaveBeenCalledOnce();
  });

  it("R-10: WritesPoller drops late syncProposals and readWrites responses after account switch", async () => {
    let gen = 1;
    let id: Identity = ALICE_A;
    const pageEdited = vi.fn();
    const ledgerChanged = vi.fn();
    const notify = vi.fn();
    const getSessionGate = deferred<unknown>();
    const writesGate = deferred<{ page_id: string; state: "writing"; run_id: string }[]>();
    const proposal = makeProposal();
    const action = newActionCard({
      action_id: "actA", content_hash: "h1", kind: "page_new", title: "P", goal_title: null,
      items: [{ key: "k1", title: "P", page_id: "pageA", covers: null, n: null, level: null }],
      status: "executed", confirm: false, can_undo: false, detail: "", replaces: "", result: {}, page_id: "pageA", section_id: null,
    });
    const conv = { sessionId: "sesA", turns: [{ id: "t1", rev: 0, proposals: [proposal], actions: [action] }] };
    const ctx = {
      abort: new AbortController(),
      writes: new Map(),
      written: new Set<string>(),
      fresh: new Set<string>(),
      notify,
      sessions: {
        conv: () => (gen === 1 ? conv : null),
        live: () => true,
        accountGen: () => gen,
        whoKey: () => JSON.stringify([id.server, id.user]),
        sameAccount: (w: string, g: number) => g === gen && w === JSON.stringify([id.server, id.user]),
        owns: () => gen === 1,
        turnsFrom: () => [{ proposals: [{ ...proposal, status: "accepted", applied: ["secA"] }] }],
      },
      deps: {
        accountGen: () => gen,
        identity: () => id,
        pageEdited,
        ledgerChanged,
        api: {
          getSession: () => getSessionGate.promise,
          writes: () => writesGate.promise,
        },
      },
    };
    const poller = new WritesPoller(ctx as unknown as ControllerContext);
    const p1 = poller.syncProposals(conv as never);
    const p2 = poller.readWrites(null);

    id = BOB_B;
    gen = 2;
    poller.resetIdentity();
    getSessionGate.resolve({});
    writesGate.resolve([{ page_id: "pageA", state: "writing", run_id: "run1" }]);
    await Promise.all([p1, p2]);

    expect(pageEdited).not.toHaveBeenCalled();
    expect(ledgerChanged).not.toHaveBeenCalled();
    expect(notify).not.toHaveBeenCalled();
    expect(ctx.writes.size).toBe(0);
    expect(ctx.written.size).toBe(0);
  });
});
