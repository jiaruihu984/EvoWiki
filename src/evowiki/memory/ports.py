"""What the assistant turn holds of the memory layer (`TurnDeps.memory`). Each call here fails
soft for the turn (a warning; the answer never fails because of memory) and is one recorded
step inside a durable workflow (`durable()`)."""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from evowiki.agent import durable
from evowiki.contracts.memory import MAX_TOPIC_LINES, visible_memory_generation
from evowiki.conversation.session import SessionInfo, SessionState, SessionStore
from evowiki.llm.chat import ChatMessage
from evowiki.memory import index
from evowiki.memory.files_store import MemoryFileStore
from evowiki.memory.markdown import normalize_slug, prepare_injection
from evowiki.memory.store import MemoryStore
from evowiki.retrieval.embed import Embedder

if TYPE_CHECKING:
    from evowiki.memory.recall import Recall
    from evowiki.memory.search import AuthorityOf, AutoMemory, UndoneOf

log = logging.getLogger(__name__)

MEMORY_PRIORITY_RULE = (
    "记忆冲突裁决优先级（必须严格遵守）：本轮用户显式指令 > 当前目标 topic.md > 全局 MEMORY.md。"
)


def render_memory_snapshot(
    files: MemoryFileStore | None,
    user_id: str,
    *,
    topic_slug: str | None = None,
    include_priority: bool = True,
) -> str:
    """Render a bounded `<memory_snapshot>` block from `MEMORY.md`, an optional current
    `topics/<slug>.md`, and the available topics index."""
    if files is None:
        return ""
    generation = visible_memory_generation(files, user_id)
    if generation is None:
        return ""
    mem = files.get(user_id, "MEMORY")
    topics = [f for f in files.list_files(user_id, kind="topic")]
    topic_rec = None
    if topic_slug:
        raw_slug = topic_slug.strip()
        if raw_slug and raw_slug.upper() != "MEMORY":
            try:
                norm_topic = normalize_slug(raw_slug)
            except ValueError:
                norm_topic = ""
            if norm_topic and norm_topic != "MEMORY":
                topic_rec = files.get(user_id, norm_topic)

    if mem is None and topic_rec is None and not topics:
        return ""

    parts: list[str] = []
    if mem is not None:
        view = prepare_injection(mem.content)
        if view.text:
            parts.append(view.text)
        if view.uninjected_notice:
            parts.append(f"[提示] {view.uninjected_notice}")
        if view.merge_diff:
            parts.append(f"[合并去重建议]\n{view.merge_diff.strip()}")

    if topic_rec is not None:
        tview = prepare_injection(topic_rec.content, max_lines=MAX_TOPIC_LINES)
        t_parts: list[str] = []
        if tview.text:
            t_parts.append(tview.text)
        if tview.uninjected_notice:
            t_parts.append(f"[提示] {tview.uninjected_notice}")
        if tview.merge_diff:
            t_parts.append(f"[合并去重建议]\n{tview.merge_diff.strip()}")
        if t_parts:
            t_label = (
                f"{topic_rec.slug}（{topic_rec.title}）"
                if topic_rec.title and topic_rec.title != topic_rec.slug
                else topic_rec.slug
            )
            parts.append(f"当前主题记忆（topics/{topic_rec.slug}.md — {t_label}）：\n" + "\n".join(t_parts))

    if topics:
        idx = "、".join(
            f"{t.slug}（{t.title}）" if t.title and t.title != t.slug else t.slug for t in topics[:20]
        )
        parts.append(f"可用主题记忆（需细节时用 read_memory 读取）：{idx}")

    if not parts:
        return ""
    body_parts = [MEMORY_PRIORITY_RULE, *parts] if include_priority else parts
    if visible_memory_generation(files, user_id) != generation:
        return ""
    return "<memory_snapshot>\n" + "\n".join(body_parts) + "\n</memory_snapshot>"


@dataclass(frozen=True)
class MemoryPorts:
    store: MemoryStore
    embedder: Embedder | None
    sessions: SessionStore
    # user id -> the Bot settings' zone (dates the learner gives / sees)
    timezone: Callable[[str], str] = field(default=lambda uid: "Asia/Shanghai")
    # (user id, concept ids) -> those K holds as KNOWN (read only); None: none known
    known_concepts: Callable[[str, Sequence[str]], frozenset[str]] | None = None
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    # history search: user id -> (preference / fact item -> its authority status); None: such
    # hits are labelled unchecked
    authority: "AuthorityOf | None" = None
    # what of a turn's actions he undid (memory/search.py); None: nothing to ask
    undone: "UndoneOf | None" = None
    new_id: Callable[[str], str] = field(default=lambda prefix: f"{prefix}_{uuid4().hex}")
    # (user id, item id) -> "committed" | "failed" | "not_found" | "elsewhere": forgetting one
    # item through a forget request (memory/forget.py); None: the store's own forget_item
    forget_item: Callable[[str, str], str] | None = None
    steps: bool = False               # True: each call is a durable step (durable())
    background_allowed: Callable[[str], bool] = field(default=lambda uid: True)
    # G5 canonical Markdown memory store (`MEMORY.md` + `topics/<slug>.md`); None = legacy only
    files: MemoryFileStore | None = None

    def memory_snapshot(
        self,
        user_id: str,
        *,
        topic_slug: str | None = None,
        include_priority: bool = True,
    ) -> str:
        """Bounded, epoch-frozen `<memory_snapshot>` block from `MEMORY.md`, optional current
        `topics/<slug>.md`, and topic directory. Returns empty string when `files` is unwired or
        user has no Markdown memory yet."""
        return render_memory_snapshot(
            self.files,
            user_id,
            topic_slug=topic_slug,
            include_priority=include_priority,
        )

    def durable(self) -> "MemoryPorts":
        return replace(self, steps=True)

    def _step(self, name: str, fn):
        return durable.step(name, fn) if self.steps else fn()

    def index_turn(self, *, info: SessionInfo, turn_index: int, user_message_id: str,
                   answer_message_id: str, user_text: str, answer_text: str,
                   concept_ids: Sequence[str], at: datetime) -> None:
        def run() -> None:
            index.index_turn(self.store, self.embedder, info=info, turn_index=turn_index,
                             user_message_id=user_message_id,
                             answer_message_id=answer_message_id, user_text=user_text,
                             answer_text=answer_text, concept_ids=concept_ids, at=at)
        try:
            self._step("assistant.memory.index", run)
        except Exception:
            log.warning("memory index failed for %s/%s", info.session_id, user_message_id,
                        exc_info=True)

    def rated(self, info: SessionInfo, entries: Sequence[Any], turn_id: str) -> None:
        """A rating of turn `turn_id` was stored: its episode carries it now
        (`index.reindex_feedback`). A warning on failure: the rating itself stands."""
        try:
            index.reindex_feedback(self.store, self.embedder, entries, user_id=info.user_id,
                                   session_id=info.session_id, turn_id=turn_id)
        except Exception:
            log.warning("memory feedback index failed for %s/%s", info.session_id, turn_id,
                        exc_info=True)

    def recall(self, *, info: SessionInfo, query: str, concept_ids: Sequence[str],
               state: SessionState, now: datetime,
               page_titles: Mapping[str, str] = {},
               live_from: int | None = None,
               auto_memory: "AutoMemory | None" = None,
               excluded_sources: frozenset[str] = frozenset()) -> "Recall":
        """The turn's recall message; NO_RECALL (warning) on any failure: the turn answers
        without it. One recorded step: a replay uses what the first run recalled."""
        from evowiki.memory.recall import NO_RECALL, Recall, recall_block

        def run() -> dict:
            known = (self.known_concepts(info.user_id, concept_ids)
                     if self.known_concepts is not None and concept_ids else frozenset())
            r = recall_block(self, info=info, query=query, page_id=info.page_id,
                             concept_ids=concept_ids, state=state, known_concepts=known,
                             now=now, page_titles=page_titles, live_from=live_from,
                             excluded_sources=excluded_sources, auto_memory=auto_memory)
            return {"message": None if r.message is None else r.message.model_dump(mode="json"),
                    "recalled": list(r.recalled)}
        try:
            raw = self._step("assistant.memory.recall", run)
        except Exception:
            log.warning("memory recall failed for %s", info.session_id, exc_info=True)
            return NO_RECALL
        msg = raw["message"]
        return Recall(None if msg is None else ChatMessage.model_validate(msg),
                      tuple(raw["recalled"]))
