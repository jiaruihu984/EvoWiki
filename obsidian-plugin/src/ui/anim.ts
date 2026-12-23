/** One-shot animations survive a re-render: a rebuilt node's CSS animations restart at 0, so they are moved to where they would be. */

/** Moves the CSS animations of `node` (and below) to `Date.now() - startedAt`; runs after the node is attached (a microtask). No getAnimations (jsdom): nothing. */
export function resumeAnimations(node: HTMLElement, startedAt: number): void {
  queueMicrotask(() => {
    if (!node.isConnected || typeof node.getAnimations !== "function") return;
    const t = Date.now() - startedAt;
    for (const an of node.getAnimations({ subtree: true })) an.currentTime = t;
  });
}

/** How long a one-shot animation counts as running after `at`. */
export const isFresh = (at: number, windowMs: number): boolean => Date.now() - at < windowMs;

/** The elements that loop (styles.css: spinner, breathing / typing dots, marching ants, the block being asked). */
const LOOPS = ".ew-spin, .ew-typing i, .ew-ws i, .ew-wline i, .ew-w i, .ew-ants rect, .ew-dot.ew-asking";

/**
 * Looping animations keep their phase across re-renders: a rebuilt spinner would restart at 0 and jump on every redraw,
 * so each loop added under `root` is put on the document's clock (all loops share one phase; a delay such as the typing
 * dots' stagger still applies on top). A MutationObserver runs before the next paint, so the new node never shows phase 0.
 */
export function phaseLockLoops(root: Node): () => void {
  const lock = (el: Element, now: number): void => {
    for (const an of el.getAnimations()) if (an.effect?.getComputedTiming().iterations === Infinity) an.currentTime = now;
  };
  const mo = new MutationObserver((records) => {
    // root's own document: right for a popout window, and still there after a test tears down the global one
    const now = root.doc.timeline?.currentTime;
    if (typeof now !== "number") return;
    for (const r of records) for (const n of r.addedNodes) {
      if (!(n.instanceOf(Element)) || typeof n.getAnimations !== "function") continue;
      if (n.matches(LOOPS)) lock(n, now);
      if (n.firstElementChild !== null && n.querySelector(LOOPS) !== null) for (const x of n.querySelectorAll(LOOPS)) lock(x, now);
    }
  });
  mo.observe(root, { childList: true, subtree: true });
  return () => { mo.disconnect(); };
}
