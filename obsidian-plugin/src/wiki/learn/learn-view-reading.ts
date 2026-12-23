/** The learn view's 读懂这一篇 card. */
import { btn, el, inFlight } from "../../ui/ew";
import { ewNotice } from "../../ui/ew-notice";
import { colorOfMix, rgb } from "../colors";
import { qTip } from "../q-tip";
import type { ReadingOut, ReadingPointOut, ReadingUnitOut } from "../schema";
import { LEARN_COPY } from "./copy";
import { nextUnit, progressLine, unitMix, unknownUses, useTarget } from "./reading";
import type { LearnContext } from "./learn-context";

export class ReadingCard {
  /** 读懂这一篇: the unit whose 先去学 / 直接读 hint is shown (its uses are not learned yet), null: none. */
  private hintUnit: string | null = null;

  constructor(private readonly ctx: LearnContext) {}

  /**
   * 按原文阅读: the progress line, then one row per unit in the material's order — its K colour once
   * read (never 已掌握), title + location, the one-line about, 「先补：X」 for each use not learned yet (its page, else its
   * node), and 阅读本段 (primary on the next unit) / 在读 · 继续读 / 读完 / 不读. A click on a row or its button reads it: a
   * unit whose uses are not learned yet first shows 本段涉及 X，你尚未学习：先去学 / 直接读 (a hint, never a block).
   */
  readingCard(r: ReadingOut): HTMLElement {
    const S = this.ctx.flow!.state;
    const c = el("div", "card");
    c.dataset.reading = r.reading_id;
    const prog = el("div", "faint", progressLine(r)); prog.dataset.role = "progress";
    c.append(el("h2", "", () => (LEARN_COPY.readTitle)), prog);
    const next = nextUnit(r);
    const ol = el("ol", "elist units");
    for (const u of r.units) {
      const li = el("li"); li.dataset.unit = u.unit_id;
      if (u.status === "skipped") li.classList.add("ew-skipped");
      const nm = el("div", "rname", u.title);
      if (u.location) nm.append(el("span", "sec", u.location));
      if (u.uncertain) nm.append(el("span", "tg", () => (LEARN_COPY.unitUncertain)), qTip(() => (LEARN_COPY.unitUncertainWhy), () => (LEARN_COPY.unitUncertain)));
      if (u.status === "reading") nm.append(el("span", "tg", () => (LEARN_COPY.unitReading)));
      const t = el("div"); t.append(nm);
      if (u.about) t.append(el("div", "scope", u.about));
      const unknown = u.status === "done" || u.status === "skipped" ? [] : unknownUses(u);
      if (unknown.length > 0) {
        const chips = el("div", "chips");
        for (const p of unknown) {
          const b = btn(() => (LEARN_COPY.useChip(p.name)), "link", () => { this.goUse(p, r); });
          b.dataset.use = p.id; chips.append(b);
        }
        t.append(chips);
      }
      if (S.unitBusy === u.unit_id) t.append(this.ctx.path.spinLine(LEARN_COPY.unitOpening));
      else if (this.hintUnit === u.unit_id && unknown.length > 0) {
        const h = el("div", "faint", () => (LEARN_COPY.usesHint(unknown.map((p) => p.name))));
        h.dataset.hint = u.unit_id;
        h.append(btn(() => (LEARN_COPY.learnFirst), "link", () => { this.goUse(unknown[0]!, r); }),
          btn(() => (LEARN_COPY.readAnyway), "link", () => { void this.readUnit(u, true); }));
        t.append(h);
      }
      li.append(this.ctx.path.dot(rgb(colorOfMix(unitMix(u), this.ctx.C!))), t);
      if (u.status === "done") li.append(el("span", "chip skip", () => (LEARN_COPY.unitDone)));
      else if (u.status === "skipped") li.append(el("span", "chip later", () => (LEARN_COPY.unitSkipped)));
      else {
        li.append(btn(() => (u.status === "reading" ? LEARN_COPY.continueUnit : LEARN_COPY.readUnit), next?.unit_id === u.unit_id ? "primary" : null, inFlight(() => this.readUnit(u, false))));
      }
      // the whole row reads the unit too; its buttons do their own thing only
      if (u.status !== "skipped") li.onclick = (e) => { if (!(e.targetNode?.instanceOf(HTMLElement) && e.targetNode.closest("button"))) void this.readUnit(u, false); };
      ol.append(li);
    }
    c.append(ol);
    return c;
  }

  /** A 先补 chip: the point's page, else the unit that teaches it (read as its row reads it), else its node on the map. */
  private goUse(p: ReadingPointOut, r: ReadingOut): void {
    const to = useTarget(p, r);
    if (to.kind === "node") { this.ctx.cloudView.enter(to.nodeId); return; }
    if (to.kind === "unit") {
      const u = r.units.find((x) => x.unit_id === to.unitId);
      if (u) void this.readUnit(u, false);
      return;
    }
    this.ctx.cloudView.fromThisGoal(to.pageId);
    if (this.ctx.host.openPage) this.ctx.host.openPage(to.pageId);
    else void this.ctx.host.writeFirstPage?.({ pathId: null, pageId: to.pageId, title: p.name, goal: this.ctx.flow?.state.goal ?? "" });
  }

  /**
   * Reads unit `u`: entered first when it was never looked at (its uses are known only then); uses not learned yet and not
   * `direct` → the 先去学 / 直接读 hint on its row; else its page is started (the open route) and opened — written first
   * when it has no body yet (the wiki controller writes and opens it).
   */
  private async readUnit(u: ReadingUnitOut, direct: boolean): Promise<void> {
    const flow = this.ctx.flow;
    if (!flow || u.status === "skipped") return;
    let unit = u;
    if (!direct && unit.page_id === null) {
      if (!unit.analyzed) {
        const out = await flow.openUnit(unit.unit_id, false);
        if (out === null || this.ctx.flow !== flow) return;
        unit = out.unit;
      }
      if (unknownUses(unit).length > 0) { this.hintUnit = unit.unit_id; this.ctx.panel.render(); return; }
    }
    const out = await flow.openUnit(unit.unit_id, true);
    if (out === null || out.page_id === null || this.ctx.flow !== flow) return;
    if (this.hintUnit === unit.unit_id) { this.hintUnit = null; this.ctx.panel.render(); }
    // 继续读 opens what is there (a page not written yet opens its 开始生成 tab): it never writes the page again
    if ((out.unit.status === "done" || u.status === "reading") && this.ctx.host.openPage) this.ctx.host.openPage(out.page_id);
    else {
      try {
        await this.ctx.host.writeFirstPage?.({ pathId: null, pageId: out.page_id, title: out.unit.title, goal: flow.state.goal });
      } catch (e) {
        console.warn("EvoWiki: a unit's page was not written", e);
        ewNotice(LEARN_COPY.unitNotWritten(out.unit.title));   // its row still says 继续读
      }
    }
  }
}
