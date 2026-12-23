/**
 * StarMapStore: holds the current StarMap (学点新的's existing map). Reading happens only on `refresh()`. The StarMap is
 * treated as immutable; the cloud lays it out itself (graph/sigma-cloud.ts).
 */
import type { CatalogOut, KGridOut } from "../schema";
import { LoadStore, type LoadState } from "./load-store";
import { buildStarMap, type GoalMembership, type StarMap } from "./starmap-model";

export interface StarMapData { k: KGridOut; catalog: CatalogOut | null; goals: GoalMembership }
/** Where the data comes from (the wiki controller supplies it; tests supply fakes). */
export interface StarMapSource {
  load(): Promise<StarMapData>;
  /** The server cannot be reached right now. */
  isOffline(): boolean;
  /** The demo (fake data). */
  readonly demo: boolean;
}

interface StarMapState extends LoadState {
  map: StarMap | null;
  goals: { id: string; name: string }[];
}

const INITIAL: StarMapState = { status: "idle", map: null, goals: [], stale: false, offline: false };

export class StarMapStore extends LoadStore<StarMapState> {
  constructor(private readonly source: StarMapSource) { super(INITIAL, () => source.isOffline()); }

  get demo(): boolean { return this.source.demo; }

  protected hasData(s: StarMapState): boolean { return s.map !== null; }

  /** Reads K and the catalog. A failure keeps the previous map (stale) or, without one, becomes the error state. */
  protected async read(): Promise<StarMapState> {
    const data = await this.source.load();
    const map = buildStarMap(data.k, data.goals);
    const present = new Set(map.nodes.flatMap((n) => n.goalIds));
    return {
      status: "ready", map, stale: false, offline: false,
      goals: data.goals.goals.filter((g) => present.has(g.id)).map((g) => ({ id: g.id, name: g.name })),
    };
  }
}
