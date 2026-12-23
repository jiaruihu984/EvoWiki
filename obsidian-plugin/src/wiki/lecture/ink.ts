// Adapted from HarryLuoo/unfold skills/unfold/assets/lecture.js (MIT): ink, pointer travel and relayout.
import { targetRects, type InkRect } from "./geometry";

/** One speed for every line, long or short, slow enough to read along. */
const PX_PER_MS = 0.16;

/**
 * The red line under the words being pointed at. It moves whatever the system's animation setting: he started the lecture
 * to watch it, and with only the ink still, the line stood there before its sentence was written.
 *
 * One disposable layer per playback; all coordinates are in the scrolling container. */
export class LectureInk {
  readonly layer: HTMLElement;
  private readonly dot: HTMLElement;
  private readonly observer: ResizeObserver;
  private animations: Animation[] = [];
  private targets: readonly HTMLElement[] = [];
  /** The text being written in this step: its line is drawn once it stands there. */
  private writing: readonly HTMLElement[] = [];
  private frame = 0;
  private run = 0;
  /** Where the line was last drawn: a reflow that moved nothing leaves a running animation alone. */
  private drawn = "[]";

  constructor(private readonly container: HTMLElement, private readonly observed: HTMLElement) {
    const doc = container.ownerDocument;
    this.layer = doc.createElement("div");
    this.layer.className = "evowiki-lecture-ink";
    this.layer.setAttribute("aria-hidden", "true");
    this.dot = doc.createElement("div");
    this.dot.className = "evowiki-lecture-dot";
    this.dot.hidden = true;
    this.layer.append(this.dot); container.append(this.layer);
    this.observer = new ResizeObserver(this.schedule);
    this.observer.observe(observed);
    this.observer.observe(container);
    observed.addEventListener("load", this.schedule, true);
  }

  private readonly schedule = (): void => {
    if (!this.frame) this.frame = window.requestAnimationFrame(() => { this.frame = 0; this.render(true); });
  };

  set(targets: readonly HTMLElement[], writing: readonly HTMLElement[] = []): void {
    this.targets = targets; this.writing = writing; this.render();
  }

  private render(reflow = false): void {
    const rects = targetRects(this.targets, this.container), key = JSON.stringify(rects);
    if (reflow && key === this.drawn) return;
    this.drawn = key;
    const run = ++this.run;
    this.animations.forEach((a) => a.cancel()); this.animations = [];
    this.layer.querySelectorAll(".evowiki-lecture-mark").forEach((e) => e.remove());
    this.dot.hidden = true;
    void this.trace(rects, run);
  }

  private async trace(rects: readonly InkRect[], run: number): Promise<void> {
    await Promise.allSettled(this.writing.flatMap((el) => el.getAnimations()).map((a) => a.finished));
    for (const r of rects) {
      if (run !== this.run) return;
      const line = this.container.ownerDocument.createElement("div"), timing = { duration: r.w / PX_PER_MS, easing: "linear" };
      const at = (x: number): string => `translate(${x}px,${r.y + r.h + 2}px)`;
      line.className = "evowiki-lecture-mark";
      Object.assign(line.style, { left: `${r.x}px`, top: `${r.y + r.h + 1}px`, width: `${r.w}px` });
      this.layer.append(line);
      this.dot.hidden = false;
      this.dot.style.transform = at(r.x + r.w);
      const drawing = line.animate([{ transform: "scaleX(0)" }, { transform: "scaleX(1)" }], timing);
      this.animations.push(drawing, this.dot.animate([{ transform: at(r.x) }, { transform: at(r.x + r.w) }], timing));
      await drawing.finished.catch(() => undefined);
    }
  }

  destroy(): void {
    ++this.run;
    this.animations.forEach((a) => a.cancel());
    window.cancelAnimationFrame(this.frame);
    this.observer.disconnect();
    this.observed.removeEventListener("load", this.schedule, true);
    this.layer.remove();
  }
}
