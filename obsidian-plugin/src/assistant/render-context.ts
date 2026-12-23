/** What the assistant renderer's views share: the actions and hooks it was given, the root, the thread and the composer
 *  slot, the turns' kept rows and bodies, and the views themselves (each view reaches another one through here). */
import { el } from "../ui/ew";
import type { AssistantState } from "./controller";
import type { RatingRow } from "./rating-row";
import type { LiveAnswer } from "./render-shared";
import type { AssistantActions, RenderHooks } from "./render";
import { HeadView } from "./render-history";
import { ThreadView } from "./render-thread";
import { TurnView } from "./render-turn";
import { CardView } from "./render-cards";
import { ComposerView } from "./render-composer";

export interface MountedVisual {
  card: HTMLElement;
  titleEl: HTMLElement;
  insertBtn: HTMLButtonElement | null;
  mountHost: HTMLElement;
  noteEl: HTMLElement | null;
  markup: string;
  mounted: boolean;
  fallback: string;
  status: "idle" | "inserting" | "inserted" | "error";
}

export class RenderContext {
  readonly root = el("div", "asst");
  readonly thread = el("div", "thread");
  readonly composer = el("div", "composer");
  /** The turn that draws 「帮我复习」's card. */
  reviewTurn: string | null = null;
  reviewTick = 0;
  lastState!: AssistantState;
  /** Each finished answer's rating row, kept across rebuilds of its turn (repainted in place, never rebuilt). */
  readonly rows = new Map<string, RatingRow>();
  readonly liveAnswers = new Map<string, LiveAnswer>();
  /** Finished answers' rendered bodies (`turn id|start`): a rebuilt turn reuses them, so its Markdown never blinks back to plain text. */
  readonly doneBodies = new Map<string, { text: string; body: HTMLElement }>();
  /** Active sandboxed EvoUI visual preview mounts (`turnId|visualId` -> dispose fn). */
  readonly visualDisposers = new Map<string, () => void>();
  /** Cached EvoUI visual preview cards (`turnId|visualId`) reused across streaming text updates without recreating the iframe. */
  readonly visualMounts = new Map<string, MountedVisual>();
  /** Whether the thread follows its end: false once he scrolls up, true again at the bottom. */
  stick = true;
  /** After a draft edit redraws the card: which control gets the focus back (a row, or the 加一页 box). */
  focusReq: { actionId: string; k: number | "add" | "rule"; start?: number; end?: number } | null = null;
  /** The card whose 加一页 box was just emptied by an add (its redraw must not bring the text back). */
  added: string | null = null;
  /** The page the assistant is on (the active note's), for the materials draft card. */
  activePage: string | null = null;

  readonly headView: HeadView;
  readonly threadView: ThreadView;
  readonly turnView: TurnView;
  readonly cardView: CardView;
  readonly composerView: ComposerView;

  /** `inputId`: the composer's textarea id (unique per renderer, even with two panels open). */
  constructor(readonly actions: AssistantActions, readonly hooks: RenderHooks, inputId: string) {
    this.headView = new HeadView(this, inputId);
    this.threadView = new ThreadView(this);
    this.turnView = new TurnView(this);
    this.cardView = new CardView(this);
    this.composerView = new ComposerView(this, inputId);
  }

  disposeVisual(key: string): void {
    this.visualMounts.delete(key);
    const fn = this.visualDisposers.get(key);
    if (!fn) return;
    this.visualDisposers.delete(key);
    try { fn(); } catch { /* ignore frame cleanup errors */ }
  }

  disposeVisuals(): void {
    for (const key of new Set([...this.visualDisposers.keys(), ...this.visualMounts.keys()])) this.disposeVisual(key);
  }
}
