import { pendingKeys } from "./dots";
import { activityItems } from "./activity-log";
import { describe, expect, it } from "vitest";
import { WIKI_COPY } from "./copy";
import type { ActionOut, ActivityOut } from "./bot/bot-schema";
import { demoRsiLog } from "./fixtures-demo";
import type { MemoryFilesOut, MemoryMigrationPreviewOut } from "./memory-files";
import { pinnedEntries } from "./memory-doc";
import { MEMORY_COPY } from "./personal-copy";
import { renderPersonal } from "./render-personal";
import { at, btn, btns, fakeActions } from "./render-test-kit";
import type { RsiChangeOut } from "./schema";
import { INITIAL_PERSONAL, INITIAL_WIKI_STATE, type PersonalUi, type WikiState } from "./state";

const NOW = new Date(2026, 9, 28, 15, 0);
const MEMORY: MemoryFilesOut = {
  migrated: true,
  autodream: {
    last_run_at: new Date(2026, 9, 28, 11, 30).toISOString(),
    watermark_seq: 3,
    watermark_at: new Date(2026, 9, 28, 11, 30).toISOString(),
    watermark_session_id: "sess1",
    last_status: "completed",
    running: false,
  },
  files: [
    { slug: "MEMORY", kind: "index", title: "MEMORY.md", version: 2, sha256: "s1", updated_by: "user", updated_at: new Date(2026, 9, 28, 11, 0).toISOString(), content: "# MEMORY\n\n<!-- user_pinned:start -->\n- 先举例，再讲定义 <!-- sid:s1 -->\n- 早上学习\n<!-- user_pinned:end -->\n" },
    { slug: "linear-algebra", kind: "topic", title: "线性代数", version: 1, sha256: "s2", updated_by: "autodream", updated_at: new Date(2026, 9, 28, 11, 30).toISOString(), content: "# 线性代数\n" },
    { slug: "probability", kind: "topic", title: "概率论", version: 1, sha256: "s3", updated_by: "autodream", updated_at: new Date(2026, 9, 28, 11, 30).toISOString(), content: "# 概率论\n" },
  ],
};
const MIGRATION_PREVIEW: MemoryMigrationPreviewOut = {
  user_id: "u1", vault_id: "default", migrated: false, migration_status: "pending", has_legacy_data: true, uses_autodream: false,
  source_version: "1", target_baseline_sha: "base", mapped_pinned_lines: ["- 我是工程师", "- 喜欢先看例子"], unknown_sections: [],
  skipped_derived_sections: [], conflicts: [], candidate_content: "", candidate_sha256: "cand", parity_ok: true,
};
const state = (o: Partial<WikiState> = {}, p: Partial<PersonalUi> = {}): WikiState => ({
  ...INITIAL_WIKI_STATE, conn: "online", tab: "engine", memory: { kind: "ready", value: MEMORY }, rsi: { kind: "ready", value: [] },
  personal: { ...INITIAL_PERSONAL, ...p }, ...o,
});
const draw = (s: WikiState, a = fakeActions()) => { const b = document.createElement("div"); renderPersonal(b, s, a, NOW); return { a, b }; };
const tip = (r: Element): string[] => [...r.querySelectorAll(":scope > .ew-qtip .ew-tipbox > span")].map((e) => e.textContent ?? "");

describe("个性化 · 活动记录's red count", () => {
  it("counts the tools he has not seen with the code changes waiting; none: no count", () => {
    const b = document.createElement("div");
    renderPersonal(b, state(), fakeActions(), NOW, 2);
    expect(b.querySelector("#pz-log .ew-cnt")?.textContent).toBe("2");
    expect(draw(state()).b.querySelector("#pz-log .ew-cnt")).toBeNull();
  });
});

describe("个性化 · 我的记忆", () => {
  it("is folded at first; opened, it lists what is remembered with the count, 查看全部记忆 and 管理记忆", () => {
    const folded = draw(state());
    const head = folded.b.querySelector<HTMLButtonElement>("#pz-memory > .ew-pz-entry")!;
    expect(head.textContent).toBe(`${MEMORY_COPY.title}›`);
    expect(folded.b.querySelector("#pz-memory .ew-pz-it")).toBeNull();
    head.click();
    expect(folded.a.personalView).toHaveBeenCalledWith({ memory: true });

    const { a, b } = draw(state({}, { memory: true }));
    expect([...b.querySelectorAll("#pz-memory .ew-pz-it")].map((e) => e.textContent)).toEqual(["先举例，再讲定义", "早上学习"]);
    expect(b.querySelector("#pz-memory .ew-pz-foot > span")?.textContent).toBe(MEMORY_COPY.count(2));
    btn(b, "[data-action=memory-open]").click();
    expect(a.openMemoryFile).toHaveBeenCalledWith("MEMORY");
    btn(b, "[data-action=memory-manage]").click();
    expect(a.personalView).toHaveBeenCalledWith({ manage: true });
  });

  it("管理记忆 adds, changes and deletes one entry, and keeps typed text over a redraw", () => {
    const [first] = pinnedEntries(MEMORY.files[0]!.content!);
    const { a, b } = draw(state({}, { manage: true, drafts: { new: "半句" } }));
    expect(b.querySelector("#pz-log")).toBeNull();
    expect(b.querySelector<HTMLTextAreaElement>("[data-draft=new]")!.value).toBe("半句");
    btn(b, "[data-action=memory-add]").click();
    expect(a.editMemory).toHaveBeenLastCalledWith({ kind: "add", text: "半句" });
    b.querySelector<HTMLButtonElement>("[data-action=memory-delete]")!.click();
    expect(a.editMemory).toHaveBeenLastCalledWith({ kind: "delete", entry: first });
    b.querySelector<HTMLButtonElement>("[data-action=memory-edit]")!.click();
    expect(a.personalView).toHaveBeenLastCalledWith({ edit: first!.raw });

    const edit = draw(state({}, { manage: true, edit: first!.raw }));
    const ta = edit.b.querySelector<HTMLTextAreaElement>("textarea")!;
    expect(ta.value).toBe("先举例，再讲定义");
    ta.value = "改过"; ta.dispatchEvent(new Event("input"));
    expect(edit.a.memoryDraft).toHaveBeenCalledWith(first!.raw, "改过");
    btn(edit.b, "[data-action=memory-save]").click();
    expect(edit.a.editMemory).toHaveBeenCalledWith({ kind: "change", entry: first, text: "改过" });
    const offline = draw(state({ conn: "offline" }, { manage: true })).b;
    expect(btn(offline, "[data-action=memory-add]").disabled).toBe(true);
  });

  it("loading and error states: loading says so; error offers retry → reloadMemory", () => {
    const loading = draw(state({ memory: { kind: "loading" } }, { memory: true }));
    expect(loading.b.querySelector("#pz-memory .ew-muted")?.textContent).toBe(WIKI_COPY.loading);

    const err = draw(state({ memory: { kind: "error", message: "boom" } }, { memory: true }));
    btn(err.b, "[data-action=memory-reload]").click();
    expect(err.a.reloadMemory).toHaveBeenCalledOnce();
  });
});

describe("个性化 · 一键迁移旧背景 (#pz-migration)", () => {
  it("shows a read-only local preview after server initialization without importing on open", () => {
    const { a, b } = draw(state({
      memory: { kind: "ready", value: { ...MEMORY, migrated: true } },
      memoryMigration: { kind: "ready", value: { ...MIGRATION_PREVIEW, migrated: true, localPreview: "Local <b>note</b>" } },
    }));
    const preview = b.querySelector("#pz-migration details pre");
    expect(preview?.textContent).toBe("Local <b>note</b>");
    expect(preview?.childElementCount).toBe(0);
    expect(a.migrateMemory).not.toHaveBeenCalled();
  });

  it("renders pending server legacy data and triggers migrateMemory", () => {
    const notMigrated = state({
      memory: { kind: "ready", value: { ...MEMORY, migrated: false } },
      memoryMigration: { kind: "ready", value: MIGRATION_PREVIEW },
    });
    const { a, b } = draw(notMigrated);
    const card = b.querySelector<HTMLElement>("#pz-migration")!;
    expect(card).not.toBeNull();
    expect(card.querySelector("h2")?.textContent).toBe(MEMORY_COPY.migrationTitle);
    expect(card.textContent).toContain(MEMORY_COPY.migrationLines(2));
    btn(card, "[data-action=memory-migrate]").click();
    expect(a.migrateMemory).toHaveBeenCalledOnce();

    // Hidden when already migrated or when no legacy data exists
    expect(draw(state({ memory: { kind: "ready", value: { ...MEMORY, migrated: true } }, memoryMigration: { kind: "ready", value: MIGRATION_PREVIEW } })).b.querySelector("#pz-migration")).toBeNull();
    expect(draw(state({ memory: { kind: "ready", value: { ...MEMORY, migrated: false } }, memoryMigration: { kind: "ready", value: { ...MIGRATION_PREVIEW, has_legacy_data: false } } })).b.querySelector("#pz-migration")).toBeNull();
  });
});

describe("个性化 · the folding boxes (logBox / sourcesBox, folded by default)", () => {
  const entries = (b: HTMLElement): [string, string | null, number][] => [...b.querySelectorAll<HTMLElement>(":scope > .ew-pz-box")]
    .map((x) => [x.querySelector(":scope > .ew-pz-entry > b")?.textContent ?? "", x.querySelector(":scope > .ew-pz-entry")?.getAttribute("aria-expanded") ?? null, x.children.length]);

  it("我的记忆, 活动记录 and 资料 show only their entry until opened", () => {
    const { b } = draw(state({ sources: { kind: "ready", value: [] } }));
    expect(entries(b).filter(([, open]) => open !== null)).toEqual([["我的记忆", "false", 1], ["活动记录", "false", 1], ["资料", "false", 2]]);
  });

  it("opened empty: 活动记录's empty line; 暂无资料", () => {
    const { b } = draw(state({ sources: { kind: "ready", value: [] } }, { log: true, sources: true }));
    expect(b.querySelector(".ew-pz-log > .ew-pz-it.ew-muted")?.textContent).toBe(WIKI_COPY.rsiEmpty);
    expect(b.querySelector(".ew-src-empty")?.textContent).toBe("暂无资料");
    expect(entries(b).filter(([, open]) => open !== null).map(([, open]) => open)).toEqual(["false", "true", "true"]);
  });
});

// ---- 活动记录 ----
const iso = (daysAgo: number, h = 10): string => new Date(2026, 9, 28 - daysAgo, h).toISOString();
const change = (patch_id: string, o: Partial<RsiChangeOut>): RsiChangeOut => ({
  ...demoRsiLog(NOW).find((c) => c.patch_id === "pb-demo-3")!, patch_id, status: "personal_accepted", can_undo: true, summary: patch_id, ...o });
const run = (o: Partial<ActivityOut>): ActivityOut => ({
  trigger_id: "t1", run_id: null, kind: "review_due", title: "复习 5 张", reason: "到期", at: iso(0, 8), gate_outcome: "pass", gate_reason: null,
  gate_detail: null, result: "suggested", suggestion_title: null, suggestion_status: null, cost_usd: 0, write: null, page_id: null, ...o });
const ledger = (o: Partial<ActionOut> & Pick<ActionOut, "action_id">): ActionOut => ({ draft_hash: "v1", content_hash: "v1",
  kind: "assistant_edit", scope: "page_body", level: "auto_undo", status: "executed", source: "bot", summary: "s", why: "w", content: {}, page_id: "p2",
  detail: "", created_at: iso(0), decided_at: iso(0), expires_at: null, can_undo: true, diff: [], confirm: false, cost_usd: null, made: [], revise: null,
  result: {}, section_id: "s3", ...o });
const CHANGES: RsiChangeOut[] = [
  change("forgep:c1", { track: "H", status: "awaiting_user", can_undo: false, summary: "待审阅的代码改动：交互块渲染前规范化", why: "重放 3 节赢 3 节", at: iso(0, 9) }),
  change("act_e1", { track: "G", summary: "在「特征值」补一段", at: iso(0, 11) }),
  change("pb-x", { summary: "新增偏好「先给结论」", at: iso(1) }),
  change("pb-auto", { status: "rolled_back", can_undo: false, outcome: "harmful", summary: "AI 撤回偏好「每页开头先列旧知识」", rule_after: "每页开头先列旧知识", at: iso(1, 9) }),
  change("pa-x", { track: "A", summary: "按你的复习记录调整了记忆保持系数", at: iso(5) }),
  change("pb-undone", { status: "rolled_back", can_undo: false, summary: "新增偏好「多用图」", at: iso(6) }),
];
const RUNS: ActivityOut[] = [
  run({}),
  run({ trigger_id: "t2", kind: "wrong_answers", title: "补讲：投影长度为什么要除以 |b|", page_id: "p1", at: iso(1, 8) }),
  run({ trigger_id: null, run_id: "wr1", kind: "idle_write", title: "已创建「对角化」页面", result: "written", at: iso(0, 7),
    write: { page_id: "p9", title: "对角化", folder: "", goal: null, n: null, asked: null, origin: "idle", action_id: "act_w1", can_undo: true, undone: false,
      opened: false, calls: 3, outline_calls: 1, section_calls: 2 } }),
];
const logState = (p: Partial<PersonalUi> = {}, o: Partial<WikiState> = {}): WikiState => state({
  rsi: { kind: "ready", value: CHANGES },
  bot: { ...INITIAL_WIKI_STATE.bot, recent: { kind: "ready", value: RUNS }, actions: { kind: "ready", value: [ledger({ action_id: "act_e1" }),
    ledger({ action_id: "act_wait", status: "proposed", kind: "page_merge", summary: "合并两页", created_at: new Date().toISOString() })] } },
  ...o }, { log: true, ...p });
const logItems = (b: HTMLElement): HTMLElement[] => [...b.querySelectorAll<HTMLElement>(".ew-pz-log > .ew-pz-it")];
const keys = (b: HTMLElement): string[] => logItems(b).map((r) => r.dataset.chg ?? "");

describe("个性化 · 活动记录", () => {
  it("one entry button, collapsed by default; a click expands it in place", () => {
    const { a, b } = draw(state());
    const ent = b.querySelector<HTMLButtonElement>("button#pz-log.ew-pz-entry")!;
    expect(ent.getAttribute("aria-expanded")).toBe("false");
    expect(ent.querySelector("b")?.textContent).toBe("活动记录");
    expect(b.querySelector(".ew-pz-log")).toBeNull();
    ent.click();
    expect(a.personalView).toHaveBeenCalledWith({ log: true });
  });

  it("a code change waiting for his review: a red count on the title's top right (app.js .pz-ttl .cnt), folded or not; none → no count", () => {
    for (const log of [false, true]) {
      const ttl = draw(logState({ log })).b.querySelector<HTMLElement>("#pz-log > b")!;
      expect([ttl.className, ttl.querySelector(":scope > .ew-cnt")?.textContent]).toEqual(["ew-pz-ttl", "1"]);
    }
    const two = [...CHANGES, change("forgep:c2", { track: "H", status: "awaiting_user", can_undo: false, summary: "另一处代码改动", at: iso(0, 10) })];
    expect(draw(logState({ log: false }, { rsi: { kind: "ready", value: two } })).b.querySelector("#pz-log .ew-cnt")?.textContent).toBe("2");
    const none = CHANGES.filter((c) => c.status !== "awaiting_user");
    const b = draw(logState({ log: false }, { rsi: { kind: "ready", value: none } })).b;
    expect(b.querySelector("#pz-log .ew-cnt")).toBeNull();
    expect(b.querySelector("#pz-log > b")?.textContent).toBe("活动记录");
  });

  it("the code change waiting for review first, then 今天 / 昨天 newest first; older rows under 更早; a wait for a yes / no is not here", () => {
    const { a, b } = draw(logState());
    expect([...b.querySelectorAll(".ew-pz-log > .ew-pz-when")].map((x) => x.textContent)).toEqual(["今天", "昨天"]);
    expect(keys(b)).toEqual(["rsi:forgep:c1", "act:act_e1", "run:t1", "run:wr1", "rsi:pb-x", "rsi:pb-auto", "run:t2"]);
    expect(b.textContent).not.toContain("合并两页");
    const more = btn(b, ".ew-pz-log > button.ew-pz-more");
    expect([more.querySelector("span")?.textContent, more.querySelector(".ew-pz-chev")?.textContent, more.getAttribute("aria-expanded")]).toEqual(["更早", "›", "false"]);
    // the toggle and the timeline are inside the 活动记录 card, under its title row
    expect(b.querySelector(".ew-pz-logbox > #pz-log + .ew-pz-log")).not.toBeNull();
    more.click();
    expect(a.personalView).toHaveBeenCalledWith({ older: true });
    expect(keys(draw(logState({ older: true })).b).slice(-2)).toEqual(["rsi:pa-x", "rsi:pb-undone"]);
  });

  it("which rows get 撤销, which a faint word, which a link: undoable changes 撤销; undone 已撤销; an automatic rollback only struck; Bot work a link", () => {
    const { a, b } = draw(logState({ older: true }));
    const row = (k: string): HTMLElement => logItems(b).find((r) => r.dataset.chg === k)!;
    const words = (k: string): string[] => btns(row(k), "button").filter((x) => !x.classList.contains("ew-qbtn")).map((x) => x.textContent ?? "");
    expect(words("act:act_e1")).toEqual(["在「特征值」补一段", "撤销"]);       // the text goes to the page it changed
    expect(words("rsi:pb-x")).toEqual(["撤销"]);
    expect(words("rsi:pa-x")).toEqual(["撤销"]);                              // the θ_infer tuning: an ordinary undoable change
    expect(words("rsi:pb-undone")).toEqual([]);
    expect(row("rsi:pb-undone").querySelector(".ew-pz-tag")?.textContent).toBe("已撤销");
    expect(row("rsi:pb-undone").querySelector(".ew-pz-t")?.classList.contains("ew-off")).toBe(true);
    expect(row("rsi:pb-auto").querySelector(".ew-pz-tag")).toBeNull();
    expect(row("rsi:pb-auto").querySelector(".ew-pz-t")?.classList.contains("ew-off")).toBe(true);
    expect(words("run:t1")).toEqual(["复习 5 张"]);
    expect(words("run:t2")).toEqual(["补讲：投影长度为什么要除以 |b|"]);
    expect(words("run:wr1")).toEqual(["已创建「对角化」页面", "撤销"]);
    for (const r of logItems(b)) expect(r.querySelector(".ew-qtip")).not.toBeNull();
    btn(row("act:act_e1"), "[data-action=go-change]").click();
    expect(a.goToChange).toHaveBeenCalledWith("p2", "s3");
    btn(row("rsi:pb-x"), "[data-action=rsi-undo]").click();
    expect(a.undoPatch).toHaveBeenCalledWith("pb-x");
    btn(row("run:t1"), "[data-action=run-go]").click();
    expect(a.setTab).toHaveBeenCalledWith("today");
    expect(a.startReview).toHaveBeenCalledOnce();
    btn(row("run:t2"), "[data-action=run-go]").click();
    expect(a.openWikiPage).toHaveBeenCalledWith("p1");
    btn(row("run:wr1"), "[data-action=run-go]").click();
    expect(a.goToChange).toHaveBeenCalledWith("p9", null);
    btn(row("run:wr1"), "[data-action=bot-write-undo]").click();
    expect(a.botDecide).toHaveBeenCalledWith("act_w1", "undo");
  });

  it("the code change waiting for review: its summary, the ? with the details, 采用 / 不要 pills", () => {
    const { a, b } = draw(logState());
    const r = at(logItems(b), 0);
    expect(r.querySelector(".ew-pz-t")?.firstChild?.textContent).toBe("待审阅的代码改动：交互块渲染前规范化");
    expect(tip(r)).toEqual(["重放 3 节赢 3 节"]);
    expect(btns(r, ".ew-pz-pill").map((x) => x.textContent)).toEqual(["采用", "不采用"]);
    btn(r, "[data-action=patch-approve]").click();
    btn(r, "[data-action=patch-discard]").click();
    expect([a.approvePatch.mock.calls, a.discardPatch.mock.calls]).toEqual([[["forgep:c1"]], [["forgep:c1"]]]);
  });

  it("a page written by the Bot is listed once (its run; not its ledger change too)", () => {
    const withWrite = logState({}, { rsi: { kind: "ready", value: [...CHANGES, change("act_w1", { track: "G", summary: "已创建「对角化」页面", at: iso(0, 7) })] } });
    const k = keys(draw(withWrite).b);
    expect([k.includes("run:wr1"), k.includes("act:act_w1")]).toEqual([true, false]);
  });
});

describe("an RSI change waiting for his yes", () => {
  const row = {
    action_id: "act_r", kind: "rsi_method", status: "proposed", created_at: "2026-11-04T00:00:00Z", decided_at: null,
    summary: "后续页面：例题每一步都写全", why: "试写了 8 段，5 段更好", page_id: null,
    diff: [{ kind: "ctx", text: "运行设置" }, { kind: "add", text: "后续页面：例题每一步都写全" }, { kind: "add", text: "每节先接上一节。" }],
  } as unknown as ActionOut;
  const waitState: WikiState = { ...INITIAL_WIKI_STATE, bot: { ...INITIAL_WIKI_STATE.bot, actions: { kind: "ready", value: [row] } } };

  it("waits in 活动记录, counted on the tab", () => {
    expect(activityItems(waitState).review.map((x) => x.key)).toEqual(["act:act_r"]);
    expect(pendingKeys(waitState, new Date()).engine).toContain("ask:act_r");
  });

  it("waitItem renders 「不再提醒此类建议」 when inbox.failure_class is present and calls muteRsiFailureClass", () => {
    const withInbox: ActionOut = {
      ...row,
      action_id: "act_r_inbox",
      content: { inbox: { failure_class: "verbose_intro", show_badge: true } },
    };
    const s = state({ bot: { ...INITIAL_WIKI_STATE.bot, actions: { kind: "ready", value: [withInbox] } } }, { log: true });
    const { a, b } = draw(s);
    const muteBtn = btn(b, '[data-chg="act:act_r_inbox"] [data-action="rsi-mute-class"]');
    expect(muteBtn.textContent).toBe("不再提醒此类建议");
    expect(muteBtn.dataset.failureClass).toBe("verbose_intro");
    expect(muteBtn.disabled).toBe(false);
    muteBtn.click();
    expect(a.muteRsiFailureClass).toHaveBeenCalledWith("verbose_intro");

    // Without inbox.failure_class: no mute button rendered
    const sPlain = state({ bot: { ...INITIAL_WIKI_STATE.bot, actions: { kind: "ready", value: [row] } } }, { log: true });
    expect(draw(sPlain).b.querySelector('[data-action="rsi-mute-class"]')).toBeNull();
  });

  it("changeItem (review) renders 「不再提醒此类建议」 when linked action has inbox.failure_class and disables once muted", () => {
    const codeChange = change("forgep:c_inbox", {
      track: "H", status: "awaiting_user", can_undo: false, summary: "待审阅的代码改动：精简开头", why: "重放更佳", at: iso(0, 9),
    });
    const linkedAct = ledger({
      action_id: "forgep:c_inbox", status: "executed",
      content: { inbox: { failure_class: "code_boilerplate", show_badge: true } },
    });
    const s = state({
      rsi: { kind: "ready", value: [codeChange] },
      bot: { ...INITIAL_WIKI_STATE.bot, actions: { kind: "ready", value: [linkedAct] } },
    }, { log: true });
    const { a, b } = draw(s);
    const muteBtn = btn(b, '[data-chg="act:forgep:c_inbox"] [data-action="rsi-mute-class"]');
    expect(muteBtn.textContent).toBe("不再提醒此类建议");
    muteBtn.click();
    expect(a.muteRsiFailureClass).toHaveBeenCalledWith("code_boilerplate");

    // Once muted in rsiInboxPref: button shows muted label, is disabled, and red count on #pz-log hides
    const mutedState: WikiState = {
      ...s,
      rsiInboxPref: {
        kind: "ready",
        value: { user_id: "u1", muted_classes: ["code_boilerplate"], last_notified_at: null, cooldown_days: 7, in_cooldown: false, next_notify_at: null },
      },
    };
    const mutedDom = draw(mutedState).b;
    const mutedBtn = btn(mutedDom, '[data-chg="act:forgep:c_inbox"] [data-action="rsi-mute-class"]');
    expect(mutedBtn.disabled).toBe(true);
    expect(mutedDom.querySelector("#pz-log .ew-cnt")).toBeNull();
  });

  it("show_badge === false hides #pz-log red badge while keeping the suggestion visible inside 活动记录", () => {
    const silent: ActionOut = {
      ...row,
      action_id: "act_silent",
      content: { inbox: { failure_class: "verbose_intro", show_badge: false } },
    };
    const s = state({ bot: { ...INITIAL_WIKI_STATE.bot, actions: { kind: "ready", value: [silent] } } }, { log: true });
    const { b } = draw(s);
    expect(b.querySelector("#pz-log .ew-cnt")).toBeNull();
    expect(b.querySelector('[data-chg="act:act_silent"]')).not.toBeNull();
  });
});
