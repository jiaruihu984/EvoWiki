/** What LearnView's parts share: its host, the flow (or the chat's run) it shows, the panel's DOM and edit state, the
 *  cloud, and the parts themselves (each part reaches another one through here, never through the view). */
import type { CloudColors } from "../colors";
import type { GraphCloudHandle } from "../graph/sigma-cloud";
import type { Scene } from "../graph/scene";
import type { GraphStore } from "../graph/store";
import type { StreamProgress } from "./page-progress";
import type { LearnScene } from "./learn-scene";
import type { LearnFlow } from "./learn-flow";
import type { MatCard } from "./learn-view-shared";
import type { LearnHost, LearnRun } from "./learn-view-ports";
import { LearnPanel } from "./learn-view-panel";
import { LearnCloud } from "./learn-view-cloud";
import { PageRows } from "./learn-view-pages";
import { GoalMaterials } from "./learn-view-materials";
import { PathCards } from "./learn-view-path";
import { ReadingCard } from "./learn-view-reading";

export class LearnContext {
  flow: LearnFlow | null = null;
  /** The chat's goal run shown (its flow is the run's, never disposed here); null: this view's own flow (the form, the blocks). */
  run: LearnRun | null = null;
  /** A block's page cards: what /wiki/writes said per page, which pages were asked, the next read (page-progress.ts). */
  enteredAt = 0;
  /** Pages the wiki controller is streaming (or streamed) here: their own sections done / all, ahead of /wiki/writes. */
  pgStream = new Map<string, StreamProgress>();
  unsub: (() => void) | null = null;
  cloud: GraphCloudHandle | null = null;
  /** The row last clicked in 学习路径: its block is the camera's centre, a point inside a block is lit; `pickFramed` the one framed. */
  picked: string | null = null;
  pickFramed: string | null = null;
  /** What the cloud draws now, and what it was drawn from. */
  scene: LearnScene | null = null;
  C: CloudColors | null = null;
  pendingTopic: string | null = null;
  pendingNew = false;
  /** The form 新建目标 asked for: it stays until he leaves it. */
  newAsked: LearnFlow | null = null;
  /** A run asked for before the view was built (showRun). */
  pendingRun: LearnRun | null = null;
  pendingMap: string | null = null;
  goalText = "";
  bgText = "";
  lastEntered: string | null = null;
  store: GraphStore | null = null;
  graphDirty = true;
  /** The existing map the cloud draws (null while it is being read). */
  kData: Scene | null = null;
  els: { root: HTMLElement; panel: HTMLElement; tip: HTMLElement; empty: HTMLElement; loading: HTMLElement } | null = null;
  mat: MatCard | null = null;
  /** The goal card's material slot and 开始 (redrawn in place by a progress tick). */
  matSlot: HTMLElement | null = null;
  startBtn: HTMLButtonElement | null = null;
  overLine: HTMLElement | null = null;
  /** The ⋯ menu that is open (`b:<region>` / `p:<row key>`), the row being renamed, the row being dragged. */
  menuKey: string | null = null;
  /** Stops placing the open menu (it is drawn again by every render); the focus goes into it when it was just opened. */
  menuStop: (() => void) | null = null;
  editKey: string | null = null;
  /** The drag-reorder instances on the panel's lists (destroyed when the panel is drawn again or closed). */
  readonly sorts: (() => void)[] = [];
  /** 加一块 / 加一页: what is typed (kept across redraws). */
  addText = { b: "", p: "" };
  /** The open branch of 学习路径 folded at this node (its row 收起); null: open down to the entered node. */
  collapsedAt: string | null = null;

  readonly panel = new LearnPanel(this);
  readonly cloudView = new LearnCloud(this);
  readonly pages = new PageRows(this);
  readonly materials = new GoalMaterials(this);
  readonly path = new PathCards(this);
  readonly reading = new ReadingCard(this);

  /** `saveLayout`: Obsidian keeps the view's state (the shown goal) in the workspace layout. */
  constructor(readonly host: LearnHost, readonly saveLayout: () => void) {}
}
