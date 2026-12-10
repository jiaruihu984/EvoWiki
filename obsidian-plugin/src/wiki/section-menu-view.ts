/**
 * Obsidian glue for the section heading parts and the 「⋯」 menu (logic in section-menu.ts): the Reading-view
 * post-processor, the Live Preview decoration (a CM6 widget at the end of each matching `##` line) and the demo's own
 * menu (app.js sectionMenu: `div.ew-menu` role=menu under the button). main.ts only registers these. Both views read the
 * note's own text (the post-processor's section info, the editor's document); nothing is written.
 */
import { RangeSetBuilder, StateEffect, type Extension } from "@codemirror/state";
import { Decoration, type DecorationSet, EditorView, ViewPlugin, type ViewUpdate, WidgetType } from "@codemirror/view";
import { editorLivePreviewField, type MarkdownPostProcessorContext, MarkdownRenderChild } from "obsidian";
import { el } from "../ui/ew";
import { WIKI_COPY } from "./copy";
import { openMenuAt } from "../ui/floating";
import {
  createHeadingParts, type KnownRef, knownMenu, knownRefAt, type HeadingRef, type MenuEntry, menuKey, mountSectionMenu, noteHeadings, docHeadings, type OpenMenu, runSectionAction, sectionMenu,
  type SectionHub, type SectionSource,
} from "./section-menu";
import { belowBlock, endLineTo, hasStart, ownedNote } from "./note-doc";

/** The open menu (one at a time, as app.js closeMenu removes every `.menu`). */
let openOne: { layer: HTMLElement; anchor: HTMLElement; off: () => void } | null = null;

/** app.js closeMenu: removes the menu and sets its button back to aria-expanded=false. */
export function closeSectionMenu(): void {
  const o = openOne;
  if (o === null) return;
  openOne = null;
  o.off();
  o.layer.remove();
  o.anchor.setAttribute("aria-expanded", "false");
}

/**
 * The element the menu is positioned in (app.js `$("view")`): the leaf's `.view-content`, which does not scroll with the
 * note, else the nearest preview / editor, else the body.
 */
function viewOf(anchor: HTMLElement): HTMLElement {
  return anchor.closest<HTMLElement>(".view-content") ?? anchor.closest<HTMLElement>(".markdown-preview-view, .cm-editor") ?? anchor.ownerDocument.body;
}

/**
 * app.js sectionMenu: a second click on the open menu's button closes it; otherwise `div.ew-menu` role=menu with the
 * entries in order (标记 / hr / 锁定), disabled ones with title 请先解除锁定 when locked; placed
 * where app.js puts it (ui/floating.ts). The focus moves to its first item; arrow keys, Home, End move it; a click
 * outside or Esc closes it.
 */
export const openSectionMenu: OpenMenu = (button, from, ref) => { showMenu(button, from, () => sectionMenu(from.state, ref)); };

/** The menu of a 已掌握 callout (knownMenu), drawn and placed like the section menu. */
export function openKnownMenu(button: HTMLElement, from: SectionSource, ref: KnownRef): void {
  showMenu(button, from, () => knownMenu(from.state, ref));
}

function showMenu(button: HTMLElement, from: SectionSource, build: () => { sid: string; entries: MenuEntry[] } | null): void {
  const wasOpen = button.getAttribute("aria-expanded") === "true";
  closeSectionMenu();
  if (wasOpen) return;
  const m = build();
  if (m === null) return;
  button.setAttribute("aria-expanded", "true");
  const layer = el("div");
  layer.className = "ew ew-inline evowiki-menu-layer";
  const menu = el("div", "menu");
  menu.setAttribute("role", "menu");
  const item = (e: MenuEntry): void => {
    const b = el("button", "", e.title);
    b.type = "button";
    b.disabled = e.disabled;
    b.setAttribute("role", "menuitem");
    b.onclick = (ev) => { ev.stopPropagation(); closeSectionMenu(); void runSectionAction(from, m.sid, e.action); };
    menu.append(b);
  };
  const group = (g: MenuEntry["group"]): MenuEntry[] => m.entries.filter((x) => x.group === g);
  for (const e of group("mark")) item(e);
  if (group("more").length > 0) menu.append(el("hr"));
  for (const e of group("more")) item(e);
  layer.append(menu);
  const view = viewOf(button);
  view.append(layer);
  const close = (refocus: boolean): void => { closeSectionMenu(); if (refocus) button.focus(); };
  // app.js: left = the button's right − 190, 4px under it, kept inside the view; here it also flips above when there is
  // no room below and follows the button while the note scrolls (ui/floating.ts).
  const stop = openMenuAt(button, menu, close, true, { placement: "bottom-start", gap: 4, overhang: (w) => w - 190 });
  const doc = view.ownerDocument;
  const onClick = (ev: MouseEvent): void => { if (!menu.contains(ev.target as Node)) closeSectionMenu(); };
  const onKey = (ev: KeyboardEvent): void => { if (ev.key === "Escape") close(true); };
  doc.addEventListener("click", onClick);
  doc.addEventListener("keydown", onKey);
  openOne = { layer, anchor: button, off: () => { stop(); doc.removeEventListener("click", onClick); doc.removeEventListener("keydown", onKey); } };
}

/** Reading view: a `##` section of a wiki note gets its parts (tags, 「⋯」, 「正在写…」) in and after its heading. */
export function sectionMenuPostProcessor(hub: SectionHub, open: OpenMenu = openSectionMenu) {
  return (elm: HTMLElement, ctx: MarkdownPostProcessorContext): void => {
    const heading = elm.querySelector("h2");
    if (heading === null) return;
    const info = ctx.getSectionInfo(elm);
    const ref = info ? noteHeadings(info.text)?.byLine.get(info.lineStart) : undefined;
    if (ref === undefined) return;
    const child = new MarkdownRenderChild(elm);
    child.register(mountSectionMenu(heading, ref, hub, open));
    ctx.addChild(child);
  };
}

/**
 * A 已掌握 callout (`[!evowiki-known]`, a folded section) of a wiki note gets a 「⋯」 in its title with 取消已掌握, in Reading
 * view and Live Preview alike. Which callout it is is read from the note's text when it is drawn and on every hub
 * change: Reading view from the section info, Live Preview from the editor the callout sits in.
 */
export function knownMenuPostProcessor(hub: SectionHub, open: (b: HTMLElement, from: SectionSource, ref: KnownRef) => void = openKnownMenu) {
  return (elm: HTMLElement, ctx: MarkdownPostProcessorContext): void => {
    const callouts = [...(elm.matches(KNOWN_SEL) ? [elm] : []), ...elm.querySelectorAll<HTMLElement>(KNOWN_SEL)];
    for (const callout of callouts) {
      const title = callout.querySelector<HTMLElement>(":scope > .callout-title");
      if (title === null) continue;
      const ref = (): KnownRef | null => {
        const info = ctx.getSectionInfo(callout) ?? ctx.getSectionInfo(elm);
        if (info) return knownRefAt(info.text, info.lineStart);
        const editor = callout.closest<HTMLElement>(".cm-editor");
        const view = editor ? EditorView.findFromDOM(editor) : null;
        if (view === null) return null;
        let pos: number;
        try { pos = view.posAtDOM(callout); } catch { return null; }
        return knownRefAt(view.state.doc.toString(), view.state.doc.lineAt(pos).number - 1);
      };
      const b = el("button", "more", "⋯");
      b.type = "button";
      b.setAttribute("aria-haspopup", "menu");
      b.setAttribute("aria-expanded", "false");
      b.setAttribute("aria-label", WIKI_COPY.sectionMenu);
      b.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        const from = hub.current;
        const r = ref();
        if (from !== null && r !== null) open(b, from, r);
      };
      // The editor would put the cursor into the callout (its source) on a mouse down in it.
      b.onmousedown = (e) => { e.preventDefault(); e.stopPropagation(); };
      const host = el("span");
      host.className = "ew ew-inline evowiki-known-parts";
      const update = (): void => {
        const from = hub.current;
        const r = ref();
        const show = from !== null && r !== null && knownMenu(from.state, r) !== null;
        if (show && b.parentElement !== host) host.append(b);
        if (!show) b.remove();
      };
      title.append(host);
      update();
      // Live Preview draws the callout before it is in the editor: look again once it is.
      requestAnimationFrame(update);
      const child = new MarkdownRenderChild(callout);
      child.register(hub.subscribe(update));
      child.register(() => host.remove());
      ctx.addChild(child);
    }
  };
}

const KNOWN_SEL = '.callout[data-callout="evowiki-known"]';

/** Sent when the controller changes, so the decorations are rebuilt. */
const redraw = StateEffect.define<null>();

const cleanups = new WeakMap<HTMLElement, () => void>();

/** Live Preview: the same parts at the end of the heading line (「正在写…」 inline, as a span, inside the line). */
class PartsWidget extends WidgetType {
  constructor(readonly ref: HeadingRef, private readonly hub: SectionHub, private readonly open: OpenMenu) { super(); }
  override eq(o: PartsWidget): boolean {
    return o.ref.pageId === this.ref.pageId && o.ref.heading === this.ref.heading && o.ref.ordinal === this.ref.ordinal && o.hub === this.hub;
  }
  override toDOM(): HTMLElement {
    const parts = createHeadingParts(this.ref, this.hub, this.open);
    const host = el("span");
    host.className = "evowiki-heading-host";
    host.append(parts.inline);
    cleanups.set(host, this.hub.subscribe(() => parts.update()));
    return host;
  }
  override destroy(dom: HTMLElement): void { cleanups.get(dom)?.(); cleanups.delete(dom); }
  /** The editor leaves the button's clicks alone (no cursor move into the heading). */
  override ignoreEvent(): boolean { return true; }
}

/**
 * The decorations, and where the block's END line ends (null when the note was not parsed: no controller, Source mode,
 * or not a single v2 wiki note).
 */
interface Built { decorations: DecorationSet; endTo: number | null }
const NOTHING: Built = { decorations: Decoration.none, endTo: null };

/** Live Preview only (not Source mode): a widget at the end of every `##` line that matches a section of the open page. */
function decorations(view: EditorView, hub: SectionHub, open: OpenMenu): Built {
  const from = hub.current;
  if (from === null || !view.state.field(editorLivePreviewField, false)) return NOTHING;
  const doc = view.state.doc;
  const nh = docHeadings(doc);
  if (nh === null) return NOTHING;
  const b = new RangeSetBuilder<Decoration>();
  for (const [n, ref] of [...nh.byLine].sort((x, y) => x[0] - y[0])) {
    if (n + 1 > doc.lines || sectionMenu(from.state, ref) === null) continue;
    const line = doc.line(n + 1);
    b.add(line.to, line.to, Decoration.widget({ widget: new PartsWidget(ref, hub, open), side: 1 }));
  }
  return { decorations: b.finish(), endTo: endLineTo(doc) };
}

/** The controller as the menus see it: which controller, and menuKey of its state. */
const hubKey = (hub: SectionHub): [SectionSource | null, string] => [hub.current, hub.current ? menuKey(hub.current.state) : ""];

export function sectionMenuExtension(hub: SectionHub, open: OpenMenu = openSectionMenu): Extension {
  return ViewPlugin.fromClass(class {
    decorations: DecorationSet;
    /** The document may be a wiki note (it has a START line); other notes are never parsed. */
    private wiki: boolean;
    /** Where the END line ends, from the last parse (null: none); typing below it does not re-read the note. */
    private endTo: number | null = null;
    private seen: [SectionSource | null, string];
    private readonly unsub: () => void;
    constructor(view: EditorView) {
      this.wiki = hasStart(view.state.doc);
      this.seen = hubKey(hub);
      this.decorations = Decoration.none;
      this.rebuild(view);
      // A controller change redraws only a wiki note's editor, and only when what decides the menus changed (not on
      // streamed chunks, busy or connection changes; the widgets redraw their own parts).
      this.unsub = hub.subscribe(() => {
        const k = hubKey(hub);
        if (k[0] === this.seen[0] && k[1] === this.seen[1]) return;
        this.seen = k;
        if (this.wiki) view.dispatch({ effects: redraw.of(null) });
      });
    }
    update(u: ViewUpdate): void {
      let changed = false;
      if (u.docChanged) {
        if (this.wiki && this.endTo !== null && belowBlock(u.changes, u.startState.doc, u.state.doc, this.endTo)) {
          // Typing in 我的笔记: the same menus, only moved with the text (nothing above the edit moves).
          this.decorations = this.decorations.map(u.changes);
        } else {
          if (this.wiki) this.wiki = hasStart(u.state.doc);
          else u.changes.iterChangedRanges((_fa, _ta, fb, tb) => { if (!this.wiki && hasStart(u.state.doc, fb, tb)) this.wiki = true; });
          changed = true;
        }
      }
      const mode = u.startState.field(editorLivePreviewField, false) !== u.state.field(editorLivePreviewField, false);
      if (changed || mode || u.transactions.some((t) => t.effects.some((e) => e.is(redraw)))) this.rebuild(u.view);
    }
    private rebuild(view: EditorView): void {
      const r = this.wiki && ownedNote(view.state, hub) ? decorations(view, hub, open) : NOTHING;
      this.decorations = r.decorations;
      this.endTo = r.endTo;
    }
    destroy(): void { this.unsub(); }
  }, { decorations: (v) => v.decorations });
}
