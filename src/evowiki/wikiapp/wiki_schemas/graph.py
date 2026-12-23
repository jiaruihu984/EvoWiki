from typing import Literal

from pydantic import BaseModel, Field

from evowiki.goals.contracts import Band

from .common import _In
from .goals import ReadingOut
from .paths import PathItemOut
from .sources import GoalSourceOut

# ---- the node graph ----
RelationKind = Literal["part_of", "prerequisite", "recommended", "kind_of", "related"]
ShareBand = Literal["known", "shaky", "gap", "none"]                # likely counts as known


class GraphNodeOut(BaseModel):
    """One node of the graph. `direct`: shares per band of the node's own cells; `aggregate`: of
    every part_of descendant's cells; `mix`: both, direct cells weighted 2:1 ({} = no cells,
    else the shares sum to 1); `band` from the weighted score. `parents`: ALL part_of parents;
    `evidence`: direct evidence lines in plain words (quiz results, the learner's words);
    `kind`: the kind_of phrase (「一种分类模型」) or ""; `x`, `y` stable in [-1, 1];
    `can_split`: the node has no children (看不懂 can split it)."""

    id: str
    name: str
    definition: str
    band: Band
    mix: dict[Band, float]
    direct: dict[Band, float]
    aggregate: dict[Band, float]
    parents: list[str]
    evidence: list[str]
    kind: str
    x: float
    y: float
    can_split: bool


class RelationOut(BaseModel):
    """part_of: `src` is a part of `dst`; prerequisite: `src` is strictly required before `dst`;
    recommended: `src` helps understanding `dst` (not necessary); `phrase`: one line; `verified`:
    the edge was checked (only a verified prerequisite feeds inference and hard ordering); `split`:
    a part_of made by 看不懂 (`nodes.ops.split`): the cloud grows `src` out of `dst` (a topic's or
    a goal's parts are drawn in their own groups)."""

    kind: RelationKind
    src: str
    dst: str
    phrase: str
    verified: bool
    split: bool


class GroupOut(BaseModel):
    """A group of the graph (level 1 fine, level 2 coarse): a goal and its blocks (`map_id`), else an automatic
    group of the points on no goal; `members`: node ids (a point on two goals is in a block of each); `parent`: the
    level-2 group of a level-1 group; `x`, `y`: the centroid of its members; `at`: a top group's
    place among the top groups in [-1, 1] (similar groups near each other, `wikiapp.group_places`;
    None for a level-1 group inside a level-2 one, or when there is one top group)."""

    id: str
    level: Literal[1, 2]
    name: str
    summary: str
    members: list[str]
    parent: str | None
    x: float
    y: float
    at: tuple[float, float] | None = None
    map_id: str | None = None
    # a point on an earlier goal too: where its further dot stands in this block, world position by point id
    copies: dict[str, tuple[float, float]] = {}


class GoalPathOut(BaseModel):
    """One of a goal's paths: a goal split on demand has one per point or block opened."""
    path_id: str
    name: str                # the map node it hangs on
    path: list[PathItemOut]


class GoalOut(BaseModel):
    """One goal: its node subset, the share bar (sums to 1; all 0 without nodes), its path as
    shown (`path_id` None and `path` [] when it has none)."""
    __module__ = __package__  # Keep the original qualified OpenAPI component name.


    map_id: str
    goal: str                # the learner's own sentence (shown as a tooltip)
    name: str                # the goal's topic: the intake target node's name, else its short title
    nodes: list[str]
    shares: dict[ShareBand, float]
    path_id: str | None
    path: list[PathItemOut]
    paths: list[GoalPathOut] = []            # all its paths, in the map's order (`path` is the last planned)
    sources: list[GoalSourceOut] = []
    reading: ReadingOut | None = None        # a 读懂 goal's units


class DomainOut(BaseModel):
    """A broad domain over top groups whose subjects are close (`wikiapp.group_domains`); `kids`: their group ids."""

    id: str
    name: str
    summary: str
    kids: list[str]


class GraphOut(BaseModel):
    nodes: list[GraphNodeOut]
    relations: list[RelationOut]
    groups: list[GroupOut]
    goals: list[GoalOut]
    domains: list[DomainOut] = []


class GraphBlockIn(_In):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(max_length=400)
    scope: str = Field(default="", max_length=4000)


class GraphPlacesIn(_In):
    """POST /wiki/graph/places: a new goal's blocks, confirmed or not (学点新的 draws them on his map)."""

    blocks: list[GraphBlockIn] = Field(max_length=200)


class GraphPlacesOut(BaseModel):
    """Where his top groups and the blocks stand, similar ones near (`wikiapp.group_places`, [-1, 1]), and each block's
    links to what is nearest it. Read only; no LLM (a local embedder)."""

    places: dict[str, tuple[float, float]]
    links: list[tuple[str, str]]


class SplitIn(_In):
    """POST /wiki/nodes/{id}/split (看不懂 / 继续拆细): optional; `words` = the learner's own
    words; `map_id`: the goal map it was split from (its children go on that map only);
    `reason`: confused (看不懂, the default) or requested (继续拆细)."""

    words: str | None = Field(default=None, max_length=2000)
    map_id: str | None = Field(default=None, max_length=200)
    reason: Literal["confused", "requested"] = "confused"


class SplitOut(BaseModel):
    """The new children (ids, in the model's order) and the graph to redraw. `kept`: the node was
    left whole (no children; one line to the learner why — e.g. 看不懂 needs another way of
    explaining, not smaller parts); "" when split."""

    children: list[str]
    graph: GraphOut
    kept: str = ""
