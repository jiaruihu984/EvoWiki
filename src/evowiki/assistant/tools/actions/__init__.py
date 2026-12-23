"""The assistant's action tools: every change goes
through the Bot action ledger, so the chat card and 参数's row are ONE record.

- Drafts. A structure / page / path / graph / rule tool proposes a DRAFT: `ledger.propose(...,
  level="ask")` with `content["confirm"] = True`. Nothing changes until the learner confirms (the
  plugin approves it, with an edited page list as `draft` when he changed it); cancel = reject.
- Suggestions. `make_cards` / `fix_card` / `drop_card` / `postpone_reviews` / `mark_source_use` are scope `suggestion`
  (level `auto`): the row is recorded and executed at once (still undoable).
- Settings. `bot_settings` runs at once (propose approved_now + approve; the `preference` level is
  fixed `auto_undo`) and is undoable. `set_exemplar` (a 样板页, scope `teaching_params`) runs the
  same way: the learner's own request in the chat is the click the settings button was.
- Freshness tokens. path_edit / page_split / page_new-with-path carry `path_seen`
  (`path_fingerprint`), graph actions `graph_seen` (`graph_fingerprint`); the executors refuse a
  row without them.
- Idempotency. The key is `assistant:<workflow>:<step>` (`agent.durable.step_key`) inside a durable
  turn, `assistant:<session>:<uuid>` outside one. A replayed step finds its row: a draft the learner
  already edited (a new content hash, `EffectConflict`) is returned as it is now, never an error.
- Goal blocks (chat-first blocks). `new_goal` for a goal to learn runs the blocks
  calls itself (`wikiapp.goal.plan_goal_blocks`, the learner's metered gateway) and proposes the
  blocks draft (`content["blocks"]` + the card's `pages`, `session_id`); `edit_goal_blocks`
  applies the learner's chat edits to the session's latest blocks draft as a NEW draft, the old
  one rejected with detail `replaced` in the same transaction (`Plan.replaces`). 读懂这篇 runs S1's understand mode the same way (`_reading_plan`): the
  draft has the prerequisite `blocks` (edited by `edit_goal_blocks`) and the `reading` plan, whose
  units `edit_reading` merges / skips / restores the same replacing way (no model call; only
  before confirm — a confirmed reading's units change through /wiki/readings).
- Bad arguments (unknown page / cell / node / path) are `fail(...)`: nothing is written.
- The result's `action` card is what the loop turns into the `action` event; the model's text
  claiming a change without a tool result shows no card."""
