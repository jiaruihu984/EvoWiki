// Adapted from HarryLuoo/unfold skills/unfold/assets/lecture.js (MIT): ink, pointer travel and relayout.
import { targetRects, type InkRect } from "./geometry";

export type InkKind = "dot" | "line" | "box" | "hl" | "none";
export interface InkMark { targets: HTMLElement[]; ink: InkKind; keep: boolean }
const SVG = "http://www.w3.org/2000/svg";
/** A box sits 12px left/right and 4px above/below what it frames. */
const BOX_X = 12, BOX_Y = 4;

/** One disposable layer per playback; all coordinates are in the scrolling container. */
export class LectureInk {
  readonly layer: HTMLElement;
  private readonly dot: HTMLElement;
  /** Whether the container is positioned (relative) by the ink: it is a static box. */
  private readonly positioned: boolean;
  private readonly observer: ResizeObserver | null;
  private animations: Animation[] = [];
  private marks: InkMark[] = [];
  private frame = 0;
  private run = 0;
  private dead = false;
  private animating = false;
  private last = { x: 0, y: 0 };

  constructor(private readonly container: HTMLElement, observed: HTMLElement) {
    this.positioned = getComputedStyle(container).position === "static" || !getComputedStyle(container).position;
    if (this.positioned) container.classList.add("ew-u-relative");
    this.layer = container.ownerDocument.createElement("div");
    this.layer.className = "evowiki-lecture-ink";
    this.layer.setAttribute("aria-hidden", "true");
    this.dot = container.ownerDocument.createElement("div");
    this.dot.className = "evowiki-lecture-dot";
    this.dot.hidden = true;
    this.layer.append(this.dot); container.append(this.layer);
    this.observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(this.schedule);
    this.observer?.observe(observed);
    this.observer?.observe(container);
    container.addEventListener("scroll", this.schedule, { passive: true });
    container.ownerDocument.defaultView?.addEventListener("resize", this.schedule);
    observed.addEventListener("load", this.schedule, true);
    observed.addEventListener("toggle", this.schedule, true);
    this.observed = observed;
    void container.ownerDocument.fonts?.ready.then(() => { if (!this.dead) this.schedule(); });
  }
  private readonly observed: HTMLElement;

  private readonly schedule = (): void => {
    if (!this.frame) this.frame = window.requestAnimationFrame(() => { this.frame = 0; this.render(this.animating); });
  };

  set(marks: InkMark[], animate = true): void { this.marks = marks; this.render(animate); }

  private mark(kind: InkKind, r: InkRect, kept = false): Element {
    const doc = this.container.ownerDocument;
    const e = kind === "box" ? doc.createElementNS(SVG, "svg") : doc.createElement("div");
    e.setAttribute("class", `evowiki-lecture-mark ${kind}${kept ? " evowiki-lecture-kept" : ""}`);
    const box = kind === "box";
    const x = r.x - (box ? BOX_X : 0), y = kind === "line" ? r.y + r.h + 1 : r.y - (box ? BOX_Y : 0);
    const w = r.w + (box ? 2 * BOX_X : 0), h = kind === "line" ? 2.5 : r.h + (box ? 2 * BOX_Y : 0);
    Object.assign(e.style, { left: `${x}px`, top: `${y}px`, width: `${w}px`, height: `${h}px` });
    if (box) {
      const rect = doc.createElementNS(SVG, "rect");
      for (const [key, value] of Object.entries({ x: 1, y: 1, width: w - 2, height: h - 2, rx: 6, pathLength: 1 })) rect.setAttribute(key, String(value));
      e.append(rect);
    }
    return e;
  }

  private render(animate: boolean): void {
    const token = ++this.run;
    this.animations.forEach((a) => a.cancel()); this.animations = [];
    this.layer.querySelectorAll(".evowiki-lecture-mark").forEach((e) => e.remove());
    this.dot.hidden = true;
    const reduced = this.container.ownerDocument.defaultView?.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    const pending: { mark: InkMark; rect: InkRect }[] = [];
    this.marks.forEach((mark, index) => {
      if (mark.ink === "none") return;
      const isLast = index === this.marks.length - 1;
      for (const rect of targetRects(mark.targets, this.container, mark.ink === "line" || mark.ink === "hl")) {
        if (animate && !reduced && isLast) pending.push({ mark, rect });
        else this.layer.append(this.mark(mark.ink, rect, mark.keep && !isLast));
      }
    });
    this.animating = pending.length > 0;
    const draw = async (): Promise<void> => {
      for (const { mark, rect: r } of pending) {
        if (this.dead || token !== this.run) return;
        const to = { x: mark.ink === "dot" ? r.x + r.w / 2 : mark.ink === "box" ? r.x - BOX_X : r.x, y: mark.ink === "line" ? r.y + r.h + 2 : mark.ink === "box" ? r.y - BOX_Y : r.y + r.h / 2 };
        this.dot.hidden = false;
        const transform = (p: { x: number; y: number }): string => `translate(${p.x}px,${p.y}px)`;
        const travel = this.dot.animate?.([{ transform: transform(this.last) }, { transform: transform(to) }], { duration: 300, easing: "ease-in-out", fill: "forwards" });
        this.dot.style.transform = transform(to);
        if (travel) { this.animations.push(travel); try { await travel.finished; } catch { return; } travel.cancel(); }
        if (this.dead || token !== this.run) return;
        this.last = to;
        const e = this.mark(mark.ink, r); this.layer.append(e);
        const subject = mark.ink === "box" ? e.firstElementChild! : e;
        const frames = mark.ink === "box" ? [{ strokeDashoffset: 1 }, { strokeDashoffset: 0 }] : mark.ink === "dot" ? [{ opacity: 0 }, { opacity: 1 }] : [{ transform: "scaleX(0)" }, { transform: "scaleX(1)" }];
        const drawing = subject.animate?.(frames, { duration: 450, easing: "ease-out" });
        if (mark.ink !== "dot") {
          const end = { x: r.x + r.w, y: to.y };
          const perimeter = 2 * (r.w + r.h + 2 * BOX_X + 2 * BOX_Y), corner = (r.w + 2 * BOX_X) / perimeter;
          const path = mark.ink === "box" ? [
            { transform: transform(to), offset: 0 },
            { transform: transform({ x: r.x + r.w + BOX_X, y: to.y }), offset: corner },
            { transform: transform({ x: r.x + r.w + BOX_X, y: r.y + r.h + BOX_Y }), offset: .5 },
            { transform: transform({ x: to.x, y: r.y + r.h + BOX_Y }), offset: .5 + corner },
            { transform: transform(to), offset: 1 },
          ] : [{ transform: transform(to) }, { transform: transform(end) }];
          const tracing = this.dot.animate?.(path, { duration: 450, easing: "ease-out" });
          if (tracing) this.animations.push(tracing);
          this.last = mark.ink === "box" ? to : end;
          this.dot.style.transform = transform(this.last);
        }
        if (drawing) { this.animations.push(drawing); try { await drawing.finished; } catch { return; } }
      }
      if (token === this.run) this.animating = false;
    };
    void draw();
  }

  destroy(): void {
    this.dead = true; ++this.run;
    this.animations.forEach((a) => a.cancel());
    window.cancelAnimationFrame(this.frame);
    this.observer?.disconnect();
    this.container.removeEventListener("scroll", this.schedule);
    this.container.ownerDocument.defaultView?.removeEventListener("resize", this.schedule);
    this.observed.removeEventListener("load", this.schedule, true);
    this.observed.removeEventListener("toggle", this.schedule, true);
    this.layer.remove(); if (this.positioned) this.container.classList.remove("ew-u-relative");
  }
}
