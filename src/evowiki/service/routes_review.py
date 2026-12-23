"""Wiki review."""


from fastapi import APIRouter, BackgroundTasks, HTTPException

from evowiki.service.deps import Services
from evowiki.service.http_common import llm_flow
from evowiki.service.routes_wiki_common import (
    Svc,
    User,
    _tick,
)
from evowiki.sources.exam_store import exam_counts, frequent_nodes
from evowiki.store import bot as bot_store
from evowiki.wikiapp.followup import confirm_answer
from evowiki.wikiapp.review import grade_review, review_page, review_today
from evowiki.wikiapp.wiki_schemas import (
    ConfirmAnswerIn,
    ConfirmAnswerOut,
    ReviewGradeIn,
    ReviewGradeOut,
    ReviewTodayOut,
)

review_router = APIRouter()
confirm_router = APIRouter()


def _bot_zone(svc: Services, uid: str) -> str:
    """The user's Bot time zone (days of the learning streak)."""
    with svc.pool.connection() as conn:
        return bot_store.get_settings(conn, uid).timezone


@review_router.get("/review/today")
def get_review_today(svc: Svc, uid: User, more: bool = False) -> ReviewTodayOut:
    """`more=true`: the next full batch once today's (`max_per_day`) is answered."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        with svc.pool.connection() as conn:          # a database error fails the request
            frequent = frequent_nodes(exam_counts(conn, uid))
        return review_today(wiki.PgRepo(svc.pool), uid, now=svc.clock(), timezone=_bot_zone(svc, uid),
                            exam_concepts=frequent, more=more)


@review_router.get("/review/page/{page_id}")
def get_review_page(page_id: str, svc: Svc, uid: User) -> ReviewTodayOut:
    """「考考我这页」: the page's cards, due or not; graded through POST /review/grade. 404 unknown page."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        with svc.pool.connection() as conn:
            frequent = frequent_nodes(exam_counts(conn, uid))
        try:
            return review_page(wiki.PgRepo(svc.pool), uid, page_id, now=svc.clock(), timezone=_bot_zone(svc, uid),
                               exam_concepts=frequent)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


@review_router.post("/review/grade")
def post_review_grade(body: ReviewGradeIn, svc: Svc, uid: User,
                      tasks: BackgroundTasks) -> ReviewGradeOut:
    """Works without a gateway (fold only); 404 unknown cell / page / section, 422 a choice on
    a section that is not this cell's check."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        out = grade_review(wiki.PgRepo(svc.pool), wiki._optional_gateway(svc, uid), uid, body,
                           now=svc.clock(), new_id=svc.new_id, timezone=_bot_zone(svc, uid))
    _tick(tasks, svc, uid)
    return out


@confirm_router.post("/review/confirms/{followup_id}")
def post_review_confirm(followup_id: str, body: ConfirmAnswerIn, svc: Svc, uid: User,
                        tasks: BackgroundTasks) -> ConfirmAnswerOut:
    """Answer a wrong-answer follow-up's confirmation question (GET /review/today `confirms`):
    correct confirms the claim, anything else refutes it. Works without a gateway. 404 unknown,
    409 answered, 422 no such option."""
    from evowiki.service import routes_wiki as wiki

    with llm_flow():
        out = confirm_answer(wiki.PgRepo(svc.pool), wiki._optional_gateway(svc, uid), uid, followup_id,
                             body.choice, now=svc.clock(), new_id=svc.new_id,
                             shown=body.artifact_id)
    _tick(tasks, svc, uid)
    return out


router = APIRouter()
router.include_router(review_router, prefix="/wiki")
