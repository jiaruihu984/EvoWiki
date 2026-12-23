/**
 * 个性化 (tab id "engine"): `.ew-side-body.ew-pz` with, top to bottom:
 * - 一键迁移旧背景 (`#pz-migration`, `.ew-card.ew-task`, including unimported local profiles)
 * - 我的记忆 (`#pz-memory`, `.ew-pz-box`, collapsed by default): the entries of MEMORY.md's user_pinned region, 共 N 条,
 *   查看全部记忆 (opens MEMORY.md) and 管理记忆 (add / change / delete one, a view of its own)
 * - 活动记录 (`button.ew-pz-entry#pz-log`, collapsed by default)
 * - 资料 (`.ew-pz-box`, sources/render-sources.ts)
 */
import { btn, el } from "../ui/ew";
import { type WikiActions, writeBlocked } from "./actions";
import { type ActivityItem, activityItems, dayOf, type Day } from "./activity-log";
import type { ActionOut } from "./bot/bot-schema";
import { changeTarget, reviseChangeTip, undoButton } from "./bot/render-changes";
import { runItem } from "./bot/render-runs";
import { WIKI_COPY } from "./copy";
import { actionInboxMeta, allowsRsiBadge, mutedFailureClasses } from "./dots";
import { ENGINE_COPY } from "./engine-copy";
import { type PinnedEntry, pinnedEntries } from "./memory-doc";
import { MEMORY_COPY as M, PERSONAL_COPY as C } from "./personal-copy";
import { qTip } from "./q-tip";
import { failLine } from "./render-common";
import { autoUndone } from "./rsi-changes";
import { sourcesAddControl, sourcesSection } from "./sources/render-sources";
import type { ResultNote, WikiState } from "./state";

/** Buttons are off while any write is out, offline, unconfigured, or in the demo. */
const blockedFor = (s: WikiState): boolean => writeBlocked(s) || s.demo;

/** Folding entry (活动记录 / 资料): bold title (`title`: its own node), ›; a click toggles. */
function entry(title: HTMLElement, open: boolean, toggle: () => void): HTMLButtonElement {
  const ent = el("button", "pz-entry");
  ent.type = "button";
  ent.setAttribute("aria-expanded", String(open));
  ent.append(title, el("span", "pz-chev", "›"));
  ent.onclick = toggle;
  return ent;
}

/** One-click legacy profile migration card (`#pz-migration`), shown including unimported local profiles. */
function migrationCard(b: HTMLElement, s: WikiState, a: WikiActions): void {
  if (s.memory.kind !== "ready") return;
  if (s.memoryMigration.kind !== "ready" || s.memoryMigration.value === null) return;
  const prev = s.memoryMigration.value;
  if (!prev.has_legacy_data || ((s.memory.value.migrated || prev.migrated) && !prev.localPreview)) return;

  const card = el("div", "card task");
  card.id = "pz-migration";
  const head = el("div", "thead");
  head.append(el("h2", "", () => M.migrationTitle));
  card.append(head);
  card.append(el("div", "muted", () => M.migrationDesc));
  if (prev.localPreview) {
    const details = el("details");
    details.append(el("summary", "", () => M.migrationTitle), el("pre", "pz-diff", prev.localPreview));
    card.append(details);
  }
  if (prev.mapped_pinned_lines.length > 0) {
    card.append(el("div", "muted", () => M.migrationLines(prev.mapped_pinned_lines.length)));
  }
  const acts = el("div", "acts u-end");
  const go = btn(() => M.migrationBtn, "primary", () => a.migrateMemory());
  go.dataset.action = "memory-migrate";
  go.disabled = blockedFor(s) || s.migratingMemory;
  acts.append(go);
  card.append(acts);
  b.append(card);
}

/** The remembered entries; null while they are not there (a line says why). */
function entriesOf(x: HTMLElement, s: WikiState, a: WikiActions): PinnedEntry[] | null {
  if (s.memory.kind === "error") {
    const f = failLine(s, "memory-error", () => a.reloadMemory(), "memory-reload");
    if (f) x.append(f);
    return null;
  }
  if (s.memory.kind !== "ready") {
    if (s.memory.kind === "loading") x.append(el("div", "pz-it muted", () => WIKI_COPY.loading));
    return null;
  }
  return pinnedEntries(s.memory.value.files.find((f) => f.slug === "MEMORY")?.content ?? "");
}

function entryRow(text: string, ops?: HTMLElement): HTMLDivElement {
  const r = el("div", "pz-it");
  const t = el("div", "pz-t");
  t.append(el("b", "", text));
  if (ops) t.append(ops);
  r.append(t);
  return r;
}

/** 我的记忆: folded by default; opened, what is remembered about him, one entry a row. */
function memoryBox(b: HTMLElement, s: WikiState, a: WikiActions): void {
  const x = el("div", "pz-box");
  x.id = "pz-memory";
  b.append(x);
  const open = s.personal.memory;
  x.append(entry(el("b", "", () => M.title), open, () => a.personalView({ memory: !open })));
  if (!open) return;
  const entries = entriesOf(x, s, a);
  if (entries === null) return;
  const list = el("div", "pz-log");
  x.append(list);
  for (const e of entries) list.append(entryRow(e.text));
  if (entries.length === 0) list.append(el("div", "pz-it muted", () => M.none));
  const links = el("div", "pz-ops");
  const all = btn(() => M.openAll, "pz-link", () => a.openMemoryFile("MEMORY"));
  all.dataset.action = "memory-open";
  const manage = btn(() => M.manage, "pz-link", () => a.personalView({ manage: true }));
  manage.dataset.action = "memory-manage";
  links.append(all, manage);
  const foot = el("div", "pz-foot");
  foot.append(el("span", "", () => M.count(entries.length)), links);
  x.append(foot);
}

/** A text box whose typed text outlives a redraw (state.personal.drafts). */
function draftArea(s: WikiState, a: WikiActions, key: string, text: string, label: () => string): HTMLTextAreaElement {
  const ta = el("textarea", "pz-edit");
  ta.rows = 2;
  ta.value = s.personal.drafts[key] ?? text;
  ta.setAttribute("aria-label", label());
  ta.dataset.draft = key;
  ta.oninput = () => a.memoryDraft(key, ta.value);
  return ta;
}

/** 管理记忆: every entry with 修改 / 删除, and a box to add one. */
function manageView(b: HTMLElement, s: WikiState, a: WikiActions): void {
  const back = btn(() => M.back, "pz-back", () => a.personalView({ manage: false, edit: null }));
  back.dataset.action = "memory-back";
  b.append(back);
  const x = el("div", "pz-box");
  x.id = "pz-manage";
  const hd = el("div", "pz-hd");
  hd.append(el("h2", "", () => M.manageTitle));
  x.append(hd);
  b.append(x);
  const entries = entriesOf(x, s, a);
  if (entries === null) return;
  const off = blockedFor(s);
  const act = (label: () => string, cls: string, action: string, fn: () => void, disabled = off): HTMLButtonElement => {
    const k = btn(label, cls, fn);
    k.dataset.action = action;
    k.disabled = disabled;
    return k;
  };
  for (const e of entries) {
    if (s.personal.edit === e.raw) {
      const ta = draftArea(s, a, e.raw, e.text, () => M.editAria);
      const acts = el("div", "pz-acts");
      acts.append(act(() => M.save, "pz-pill primary", "memory-save", () => a.editMemory({ kind: "change", entry: e, text: ta.value })),
        act(() => M.cancel, "pz-pill", "memory-cancel", () => { a.memoryDraft(e.raw, e.text); a.personalView({ edit: null }); }, false));
      const row = el("div", "pz-it"), t = el("div", "pz-t");
      t.append(ta, acts);
      row.append(t);
      x.append(row);
      continue;
    }
    const ops = el("div", "pz-ops");
    ops.append(act(() => M.edit, "link", "memory-edit", () => a.personalView({ edit: e.raw }), false),
      act(() => M.del, "link", "memory-delete", () => a.editMemory({ kind: "delete", entry: e })));
    x.append(entryRow(e.text, ops));
  }
  if (entries.length === 0) x.append(el("div", "pz-it muted", () => M.none));
  const ta = draftArea(s, a, "new", "", () => M.addHint);
  ta.placeholder = M.addHint;
  const acts = el("div", "pz-acts");
  acts.append(act(() => M.add, "pz-pill primary", "memory-add", () => a.editMemory({ kind: "add", text: ta.value })));
  const row = el("div", "pz-it"), t = el("div", "pz-t");
  t.append(ta, acts);
  row.append(t);
  x.append(row);
}

/** The result line of a failed 撤销 / 采用 (and its second line). */
function noteLine(n: ResultNote): HTMLDivElement {
  const d = el("div", "muted", n.text);
  d.dataset.role = "rsi-note";
  d.setAttribute("aria-live", "polite");
  if (n.sub !== undefined) d.append(el("div", "", n.sub));
  return d;
}

/** Per-card 「不再提醒此类建议」 button when an RSI suggestion carries `action.content.inbox.failure_class`. */
function muteClassButton(s: WikiState, action: ActionOut | null, a: WikiActions, off: boolean): HTMLButtonElement | null {
  const fc = actionInboxMeta(action)?.failure_class ?? null;
  if (fc === null || s.rsiInboxPref.kind === "unavailable") return null;
  const muted = mutedFailureClasses(s).has(fc);
  const b = btn(() => (muted ? ENGINE_COPY.rsiMutedClassTag : ENGINE_COPY.rsiMuteClassButton), "pz-pill", () => a.muteRsiFailureClass(fc));
  b.dataset.action = "rsi-mute-class";
  b.dataset.failureClass = fc;
  b.disabled = off || muted;
  return b;
}

/** One change of 活动记录 (app.js logItem): its text (a link to its page while in effect), "?", then 撤销 / 采用 · 不要 / a faint word. */
function changeItem(s: WikiState, it: Extract<ActivityItem, { type: "change" }>, a: WikiActions): HTMLDivElement {
  const { card, action } = it;
  const off = blockedFor(s);
  const r = el("div", "pz-it");
  r.dataset.chg = it.key;
  r.dataset.rsiState = card.state;
  const t = el("div", "pz-t" + (card.state === "live" || card.state === "review" ? "" : " off"));
  const go = card.state === "live" ? changeTarget(action, a) : null;
  if (go !== null) {
    const g = el("button", "pz-go pz-plain", card.summary);
    g.type = "button";
    g.dataset.action = "go-change";
    g.onclick = () => go();
    t.append(g);
  } else t.append(card.summary);
  for (const [role, line] of [["pages-waiting", card.waiting], ["pages-failed", card.failed]] as const) {
    if (line === null) continue;
    const p = el("div", "muted", line);
    p.dataset.role = role;
    t.append(p);
  }
  r.append(t);
  const why = reviseChangeTip(action, card.why) ?? card.why;
  if (why !== null) r.append(qTip(why, () => C.changeWhy));
  const id = card.change.patch_id;
  if (card.state === "review") {
    const acts = el("div", "pz-acts");
    const ok = btn(() => WIKI_COPY.rsiAdopt, "pz-pill primary", () => a.approvePatch(id));
    ok.dataset.action = "patch-approve";
    ok.disabled = off;
    const no = btn(() => WIKI_COPY.rsiDiscard, "pz-pill", () => a.discardPatch(id));
    no.dataset.action = "patch-discard";
    no.disabled = off;
    acts.append(ok, no);
    const mute = muteClassButton(s, action, a, off);
    if (mute !== null) acts.append(mute);
    t.append(acts);
  } else if (card.state === "live") {
    if (card.undoable) r.append(undoButton(off, () => a.undoPatch(id)));
  } else if (!autoUndone(card.change)) {
    r.append(el("span", "pz-tag", () => (card.state === "declined" ? C.declined : C.undone)));
  }
  const n = s.rsiNote;
  if (n !== null && n.patchId === id) t.append(noteLine(n.note));
  return r;
}

/** An RSI change waiting for his yes: what it would change, sentence by sentence, then 采用 / 不要 (its reason behind the "?"). */
function waitItem(s: WikiState, it: Extract<ActivityItem, { type: "wait" }>, a: WikiActions): HTMLDivElement {
  const off = blockedFor(s);
  const r = el("div", "pz-it");
  r.dataset.chg = it.key;
  r.dataset.rsiState = "ask";
  const t = el("div", "pz-t", it.action.summary);
  const lines = el("div", "pz-diff");
  for (const d of it.action.diff) {
    if (d.kind === "ctx" || d.text === it.action.summary) continue;
    const ln = el("div", `pz-diff-${d.kind}`, d.text);
    lines.append(ln);
  }
  t.append(lines);
  const acts = el("div", "pz-acts");
  const ok = btn(() => WIKI_COPY.rsiAdopt, "pz-pill primary", () => a.botDecide(it.action.action_id, "approve", it.action.content_hash));
  ok.dataset.action = "rsi-approve";
  ok.disabled = off;
  const no = btn(() => WIKI_COPY.rsiDiscard, "pz-pill", () => a.botDecide(it.action.action_id, "reject", it.action.content_hash));
  no.dataset.action = "rsi-reject";
  no.disabled = off;
  acts.append(ok, no);
  const mute = muteClassButton(s, it.action, a, off);
  if (mute !== null) acts.append(mute);
  t.append(acts);
  r.append(t);
  if (it.action.why) r.append(qTip(it.action.why, () => C.changeWhy));
  return r;
}

const logItem = (s: WikiState, it: ActivityItem, a: WikiActions): HTMLDivElement =>
  it.type === "change" ? changeItem(s, it, a) : it.type === "wait" ? waitItem(s, it, a) : runItem(s, it.run, a, it.key);

const DAY_WORD: Record<Exclude<Day, "older">, string> = { get today() { return C.today; }, get yesterday() { return C.yesterday; } };

/** One card (app.js logBox): its title row is the toggle; opened, the timeline grows inside the card under it. */
function logBox(b: HTMLElement, s: WikiState, a: WikiActions, now: Date, newTools: number): void {
  const open = s.personal.log;
  const x = el("div", "pz-box pz-logbox");
  b.append(x);
  const { review, items } = activityItems(s);
  const ttl = el("b", "pz-ttl", () => C.logTitle);
  const badgedReview = review.filter((i) =>
    i.type === "wait" ? allowsRsiBadge(i.action, s, now) : i.type === "change" ? allowsRsiBadge(i.action, s, now) : true,
  );
  if (badgedReview.length + newTools > 0) ttl.append(el("span", "cnt", String(badgedReview.length + newTools)));
  const ent = entry(ttl, open, () => a.personalView({ log: !open }));
  ent.id = "pz-log";
  x.append(ent);
  if (!open) return;
  const log = el("div", "pz-log");
  x.append(log);
  const append = (line: HTMLElement | null): void => { if (line) log.append(line); };
  if (s.bot.actions.kind === "error") append(failLine(s, "bot-actions-error", () => a.loadEngine(), "bot-actions-reload", s.busy !== null));
  if (s.bot.recent.kind === "error") append(failLine(s, "runs-error", () => a.loadEngine(), "runs-reload", s.busy !== null));
  if (s.rsi.kind === "error") append(failLine(s, "rsi-error", () => a.reloadRsi(), "rsi-reload", s.busy !== null));
  else if (s.rsi.kind !== "ready") log.append(el("div", "pz-it muted", () => WIKI_COPY.rsiLoading));
  const n = s.rsiNote;
  if (n !== null && (n.patchId === null || ![...review, ...items].some((i) => i.type === "change" && i.card.change.patch_id === n.patchId))) log.append(noteLine(n.note));
  for (const i of review) log.append(logItem(s, i, a));
  for (const d of ["today", "yesterday"] as const) {
    const day = items.filter((i) => dayOf(i.at, now) === d);
    if (day.length === 0) continue;
    log.append(el("div", "pz-when", DAY_WORD[d]));
    for (const i of day) log.append(logItem(s, i, a));
  }
  const older = items.filter((i) => dayOf(i.at, now) === "older");
  if (older.length > 0) {
    const m = el("button", "pz-more");
    m.type = "button";
    m.append(el("span", "", () => C.older), el("span", "pz-chev", "›"));
    m.setAttribute("aria-expanded", String(s.personal.older));
    m.onclick = () => a.personalView({ older: !s.personal.older });
    log.append(m);
    if (s.personal.older) for (const i of older) log.append(logItem(s, i, a));
  }
  if (review.length + items.length === 0 && s.rsi.kind === "ready") log.append(el("div", "pz-it muted", () => WIKI_COPY.rsiEmpty));
}

/** app.js sourcesBox: folded by default; opened, the materials (sources/render-sources.ts) 10px under the entry. */
function sourcesBox(b: HTMLElement, s: WikiState, a: WikiActions): void {
  const x = el("div", "pz-box");
  b.append(x);
  const open = s.personal.sources;
  x.classList.add("ew-src-box");
  x.append(entry(el("b", "", () => C.sourcesTitle), open, () => a.personalView({ sources: !open })), sourcesAddControl(s, a));
  if (!open) return;
  const inner = el("div", "u-mt10");
  sourcesSection(inner, s, a);
  x.append(inner);
}

/** The 个性化 tab's body. */
export function renderPersonal(b: HTMLElement, s: WikiState, a: WikiActions, now: Date = new Date(), newTools = 0): void {
  if (s.personal.manage) { manageView(b, s, a); return; }
  migrationCard(b, s, a);
  memoryBox(b, s, a);
  logBox(b, s, a, now, newTools);
  sourcesBox(b, s, a);
}
