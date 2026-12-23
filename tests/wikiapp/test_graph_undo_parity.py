"""Regression tests for Audit #28: GraphChanges.list() can_undo parity with undo()."""

import pytest

from evowiki.goals.regions import MapNode
from evowiki.wikiapp.events import GoalMapSaved, WikiEvent
from evowiki.wikiapp.graph_changes import GraphChanges, GraphUndoRefused
from evowiki.wikiapp.llm import require
from evowiki.wikiapp.node_split import split_node
from evowiki.wikiapp.path_order import shown
from evowiki.wikiapp.paths import next_path_page
from evowiki.wikiapp.repo import Commit, MemoryRepo
from tests.wikiapp.script import Script
from tests.wikiapp.split_answers import PURPOSE
from tests.wikiapp.test_path_edits import MAP_ID, NAMES, PATH_ID, Ids, seed_events
from tests.wikiapp.test_path_edits_split import ANSWER, NOW, split


@pytest.fixture
def env():
    repo, ids = MemoryRepo(["u1"]), Ids()
    aspect, wiki = seed_events(ids)
    repo.commit(repo.load("u1"), Commit(aspect=aspect, wiki=wiki))
    return repo, ids


def test_can_undo_matches_undo_after_learning_a_split_page(env):
    """split node -> start learning new page -> can_undo is False AND undo refuses."""
    repo, ids = env
    out = split(env)
    src = GraphChanges(repo, ids)

    # Before learning any split page, can_undo is True.
    [row_before] = src.list("u1")
    assert row_before.patch_id == out.undo and row_before.can_undo is True

    # Start learning page 1, then page 2 (the first split child page).
    next_path_page(repo, "u1", PATH_ID, now=NOW, new_id=ids)
    next_path_page(repo, "u1", PATH_ID, now=NOW, new_id=ids)
    rec = repo.load("u1").state.paths[PATH_ID]
    assert any(p is not None for p in rec.page_ids[1:])

    # can_undo MUST now be False and undo MUST raise GraphUndoRefused.
    [row_after] = src.list("u1")
    assert row_after.patch_id == out.undo
    assert row_after.can_undo is False
    with pytest.raises(GraphUndoRefused, match="已经开始学习"):
        src.undo("u1", out.undo, now=NOW)


def test_undo_rechecks_eligibility_at_apply_time_even_if_listed_undoable_earlier(env):
    """TOCTOU apply-time re-check still refuses undo if learning began after listing."""
    repo, ids = env
    out = split(env)
    src = GraphChanges(repo, ids)

    [listed] = src.list("u1")
    assert listed.can_undo is True

    # Learning starts between list() and undo().
    next_path_page(repo, "u1", PATH_ID, now=NOW, new_id=ids)
    next_path_page(repo, "u1", PATH_ID, now=NOW, new_id=ids)

    with pytest.raises(GraphUndoRefused, match="已经开始学习"):
        src.undo("u1", out.undo, now=NOW)
    assert len(shown(repo.load("u1").state.paths[PATH_ID])) == 4


def test_can_undo_is_false_when_split_child_expanded_on_goal_map(env):
    """map node started/expanded on split child -> can_undo is False AND undo refuses."""
    repo, ids = env
    snap = repo.load("u1")
    m = snap.state.maps[MAP_ID].replace(MapNode(id="n2", name=NAMES["n2"], kind="concept", parent="r"))
    repo.commit(snap, Commit(wiki=[WikiEvent(event_id=ids("wev"), ts=NOW,
                                             body=GoalMapSaved(record=m, action="edited"))]))
    gw = require(Script().push(PURPOSE, ANSWER).gateway())
    sp = split_node(repo, gw, "u1", "n2", reason="requested", source="continue",
                    map_id=MAP_ID, now=NOW, new_id=ids)
    src = GraphChanges(repo, ids)
    [before] = src.list("u1")
    assert before.patch_id == sp.change.change_id and before.can_undo is True

    # Attach a started page_id to one of the split children on the map.
    snap = repo.load("u1")
    child_id = sp.children[0]
    m2 = snap.state.maps[MAP_ID]
    child = m2.node(child_id).model_copy(update={"page_id": "pg_started"})
    repo.commit(snap, Commit(wiki=[WikiEvent(event_id=ids("wev"), ts=NOW,
                                             body=GoalMapSaved(record=m2.replace(child), action="edited"))]))

    [after] = src.list("u1")
    assert after.can_undo is False
    with pytest.raises(GraphUndoRefused, match="已经学习或展开"):
        src.undo("u1", sp.change.change_id, now=NOW)


def test_control_unlearned_split_remains_undoable(env):
    """Control: splitting and undoing before learning succeeds cleanly."""
    repo, ids = env
    out = split(env)
    src = GraphChanges(repo, ids)
    [row] = src.list("u1")
    assert row.can_undo is True
    done = src.undo("u1", out.undo, now=NOW)
    assert done.status == "rolled_back" and done.can_undo is False
