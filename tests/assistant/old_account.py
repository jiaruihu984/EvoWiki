"""What an account from before the memory files still holds: teaching rules and profile facts
taken from its chats, each naming the message it came from."""

from itertools import count

from evowiki.goals.profile_note import FACT_SECTIONS, FactMeta, Profile, _norm, line_key
from evowiki.wikiapp import teachspec as tspec
from evowiki.wikiapp.guidelines import stated_evidence
from evowiki.wikiapp.teach import commit_spec
from tests.wikiapp.test_review_flow import LATER

_ids = count(1)


def add_fact(profile: Profile, section: str, text: str, replaces: str = "",
             meta: FactMeta | None = None) -> Profile:
    """One fact in `section` (owned): `replaces` names the owned line it updates (exact text);
    a line already there is not added twice. `meta`: where it came from (`fact_meta`; the
    replaced line's entry goes)."""
    if section not in FACT_SECTIONS:
        raise ValueError(f"not a fact section: {section}")
    line, old = _norm(text), _norm(replaces)
    lines = list(profile.owned.get(section, ()))
    metas = dict(profile.fact_meta)
    if old and old in lines:
        lines[lines.index(old)] = line
        metas.pop(line_key(section, old), None)
    elif line not in lines:
        lines.append(line)
    if meta is not None:
        metas[line_key(section, line)] = meta
    return profile.model_copy(update={"owned": {**profile.owned,
                                                section: tuple(dict.fromkeys(lines))},
                                      "fact_meta": metas})


def add_rule(repo, text, *, mid="m1", item_id=None, authority="user", origin="user_chat", now=LATER):
    """A rule from his words in `s1/<mid>`; `authority="pending"`: one he has not confirmed."""
    n = next(_ids)
    item_id = item_id or f"old_rule_{n}"
    commit_spec(repo, repo.load("u1"),
                lambda s: tspec.write(s, tspec.AddRule(item_id, text, origin=origin, authority=authority,
                                                       origin_ref=f"s1/{mid}"),
                                      actor="user" if authority == "user" else "system"),
                actor="user" if authority == "user" else "system", action="guideline", now=now,
                new_id=lambda p: f"{p}_old{next(_ids)}", evidence={item_id: stated_evidence(text)})
    return item_id


def add_profile_fact(profiles, section, text, quote, *, mid="m2"):
    meta = FactMeta(provenance="explicit_current", origin_ref=f"s1/{mid}", evidence=stated_evidence(quote))
    with profiles._pool.connection() as conn, conn.transaction():
        profiles.update_in(conn, "u1", lambda p: add_fact(p, section, text, "", meta))
