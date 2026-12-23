"""GET / PUT /wiki/settings: 每天最多复习几条, 生成内容的语言, 单页写作花费上限. Bounds are the schema's
(422 before this runs); a field the body does not send is left as it is."""

from datetime import datetime

from evowiki.deep.contracts import RefineSettings
from evowiki.wikiapp.events import LanguageSet, RefineSettingsSet, ReviewSettingsSet, WikiEvent
from evowiki.wikiapp.kwrite import Ids
from evowiki.wikiapp.repo import Commit, Repo, WikiConflict
from evowiki.wikiapp.views import settings_io
from evowiki.wikiapp.wiki_schemas import SettingsIO


def get_settings(repo: Repo, user_id: str) -> SettingsIO:
    state = repo.load(user_id).state
    return settings_io(state.review, state.language, state.refine)


def put_settings(repo: Repo, user_id: str, body: SettingsIO, *, now: datetime,
                 new_id: Ids) -> SettingsIO:
    """Writes only what the body sends and changed."""
    from evowiki.store.db import StateConflict

    for attempt in range(4):
        try:
            return _put_once(repo, user_id, body, now, new_id)
        except (StateConflict, WikiConflict) as exc:
            if attempt == 3 or (isinstance(exc, WikiConflict) and exc.error_code != "wiki_conflict"):
                raise
    raise AssertionError("unreachable")


def _put_once(repo: Repo, user_id: str, body: SettingsIO, now: datetime, new_id: Ids) -> SettingsIO:
    snap = repo.load(user_id)
    state = snap.state
    sent = body.model_fields_set
    bodies: list = []
    if "review_per_day" in sent and body.review_per_day != state.review.max_per_day:
        bodies.append(ReviewSettingsSet(settings=state.review.model_copy(
            update={"max_per_day": body.review_per_day})))
    if "language" in sent and body.language != state.language:
        bodies.append(LanguageSet(language=body.language))
    limit = RefineSettings(per_page_limit_usd=body.page_limit_usd)
    if "page_limit_usd" in sent and limit != state.refine:
        bodies.append(RefineSettingsSet(settings=limit))
    if bodies:
        snap = repo.commit(snap, Commit(wiki=[WikiEvent(event_id=new_id("wev"), ts=now, body=b)
                                              for b in bodies]))
    return settings_io(snap.state.review, snap.state.language, snap.state.refine)


def setting_event(state, namespace, payload):
    """Validate both legacy wire names and the persisted field names."""
    if namespace == "language":
        if set(payload) != {"language"}:
            raise ValueError("Expected language")
        return LanguageSet(language=SettingsIO(**payload).language)
    if namespace == "review":
        values = dict(payload)
        if "review_per_day" in values:
            values["max_per_day"] = values.pop("review_per_day")
        if values.keys() - type(state.review).model_fields.keys():
            raise ValueError("Unknown review setting")
        review = type(state.review).model_validate({**state.review.model_dump(), **values})
        SettingsIO(review_per_day=review.max_per_day)
        return ReviewSettingsSet(settings=review)
    if set(payload) not in ({"page_limit_usd"}, {"per_page_limit_usd"}):
        raise ValueError("Expected per_page_limit_usd")
    limit = SettingsIO(page_limit_usd=next(iter(payload.values()))).page_limit_usd
    return RefineSettingsSet(settings=RefineSettings(per_page_limit_usd=limit))
