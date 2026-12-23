"""The reading assistant's turn loop: model → tool calls → results → model,
streamed as `AssistantEvent`s and logged append-only to the session. The history is bounded by
`maintain` (session compaction) and never trimmed silently; a history over the hard cap
fails the turn.

Permission by side effect: read tools run and are shown once done (the tool line: 读了「…」),
network tools run and are shown
(`tool_start` / `tool_end`), propose tools only ever raise a proposal — nothing in this module
applies one. At most `MAX_TOOL_CALLS` tool executions per turn; after that the model is asked
with `tool_choice="none"`, and a model that still calls tools fails the turn (`tool_limit`).

A question is evidence through the assistant's own `record_evidence` tool (no observer
call after the answer): what it wrote this turn is logged once as an `observed` entry and streamed
as one `observed` event, on the success path (after the answer) and on the error path (before the
error event) alike. When the client disconnects (the generator is closed) a turn that had not
answered yet is logged as `turn_error` code "cancelled" (a log-only code). The answer is logged
before its last text streams. The last event is always `done` or `error`.

Text (S3 live run): only a model call that calls no tool writes the
answer; the text of a call that goes on to call tools is the model's narration between rounds
(「我需要先载入拆页的技能……」) and is never shown or logged as the answer (a streamed piece of it
is taken back with an empty `TextDelta` at its position). A tool result's `lead` is the turn's
text too. Each committed piece goes out as one `TextDelta(at=...)` (pieces joined by a blank
line); the logged answer is that joined text (a blank last call is the gateway's error). With a `live` source (the durable
runner), each model call also streams its text while it is generated to a sink made by
`live(base_index, base_at, prefix)`: `base_index` = the position its committed `TextDelta` will
take among this generator's events, `base_at` = its character position in the answer. A model call
that breaks off after streaming some text ends the turn with that text (`TextDelta`) and an
`ErrorEv(interrupted=True)`.

Attachments (`assistant.attachments`): after the question is logged, the
session's attachments are planned for this turn - each stays in the user message it came with,
every turn's user message starts with the statement of what the model got. A picture the turn's
model cannot see directly is transcribed by the explicitly configured `vision` role
(`VisionTranscriber`) into a fenced `<image_transcript>` block, keeping the main assistant model
and multi-turn prompt cache intact; without a configured `vision` role, the turn fails closed with
`needs_vision`. A message with only attachments asks the model (code-built) what the attachment is.

A question to the learner (ask_user, any pausing tool: agent.loop `Paused`) ends the turn: the
`ask` event (its card), the answer so far logged with `paused` (session.PendingAsk), `done`.
Nothing waits. His next message (`resumes`: a chat message without attachments or a quote; a
learn_goal or one with files is a new request and drops the question) is a turn that resumes that
run: the history up to the turn that asked, then the paused run's own messages, his message as
the paused call's result (the tool's `resume`), and the run goes on in this turn. A later turn's
history shows the question as the end of that answer (`ASKED_NOTE`) and his message as the next
turn; a question never answered stays asked, nothing answers it for him.

Stop (`SessionStore.request_stop`, the chat's stop button): the turn ends itself. A model call in
flight is cut (`cancel_scope`: `stop` for the running process, a poll of the store after a restart);
before each model call and each tool it reads the request as a recorded step, so a replay takes the
same way. A tool already running finishes: its effect stays, its card goes out, nothing starts after
it. The text out by then, what the cut call streamed included, is logged as an `assistant` entry with
`stopped` and the turn ends with `Done(stopped=True)`, never an error. That entry is in this session's
next history as it stands with `STOPPED_NOTE` after it (the same bytes in every later turn, so the
cached prefix holds) and in no memory: no episode (`index_turn`), no consolidation, no compaction
summary (which may reach the next session). A restart cannot run a stopped turn again: the request
is durable and an ended workflow is not recovered."""
