"""/wiki 真题 (materials): the page's exam practice and its answers and self-reports
(`wikiapp.exam_view`). 0 LLM calls."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from evowiki.service.deps import Services, current_user, get_services
from evowiki.wikiapp.exam_view import answer_item, page_exam, self_report
from evowiki.wikiapp.repo import PgRepo
from evowiki.wikiapp.wiki_schemas import ExamAnswerIn, ExamSelfIn, ExamSelfOut, PageExamOut

Svc = Annotated[Services, Depends(get_services)]
User = Annotated[str, Depends(current_user)]
router = APIRouter(prefix="/wiki")


@router.get("/pages/{page_id}/exam")
def get_page_exam(page_id: str, svc: Svc, uid: User) -> PageExamOut:
    """The page's 真题 (nothing attached: no items). 404 unknown page."""
    snap = PgRepo(svc.pool).load(uid)
    if page_id in snap.state.trashed_pages:
        raise HTTPException(404, "页面不存在")
    with svc.pool.connection() as conn:
        return page_exam(conn, snap, uid, page_id, now=svc.clock())


@router.post("/exam/items/{item_id}/answer")
def post_exam_answer(item_id: str, body: ExamAnswerIn, svc: Svc, uid: User) -> ExamSelfOut:
    """A graded question answered on the page. 404 unknown item, 422 not a graded question or a
    choice that does not fit it, 409 being recorded concurrently; duplicate: answered today."""
    return answer_item(PgRepo(svc.pool), svc.pool, uid, item_id, body.choice, now=svc.clock(),
                       new_id=svc.new_id, page_id=body.page_id, item_version=body.item_version)


@router.post("/exam/items/{item_id}/self")
def post_exam_self(item_id: str, body: ExamSelfIn, svc: Svc, uid: User) -> ExamSelfOut:
    """「我答对了 / 没答对 / 做完了」 on an exam item. 404 unknown item, 422 right / wrong on an item
    without a key, 409 the same report is being recorded concurrently."""
    return self_report(PgRepo(svc.pool), svc.pool, uid, item_id, body.result, now=svc.clock(),
                       new_id=svc.new_id, page_id=body.page_id, item_version=body.item_version)
