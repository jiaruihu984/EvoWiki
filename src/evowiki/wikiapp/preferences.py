"""The rules and facts his chats left before the memory files: their ledger kinds, which of them came
from one conversation, and taking his words out of them when that conversation is deleted (rule provenance contract). The rules and facts themselves stay unless he ticks them."""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from evowiki.agent.effects import payload_hash
from evowiki.goals.profile_note import line_key
from evowiki.wikiapp import teachspec as tspec

STATED_KIND = "stated_rule"      # a rule landed from his words in this message (executed, undo)
PENDING_KIND = "rule"            # a rule waiting for his confirmation (a proposed card)
RESOLVE_KIND = "memory_conflict_resolve"   # its undo holds whole copies of rules and facts
FACT_KIND = "profile_fact"       # a fact about him

log = logging.getLogger(__name__)

def close_pending(user_id: str, item_id: str, now: datetime) -> Callable[[Any], None]:
    """A commit extra: the proposed PENDING_KIND row of `item_id` (if any) becomes `rejected`
   ."""
    def write(conn: Any) -> None:
        if conn is None:
            return
        conn.execute("update agent_action set status = 'rejected', decided_at = %s "
                     "where user_id = %s and kind = %s and status = 'proposed' "
                     "and content ->> 'item_id' = %s", (now, user_id, PENDING_KIND, item_id))
    return write


# ---- a deleted session (step 6; rule provenance contract) ----

REDACTED = "来源会话已删除"
DELETED = "deleted:"


@dataclass(frozen=True)
class SessionItems:
    """What a session produced that is still kept: the spec items whose words came from it
    (`origin_ref` `<session>/…`, pending ones included) and his profile facts likewise
    (section, line, line key)."""

    rules: tuple[Any, ...]
    facts: tuple[tuple[str, str, str], ...]


def _from(ref: Any, session_id: str) -> bool:
    return isinstance(ref, str) and ref.startswith(f"{session_id}/")


def items_from_session(state: Any, profile: Any, session_id: str) -> SessionItems:
    """The spec items and the profile facts whose provenance points into `session_id`: what the
    delete dialog lists for him to tick."""
    rules = tuple(i for i in tspec.effective_spec(state).items if _from(i.origin_ref, session_id))
    facts = []
    for section, lines in profile.owned.items():
        for line in lines:
            m = profile.fact_meta.get(line_key(section, line))
            if m is not None and _from(m.origin_ref, session_id):
                facts.append((section, line, line_key(section, line)))
    return SessionItems(rules, tuple(facts))


def _deleted(ref: str) -> str:
    return (DELETED + ref)[:200]


def _redact_json(obj, session_id, needles):
    if isinstance(obj, dict):
        return {k: (REDACTED if k in ("quote", "evidence") and v else
                    _redact_json(v, session_id, needles)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_json(v, session_id, needles) for v in obj]
    if isinstance(obj, str) and (session_id in obj or any(n in obj for n in needles)):
        return REDACTED
    return obj


def redact_session_evidence(conn: Any, user_id: str, session_id: str, *,
                            request_id: str, revoked_rule_ids: Sequence[str] = (),
                            quotes: Sequence[str] = ()) -> dict[str, int]:
    """Inside the memory session's forget transaction (it has called
    `evowiki_forget_open(request_id)`; nothing here sets the flag or commits): every quote of the
    session's words in his preferences becomes REDACTED and each `origin_ref` into the session
    becomes `deleted:<ref>`. The rules and facts themselves stay (the ones he ticked go through
    the normal delete / undo commits).
    - wiki_event (UPDATE of `payload` only): every `teaching_spec_saved` whose items name the
      session (their `origin_ref`, the commit `origin`, those items' evidence, in every version);
      revoked items leave all versions and their decisions lose their text and domain;
    - wiki_snapshot: the cached state is dropped (the next load replays the redacted log);
    - learner_profile: the facts' `fact_meta` (`origin_ref`, `evidence`);
    - agent_action: the preference rows that cite the session (`quote`, `why`, `origin_ref`, a
      fact's meta; the content hash follows).
    wiki_snapshot and learner_profile have no audit trigger: each is noted with
    `evowiki_forget_note`. Idempotent. Returns the rows changed per table."""
    import json

    from psycopg.types.json import Jsonb
    out = {"wiki_event": 0, "wiki_snapshot": 0, "learner_profile": 0, "agent_action": 0}
    rows = conn.execute("select event_id, type, payload from wiki_event where user_id = %s "
                        "and type in ('teaching_spec_saved', 'rule_decided') order by seq",
                        (user_id,)).fetchall()
    ids = {it["item_id"] for r in rows if r["type"] == "teaching_spec_saved"
           for it in ((r["payload"].get("spec") or {}).get("items") or ())
           if _from(it.get("origin_ref"), session_id)}
    versions = [(r["payload"].get("spec") or {}).get("items") or []
                for r in rows if r["type"] == "teaching_spec_saved"]
    live = {it["item_id"] for it in versions[-1]} if versions else set()
    revoked = (ids - live) | set(revoked_rule_ids)
    ids.update(revoked)
    needles = {q for q in quotes if len(q.strip()) >= 2}
    needles.update(it["text"] for items in versions for it in items if it["item_id"] in revoked)
    for r in rows:
        p = json.loads(json.dumps(r["payload"]))
        changed = False
        if r["type"] == "teaching_spec_saved":
            items = p["spec"].get("items") or []
            kept = [it for it in items if it["item_id"] not in revoked]
            if len(kept) != len(items):
                p["spec"]["items"] = kept
                changed = True
            for it in kept:
                if _from(it.get("origin_ref"), session_id):
                    it["origin_ref"] = _deleted(it["origin_ref"])
                    changed = True
            if _from(p.get("origin"), session_id):
                p["origin"] = _deleted(p["origin"])
                changed = True
            ev = p.get("evidence") or {}
            for k in ev:
                if k in ids and ev[k] != REDACTED:
                    ev[k] = REDACTED
                    changed = True
        elif p.get("rule_id") in revoked:
            p.update(text=REDACTED, text_key="", domain=None, reason=None, ref=None)
            changed = p != r["payload"]
        elif _from(p.get("ref"), session_id):
            p["ref"] = _deleted(p["ref"])
            changed = True
        if changed:
            conn.execute("update wiki_event set payload = %s where event_id = %s",
                         (Jsonb(p), r["event_id"]))
            out["wiki_event"] += 1
    if out["wiki_event"]:
        n = conn.execute("delete from wiki_snapshot where user_id = %s", (user_id,)).rowcount
        out["wiki_snapshot"] = n
        conn.execute("select evowiki_forget_note(%s, %s, %s)",
                     (request_id, "preferences.wiki_snapshot", n))
    row = conn.execute("select body from learner_profile where user_id = %s for update",
                       (user_id,)).fetchone()
    if row is not None:
        body = json.loads(json.dumps(row["body"]))
        hit = False
        for m in (body.get("fact_meta") or {}).values():
            if _from(m.get("origin_ref"), session_id):
                m["origin_ref"] = _deleted(m["origin_ref"])
                m["evidence"] = REDACTED
                hit = True
        if hit:
            conn.execute("update learner_profile set body = %s where user_id = %s",
                         (Jsonb(body), user_id))
            out["learner_profile"] = 1
            conn.execute("select evowiki_forget_note(%s, %s, %s)",
                         (request_id, "preferences.learner_profile", 1))
    acts = conn.execute(
        "select action_id, kind, content, undo, result, summary, why, run_id from agent_action "
        "where user_id = %s and kind in (%s, %s, %s, %s) for update",
        (user_id, STATED_KIND, PENDING_KIND, FACT_KIND, RESOLVE_KIND)).fetchall()
    for a in acts:
        if a["kind"] != RESOLVE_KIND and a["content"].get("item_id") in revoked:
            conn.execute("delete from agent_action where action_id=%s", (a["action_id"],))
            out["agent_action"] += 1
            continue
        fields = ("content", "undo", "result", "summary", "why")
        raw = json.dumps([a[k] for k in fields], ensure_ascii=False)
        if not (session_id in raw or (a["run_id"] or "").startswith(f"assistant:{session_id}:")
                or any(n in raw for n in needles)):
            continue
        c, undo, result, summary, _why = [
            _redact_json(a[k], session_id, needles) for k in fields]
        if a["kind"] == RESOLVE_KIND:
            # Undo can contain a complete copy of the removed rules and profile lines.
            c = {"conflict_id": c["conflict_id"]} if "conflict_id" in c else {}
            undo = result = None
            summary = REDACTED
        elif a["content"].get("text"):
            # An unticked preference still needs its proposed text to be confirmable.
            c["text"] = a["content"]["text"]
        conn.execute(
            "update agent_action set content=%s, content_hash=%s, undo=%s, result=%s, "
            "summary=%s, why=%s where action_id=%s",
            (Jsonb(c), payload_hash(c), Jsonb(undo) if undo is not None else None,
             Jsonb(result) if result is not None else None, summary, REDACTED, a["action_id"]))
        out["agent_action"] += 1
    return out
