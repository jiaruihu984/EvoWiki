"""Where deep refine reads the user's teaching spec and exemplar pages (`read_spec`).

`WikiSpecSource` reads R1's per-user spec: the effective spec (`wikiapp.teachspec.effective_spec`, the
virtual v1 when nothing is stored) or an old version from the event log (`wikiapp.teach.read_version`,
what RSI-B's gate compares). `refine_input` then keeps only the items in force for the page
(`teachspec.applicable`) — those are the rules the reviewer must judge and the ids the SectionLog records.

Exemplars come from `spec.exemplars`. A spec without any (R1's default v1 has none) falls back to the
bundled `default_exemplar.md`: a short original page that demonstrates the teaching method
(familiar way → problem made visible → plain-words idea → minimal example → step trace → formal terms →
transferable rule) on a tiny topic. It replaces a verbatim copy of the user's own exemplar, which carried
vault-only syntax (front matter, wiki links, embedded-html with a vault path); the method itself now lives
in `teach.standard`, and the compare experiment showed that calibration against a concrete page still
lifts the writing, so one is always supplied.

`page_items`: what he agreed for this page or its goal in the chat (an active page / goal `decision`
in memory, `assistant.tools.actions.RememberPreferenceTool` or consolidation): the page's writer
follows them like its spec items, under their memory item ids."""

from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any, Protocol

from evowiki.agent import durable
from evowiki.contracts.memory import (
    MEMORY_PRIORITY_RULE,
    MemoryFileReader,
    visible_memory_generation,
)
from evowiki.teach.contracts import MAX_ITEM_TEXT, Exemplar, SpecItem, TeachingSpec
from evowiki.wikiapp.repo import Repo, Snapshot

EXEMPLAR_PATH = Path(__file__).with_name("default_exemplar.md")


def _basic_slug(raw: str) -> str:
    cleaned = raw.strip().lower().replace("_", "-")
    return "-".join(part for part in cleaned.split() if part)


def match_topic_slug(
    files: MemoryFileReader | None,
    user_id: str,
    candidates: Sequence[str],
) -> str | None:
    """Resolve an existing `topics/<slug>.md` matching any candidate goal/domain/slug string."""
    if files is None:
        return None
    matcher = getattr(files, "match_topic_slug", None)
    if callable(matcher):
        return matcher(user_id, candidates)
    topics = files.list_files(user_id, kind="topic")
    if not topics:
        return None
    norm_cands: list[str] = []
    raw_cands: list[str] = []
    for raw in candidates:
        cleaned = (raw or "").strip()
        if not cleaned:
            continue
        raw_cands.append(cleaned.casefold())
        slug = _basic_slug(cleaned)
        if slug:
            norm_cands.append(slug)
    for t in topics:
        if t.slug in norm_cands or t.slug.casefold() in norm_cands:
            return t.slug
    for t in topics:
        title_cf = (t.title or "").strip().casefold()
        slug_cf = t.slug.casefold()
        for rc in raw_cands:
            if rc and (
                rc == slug_cf
                or (title_cf and (rc == title_cf or title_cf in rc or rc in title_cf))
            ):
                return t.slug
    return None


def render_memory_snapshot_for_user(
    files: MemoryFileReader | None,
    user_id: str,
    *,
    topic_slug: str | None = None,
    include_priority: bool = True,
) -> str:
    """Render `<memory_snapshot>` via `MemoryFileReader.render_snapshot`, with a pure fallback
    for lightweight test stubs."""
    if files is None:
        return ""
    renderer = getattr(files, "render_snapshot", None)
    if callable(renderer):
        return renderer(
            user_id,
            topic_slug=topic_slug,
            include_priority=include_priority,
        )
    mem = files.get(user_id, "MEMORY")
    topics = files.list_files(user_id, kind="topic")
    topic_rec = None
    if topic_slug:
        raw_slug = topic_slug.strip()
        if raw_slug and raw_slug.upper() != "MEMORY":
            topic_rec = files.get(user_id, raw_slug)
    if mem is None and topic_rec is None and not topics:
        return ""
    parts: list[str] = []
    if mem is not None and mem.content.strip():
        parts.append(mem.content.strip())
    if topic_rec is not None and topic_rec.content.strip():
        t_label = (
            f"{topic_rec.slug}（{topic_rec.title}）"
            if topic_rec.title and topic_rec.title != topic_rec.slug
            else topic_rec.slug
        )
        parts.append(f"当前主题记忆（topics/{topic_rec.slug}.md — {t_label}）：\n{topic_rec.content.strip()}")
    if topics:
        idx = "、".join(
            f"{t.slug}（{t.title}）" if t.title and t.title != t.slug else t.slug for t in topics[:20]
        )
        parts.append(f"可用主题记忆（需细节时用 read_memory 读取）：{idx}")
    if not parts:
        return ""
    body_parts = [MEMORY_PRIORITY_RULE, *parts] if include_priority else parts
    return "<memory_snapshot>\n" + "\n".join(body_parts) + "\n</memory_snapshot>"


class SpecSource(Protocol):
    def spec(self, snap: Snapshot, version: int | None = None) -> TeachingSpec:
        """The user's teaching spec; `version` None = the current one. LookupError: unknown version."""
        ...

    def page_items(self, snap: Snapshot, page_id: str) -> tuple[SpecItem, ...]:
        """The agreements in force for this page only (its page and goal decisions)."""
        ...

    def memory_snapshot(self, snap: Snapshot, page_id: str) -> str:
        """Unified `<memory_snapshot>` (`MEMORY.md` + current goal `topics/<slug>.md` + priority)."""
        ...


class OnlySpec:
    """A `SpecSource` that serves one spec, whatever version is asked for (a dry run under a given
    spec: RSI-B's Gate rewriter, harness replays)."""

    def __init__(self, spec: TeachingSpec, *, memory: SpecSource | None = None):
        self._spec = spec
        self._memory = memory
        self.memory_files = getattr(memory, "memory_files", None)

    def spec(self, snap: Snapshot, version: int | None = None) -> TeachingSpec:
        return self._spec

    def page_items(self, snap: Snapshot, page_id: str) -> tuple[SpecItem, ...]:
        return ()

    def memory_snapshot(self, snap: Snapshot, page_id: str) -> str:
        return self._memory.memory_snapshot(snap, page_id) if self._memory is not None else ""


@cache
def default_exemplar() -> Exemplar:
    return Exemplar(exemplar_id="ex_default_method", kind="wiki_page",
                    ref="bundled:teaching-method", title="讲法样板：贝叶斯定理",
                    text=EXEMPLAR_PATH.read_text(encoding="utf-8"))


def with_exemplar(spec: TeachingSpec) -> TeachingSpec:
    """`spec`, with the bundled exemplar when it has none of its own."""
    return spec if spec.exemplars else spec.model_copy(update={"exemplars": (default_exemplar(),)})


class WikiSpecSource:
    """`memory`: the legacy memory store page agreements are read from (None: a page has none).
    `memory_files`: canonical Markdown memory store (`MEMORY.md` + `topics/<slug>.md`)."""

    def __init__(
        self,
        repo: Repo,
        memory: Any = None,
        memory_files: MemoryFileReader | None = None,
    ):
        self._repo = repo
        self.memory = memory
        self.memory_files = memory_files

    def page_items(self, snap: Snapshot, page_id: str) -> tuple[SpecItem, ...]:
        if self.memory is None:
            return ()
        from evowiki.wikiapp.progress import goal_of_page
        scopes = {("page", page_id)}
        if (goal := goal_of_page(snap.state, page_id)) is not None:
            scopes.add(("goal", goal))

        def read() -> list[dict[str, str]]:
            return [{"item_id": it.item_id, "text": it.content[:MAX_ITEM_TEXT]}
                    for it in self.memory.items(snap.user_id, kinds=["decision"], statuses=["active"])
                    if (it.scope_type, it.scope_id) in scopes]

        rows = durable.step("wiki.page_agreements", read) if durable.in_workflow() else read()
        return tuple(SpecItem(item_id=r["item_id"], text=r["text"], origin="user_chat") for r in rows)

    def memory_snapshot(self, snap: Snapshot, page_id: str) -> str:
        """Epoch-frozen `<memory_snapshot>` (`MEMORY.md` + matched goal `topic.md` + 3-level priority)."""
        if self.memory_files is None:
            return ""
        from evowiki.wikiapp.progress import goal_of_page

        candidates: list[str] = []
        goal_id = goal_of_page(snap.state, page_id)
        if goal_id is not None:
            candidates.append(goal_id)
            if (m := snap.state.maps.get(goal_id)) is not None and m.goal:
                candidates.append(m.goal)
            if (p := snap.state.paths.get(goal_id)) is not None and p.path.goal:
                candidates.append(p.path.goal)
        if (rec := snap.state.pages.get(page_id)) is not None:
            if rec.goal:
                candidates.append(rec.goal)
            if rec.domain:
                candidates.append(rec.domain)
            if rec.title:
                candidates.append(rec.title)

        def read() -> tuple[int | None, str]:
            generation = visible_memory_generation(self.memory_files, snap.user_id)
            if generation is None:
                return None, ""
            slug = match_topic_slug(self.memory_files, snap.user_id, candidates)
            return generation, render_memory_snapshot_for_user(
                self.memory_files,
                snap.user_id,
                topic_slug=slug,
                include_priority=True,
            )

        value = durable.step("wiki.memory_snapshot", read) if durable.in_workflow() else read()
        # Older replay records are plain text with no generation to verify.
        if isinstance(value, str) or value[0] != visible_memory_generation(self.memory_files, snap.user_id):
            return ""
        return value[1]

    def spec(self, snap: Snapshot, version: int | None = None) -> TeachingSpec:
        from evowiki.wikiapp.teach import read_version
        from evowiki.wikiapp.teachspec import effective_spec, effective_version

        if version is None or version == effective_version(snap.state):
            return effective_spec(snap.state)
        return read_version(self._repo, snap, version)
