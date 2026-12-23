"""Forgetting one fact (「忘掉我家猫叫年糕」): what was said stays in his conversations, it is no longer
recalled, searched or consolidated. A session's delete (memory/forget.py) takes everything of one
session; this takes what names the words he gave, across sessions.

`memory_suppression` is the one record: an item goes in under its id (as a forgotten item does),
an episode under `ep:<session>/<message>` with kind "episode". `search.search` hides both,
`read_past_turn` refuses the episode, consolidation skips its message (any kind of candidate resting
on it is dropped). A prompt built from a session goes through `conversation.forgotten`: such a turn is
masked, and a compaction summary loses what names the words (the row's own words, read while it is
`executed`). His lines in the memory files that name the words are taken out, kept on the row.
Nothing else is deleted, so undo restores it all, except that a compaction written while it
was in force was not fed the fact (its turns come back through search and read_past_turn).

The match is by the words themselves, run when the card is shown (`seen`, kept on the row) and again
when he confirms: only what the card listed goes, with the message asking to forget (it names the
fact too, and is an episode by then) and what was derived from those alone. Waiting cards (`rule`
rows) that name the words are rejected with it, and come back on undo.

Two forgets may cover one thing: it comes back with the last undo. An item or episode keeps one
closure row per owner; a file line sits on the row that took it, and an undo hands it to a later
forget still in force that names it."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

from evowiki.actions.ledger import ActionRefused, register_undo
from evowiki.store.bot import MEMORY_FORGET_KIND, ActionRow
from evowiki.store.locks import xact_lock

KIND = MEMORY_FORGET_KIND
EPISODE = "episode"
SHOWN_CHARS = 60
NO_ROOM = "Pinned memory is full. Remove an entry, then undo again."
BROKEN_FILE = "The memory file's region markers are incomplete. Fix them, then undo again."

register_undo(KIND, lambda row: True)


def episode_key(session_id: str, message_id: str) -> str:
    return f"ep:{session_id}/{message_id}"


@dataclass(frozen=True)
class FactHit:
    key: str
    kind: str
    message_ids: tuple[str, ...]
    text: str


def valid_words(words: Sequence[str]) -> bool:
    return bool(words) and all(len(w.strip()) >= 2 and any(c.isalnum() for c in w) for w in words)


def _named(text: str, words: Sequence[str]) -> bool:
    folded = text.casefold()
    return any(w.casefold() in folded for w in words)


def _around(text: str, words: Sequence[str]) -> str:
    folded = text.casefold()
    at = min((i for w in words if (i := folded.find(w.casefold())) >= 0), default=0)
    start = max(0, at - SHOWN_CHARS // 2)
    return " ".join(text[start:start + SHOWN_CHARS].split())


def fact_hits(store: Any, user_id: str, words: Sequence[str]) -> list[FactHit]:
    """What names any of `words`: his items and episodes, newest episodes first."""
    if not valid_words(words):
        return []
    out: list[FactHit] = []
    for it in store.items(user_id, include_hidden=True):
        if _named(it.content, words):
            ids = tuple(e.message_id for e in it.evidence if e.message_id)
            out.append(FactHit(it.item_id, it.kind, ids, it.content))
    for ep in reversed(store.episodes(user_id, include_hidden=True)):
        if _named(ep.user_text, words) or _named(ep.answer_text or "", words):
            said = ep.user_text if _named(ep.user_text, words) else ep.answer_text or ""
            out.append(FactHit(episode_key(ep.session_id, ep.message_id), EPISODE,
                               (ep.message_id,), _around(said, words)))
    return out


def waiting_cards(ledger: Any, user_id: str, words: Sequence[str], *, limit: int = 50) -> list[ActionRow]:
    """His cards waiting for a yes that name the words."""
    from evowiki.wikiapp.preferences import PENDING_KIND
    if not valid_words(words):
        return []
    return [r for r in ledger.list(user_id, status="proposed", limit=limit)
            if r.kind == PENDING_KIND and r.content.get("confirm")
            and _named(f"{r.summary}\n{r.content.get('text') or ''}", words)]


def seen(hits: Sequence[FactHit], cards: Sequence[ActionRow], lines: Sequence[str], asking: str) -> dict:
    """What the card shows, as the row keeps it (the lines by digest)."""
    from evowiki.memory.files_store import content_sha256
    return {"keys": [*(h.key for h in hits), asking], "cards": [c.action_id for c in cards],
            "messages": sorted({m for h in hits for m in h.message_ids}),
            "lines": sorted({content_sha256(t) for t in lines})}


def _listed(h: FactHit, was: dict) -> bool:
    return h.key in was["keys"] or (h.kind != EPISODE and bool(h.message_ids)
                                    and set(h.message_ids) <= {*was["messages"], *(
                                        k.rpartition("/")[2] for k in was["keys"] if k.startswith("ep:"))})


class MemoryForgetExecutor:
    """The row's content is `{words, quote, seen}`; its result records what it hid, for the undo."""

    def __init__(self, pool: Any, store: Any, ledger: Any, clock: Callable[[], datetime]):
        self._pool, self._store, self._ledger, self._clock = pool, store, ledger, clock

    def execute(self, user_id: str, action: ActionRow, effect: Callable[[Any], None]) -> dict:
        words = tuple(action.content.get("words") or ())
        if not valid_words(words):
            raise ActionRefused("请提供至少 2 个字的具体关键词")
        now = self._clock()
        with self._pool.connection() as conn, conn.transaction():
            from evowiki.memory.forget import suppress_sources

            xact_lock(conn, "memory:user:" + user_id)
            hits = fact_hits(self._store, user_id, words)
            cards = waiting_cards(self._ledger, user_id, words)
            was = action.content.get("seen")         # None: a card made before it was kept
            if was is not None:
                hits = [h for h in hits if _listed(h, was)]
                cards = [c for c in cards if c.action_id in was["cards"]]
            # Already rejected cards can still be owned by another reversible forget.
            owned = conn.execute(
                "select distinct jsonb_array_elements_text(result -> 'cards') as id "
                "from agent_action where user_id=%s and kind=%s and status='executed'",
                (user_id, KIND)).fetchall()
            for r in owned:
                card = self._ledger.get(user_id, r["id"])
                if (card is not None and card.status == "rejected"
                        and _named(f"{card.summary}\n{card.content.get('text') or ''}", words)):
                    cards.append(card)
            suppress_sources(conn, user_id, action.action_id,
                             [h.key if h.kind == EPISODE else f"item:{h.key}" for h in hits])
            for h in hits:
                conn.execute("insert into memory_suppression (user_id, item_id, kind, "
                             "evidence_message_ids, scope_type, scope_id, at) "
                             "values (%s, %s, %s, %s, 'global', null, %s) "
                             "on conflict (item_id) do nothing",
                             (user_id, h.key, h.kind, list(h.message_ids), now))
            for c in cards:
                conn.execute("update agent_action set status = 'rejected', decided_at = %s "
                             "where action_id = %s and user_id = %s and status = 'proposed'",
                             (now, c.action_id, user_id))
            from evowiki.memory.files_store import bump_forget_generation_in, take_named_lines_in

            lines = take_named_lines_in(conn, user_id, words, now=now,
                                        only=None if was is None else was["lines"])
            bump_forget_generation_in(conn, user_id, now=now)
            effect(conn)
        return {"keys": [h.key for h in hits], "cards": [c.action_id for c in cards],
                "lines": lines}

    def rejected(self, user_id: str, action: ActionRow) -> None:
        pass

    def undo(self, conn, user_id: str, action: ActionRow) -> dict:
        from evowiki.contracts.memory import PinnedRegionProtectedError
        from evowiki.memory.files_store import put_lines_back_in
        from evowiki.memory.forget import _invalidate_derived
        from evowiki.memory.markdown import MemoryCapacityError
        from evowiki.store.db import fetch_all, fetch_one

        xact_lock(conn, "memory:user:" + user_id)
        # read under the lock: another undo may just have handed its lines to this row
        got = fetch_one(conn, "select result from agent_action where action_id = %s", (action.action_id,))
        res = (got["result"] if got is not None else action.result) or {}
        nodes = [r["node"] for r in fetch_all(conn,
            "delete from memory_suppression_closure where user_id=%s and owner=%s returning node",
            (user_id, action.action_id))]
        _invalidate_derived(conn, user_id, nodes)
        conn.execute("delete from memory_suppression s where user_id = %s and item_id = any(%s) "
                     "and not exists (select 1 from memory_suppression_closure c "
                     "where c.user_id=s.user_id and c.node = case when s.kind='episode' "
                     "then s.item_id else 'item:' || s.item_id end)",
                     (user_id, list(res.get("keys") or ())))
        conn.execute("update agent_action set status = 'proposed', decided_at = null "
                     "where user_id = %s and action_id = any(%s) and status = 'rejected' "
                     "and not exists (select 1 from agent_action owner "
                     "where owner.user_id=agent_action.user_id and owner.kind=%s "
                     "and owner.status='executed' and owner.action_id<>%s "
                     "and owner.result -> 'cards' ? agent_action.action_id)",
                     (user_id, list(res.get("cards") or ()), KIND, action.action_id))
        lines = self._hand_over(conn, user_id, action, res.get("lines") or ())
        try:
            put_lines_back_in(conn, user_id, lines, now=self._clock())
        except MemoryCapacityError as e:
            raise ActionRefused("固定的记忆已经满了，先删掉一条再撤销", code="memory_full", public_message=NO_ROOM) from e
        except PinnedRegionProtectedError as e:
            raise ActionRefused("记忆文件的区域标记不完整，修好以后再撤销", code="memory_file_broken",
                                public_message=BROKEN_FILE) from e
        return {"restored": len(res.get("keys") or ()) + len(lines)}

    @staticmethod
    def _hand_over(conn, user_id: str, action: ActionRow, lines: Sequence[dict]) -> list[dict]:
        """The lines to put back: one a later forget still in force names goes to that row instead."""
        from evowiki.memory.markdown import strip_entry_provenance
        from evowiki.store.db import fetch_all

        later = fetch_all(conn, "select action_id, content, result from agent_action where user_id = %s "
                                "and kind = %s and status = 'executed' and action_id <> %s and decided_at >= "
                                "(select decided_at from agent_action where action_id = %s) "
                                "order by decided_at desc for update",
                          (user_id, KIND, action.action_id, action.action_id))
        back: list[dict] = []
        for x in lines:
            owner = next((r for r in later if _named(strip_entry_provenance(x["text"]),
                                                     r["content"].get("words") or ())), None)
            if owner is None:
                back.append(x)
                continue
            owner["result"] = {**(owner["result"] or {}),
                               "lines": [*((owner["result"] or {}).get("lines") or ()), x]}
            conn.execute("update agent_action set result = %s where action_id = %s",
                         (Jsonb(owner["result"]), owner["action_id"]))
        return back
