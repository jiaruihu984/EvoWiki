/**
 * Obsidian's additions to the DOM that the plugin calls (obsidian.d.ts: the window globals activeDocument, activeWindow,
 * createEl / createDiv / createSpan / createSvg / createFragment, and Node#instanceOf / doc / win, UIEvent#instanceOf /
 * targetNode). jsdom has none of them; with one window, each is the plain DOM call it stands for.
 */
type Info = string | { cls?: string | string[]; text?: string; attr?: Record<string, string | number | boolean | null> };

function apply<T extends Element>(el: T, o: Info | undefined, callback?: (el: T) => void): T {
  const info = typeof o === "string" ? { cls: o } : o ?? {};
  if (info.cls !== undefined) el.classList.add(...(Array.isArray(info.cls) ? info.cls : info.cls.split(" ").filter(Boolean)));
  if (info.text !== undefined) el.textContent = info.text;
  for (const [k, v] of Object.entries(info.attr ?? {})) if (v !== null && v !== false) el.setAttribute(k, v === true ? "" : String(v));
  callback?.(el);
  return el;
}

if (typeof window !== "undefined" && typeof Node !== "undefined") {
  const globals: Record<string, PropertyDescriptor> = {
    activeDocument: { get: () => document },
    activeWindow: { get: () => window },
    createEl: { value: (tag: string, o?: Info, cb?: (el: HTMLElement) => void) => apply(document.createElement(tag), o, cb) },
    createDiv: { value: (o?: Info, cb?: (el: HTMLElement) => void) => apply(document.createElement("div"), o, cb) },
    createSpan: { value: (o?: Info, cb?: (el: HTMLElement) => void) => apply(document.createElement("span"), o, cb) },
    createSvg: { value: (tag: string, o?: Info, cb?: (el: SVGElement) => void) => apply(document.createElementNS("http://www.w3.org/2000/svg", tag), o, cb) },
    createFragment: { value: (cb?: (f: DocumentFragment) => void) => { const f = document.createDocumentFragment(); cb?.(f); return f; } },
  };
  for (const target of new Set<object>([globalThis, window])) {
    for (const [name, d] of Object.entries(globals)) Object.defineProperty(target, name, { ...d, configurable: true });
  }
  const instanceOf = { value(this: object, type: abstract new (...a: never[]) => unknown) { return this instanceof type; }, configurable: true };
  Object.defineProperties(Node.prototype, {
    instanceOf,
    doc: { get(this: Node) { return this.ownerDocument ?? this; }, configurable: true },
    win: { get(this: Node) { return (this.ownerDocument ?? (this as Document)).defaultView; }, configurable: true },
  });
  Object.defineProperties(UIEvent.prototype, {
    instanceOf,
    targetNode: { get(this: UIEvent) { return this.target instanceof Node ? this.target : null; }, configurable: true },
  });
}
