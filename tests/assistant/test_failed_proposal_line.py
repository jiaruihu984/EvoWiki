"""A page-edit card the page moved under is dead: the next turn's model is told, so it does not send him back to it."""
from types import SimpleNamespace

from evowiki.agent.tools import ProposalDraft
from evowiki.assistant.turn_skills import TurnSkills
from evowiki.conversation.contracts import ProposalOut, ProposalStateOut


def lines(status):
    pr = ProposalOut(proposal_id="p1", draft=ProposalDraft(
        kind="rewrite_section", page_id="pg", section_id="s", heading="谁的朋友最多", text="t", why="w"))
    state = SimpleNamespace(actions=(), proposals=(pr,), latest={"p1": ProposalStateOut(
        proposal_id="p1", status=status, detail="页面改过了" if status == "failed" else "")})
    me = SimpleNamespace(undoable_rows=[], session_id="s", start_ops=[], waiting_rows=[], _waiting_now=list, rows={}, state=state)
    return TurnSkills._ops_lines(me)


def test_proposals_show_their_latest_decision_and_failure_reason():
    assert "「谁的朋友最多」没有生效（页面改过了）" in lines("failed")
    assert "已执行" in lines("accepted")
    assert "已撤销" in lines("undone")
    assert "已取消" in lines("rejected")


def test_a_cards_state_now_is_read_from_its_row_whatever_the_summary_said():
    """The real case: a handoff said 「等待用户确认拆细草稿」, the card was then confirmed and undone, and
    the next answer said 「草稿之前生成过，但还没确认」: the summary is older than the row."""
    card = SimpleNamespace(action_id="a1", title="将「磨豆机」拆分细化")
    state = SimpleNamespace(actions=(card,), proposals=(), latest={})
    for status, word in (("undone", "已撤销"), ("rejected", "他取消了，没有执行"), ("proposed", "还等他在卡片上确认")):
        me = SimpleNamespace(undoable_rows=[], session_id="s", start_ops=[], waiting_rows=[], _waiting_now=list,
                             rows={"a1": {"status": status}}, state=state)
        assert f"- a1「将「磨豆机」拆分细化」{word}" in TurnSkills._ops_lines(me)
