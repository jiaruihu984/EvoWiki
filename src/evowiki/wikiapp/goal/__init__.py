"""Goal flow (big-goal design; S1 「定目标」): a goal is one S1
call (goals/blocks.py) → a goal map of a few blocks → adaptive diagnosis rounds → the blocks are
entered one at a time.

- `plan_goal_blocks`: S1, one call: the blocks and the goal record (the learner's words, his
  limits, each block's covers / level / whether to diagnose it / his words about it). The chat's
  `new_goal` shows them as a card the learner edits and confirms. A 读懂 goal's S1 also plans its
  reading units (`BlocksResult.reading`); it is made by the reading flow
  (wikiapp/reading.py), never here.
- `create_goal_from_blocks`: the map from the blocks (no further call): the blocks are the
  top-level regions with no members, the record on `GoalMap` / `MapNode`, then the opening round
  about the blocks. A round with questions is
  stored as a draft; with none the goal finishes at once.
- `answer_check`: a round is the KST pick only (goals/probe, goals/kst: the node and
  the cell; no model call); the assistant asks it in the chat (`ask_check`) and his answer becomes
  evidence on that cell (self-report weak, typed `self`; quiz strong), then the next pick or the
  end. Each answered question and, at the end, each node's decision with its source go to the map
  log. `stop_draft`: the user's 「够了，开始学」.
- finish: a map draft → the map (a region K shows learned is skipped: `regions.block_known`, read
  from K every time, never stored on the map); a region draft → that region's (or point's)
  learning path. A draft from before S1 (fixed questions, or no map) is refused (OLD_DRAFT).
- `enter_region` (on-demand decomposition): entering any node of the map
  splits a non-atomic one ONE level (scoped intake@v32: its own level's covers, the blocks above
  it, the map's limits, his words about it) or shows the parts it already has, and plans
  nothing; opening a point (atomic) diagnoses only it and its unlearned prerequisites when K has
  no evidence on them (none for a block not to diagnose), then plans its path, which hangs on
  that map node (`_open_point`).
  The 学习路径 card's edits are wikiapp/map_edits.py; `draft_status` reads a draft back (GET).

One kind of node (unified node graph; plans T4, T8): a region is a graph node that
has children, and its members are its knowledge points (grey until there is evidence). The intake
of an entered block sees the whole graph — every node with its parents and parts, its
prerequisites with their phrases, what K has evidence for (`_graph_relations`, `_topics`,
`_annotations`) — writes nodes and relations with phrases, and reuses ids at any level, so one
thing is one node everywhere. Goal creation writes the graph in the same commit as the map
(`GraphSaved(action="goal_nodes")`); every node is a K concept (`nodes.ksync`), so a region holds
direct evidence of its own next to its members'.
Nothing K had evidence for before the draft, nothing the description already said
(`Draft.described`) and nothing answered earlier in the draft is asked about again (goals/probe);
a region not entered whose every cell K puts at likely or above is known and skipped
(`regions.block_known`: K is the only source); entering a region only
starts learning it (`expanded`) and plans its pages, with no re-diagnosis of evidenced members: a
member the map's opening diagnosis decided from an answer (a quiz, a self-report, K), also one
decided only by inference through the prerequisites, keeps that decision as it is
(`_opening_decisions`, 有证据就不再问; teaching corrects it); only members with no answer at all may
be asked.
The diagnosis's prior (probe@v5): the intake gap identifier's level + confidence per concept and
region (`Draft.levels`, `_levels`; a region draft takes the opening's levels of its members).

Which question to ask, when to stop and what to teach in this draft is the KST algorithm's call
(goals/probe; whether a block is known afterwards is K's);
how many concepts and pages is the model's (goals/path); code refuses only what cannot work. K is written as soon as evidence exists."""
