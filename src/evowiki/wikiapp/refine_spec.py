"""Where deep refine reads the user's teaching spec and exemplar pages (plan rev 3.3 §10.2 `read_spec`).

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

from functools import cache
from pathlib import Path
from typing import Any, Protocol

from evowiki.agent import durable
from evowiki.teach.contracts import MAX_ITEM_TEXT, Exemplar, SpecItem, TeachingSpec
from evowiki.wikiapp.repo import Repo, Snapshot

EXEMPLAR_PATH = Path(__file__).with_name("default_exemplar.md")


class SpecSource(Protocol):
    def spec(self, snap: Snapshot, version: int | None = None) -> TeachingSpec:
        """The user's teaching spec; `version` None = the current one. LookupError: unknown version."""
        ...

    def page_items(self, snap: Snapshot, page_id: str) -> tuple[SpecItem, ...]:
        """The agreements in force for this page only (its page and goal decisions)."""
        ...


class OnlySpec:
    """A `SpecSource` that serves one spec, whatever version is asked for (a dry run under a given
    spec: RSI-B's Gate rewriter, harness replays)."""

    def __init__(self, spec: TeachingSpec):
        self._spec = spec

    def spec(self, snap: Snapshot, version: int | None = None) -> TeachingSpec:
        return self._spec

    def page_items(self, snap: Snapshot, page_id: str) -> tuple[SpecItem, ...]:
        return ()


@cache
def default_exemplar() -> Exemplar:
    return Exemplar(exemplar_id="ex_default_method", kind="wiki_page",
                    ref="bundled:teaching-method", title="讲法样板：从熟悉的做法一步步走到新办法",
                    text=EXEMPLAR_PATH.read_text(encoding="utf-8"))


def with_exemplar(spec: TeachingSpec) -> TeachingSpec:
    """`spec`, with the bundled exemplar when it has none of its own."""
    return spec if spec.exemplars else spec.model_copy(update={"exemplars": (default_exemplar(),)})


class WikiSpecSource:
    """`memory`: the memory store page agreements are read from (None: a page has none)."""

    def __init__(self, repo: Repo, memory: Any = None):
        self._repo = repo
        self.memory = memory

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

    def spec(self, snap: Snapshot, version: int | None = None) -> TeachingSpec:
        from evowiki.wikiapp.teach import read_version
        from evowiki.wikiapp.teachspec import effective_spec, effective_version

        if version is None or version == effective_version(snap.state):
            return effective_spec(snap.state)
        return read_version(self._repo, snap, version)
