from evowiki.store.locks import user_writer
from evowiki.store.wiki import append_wiki_events
from evowiki.wikiapp.repo import PgRepo
from tests.service.conftest import H, signup
from tests.service.test_wiki_api import organized_page, wiki  # noqa: F401 (fixture)


def test_offline_note_changes_are_bounded_and_scoped_to_the_user(wiki, services):  # noqa: F811
    client, _ = wiki

    def append(uid, *events):
        with user_writer(services.pool, uid) as tx:
            return append_wiki_events(tx, [(services.new_id("wev"), services.clock(), kind, {"type": kind, **body})
                                          for kind, body in events])[-1]

    def changes(since):
        response = client.get("/wiki/changes", params={"since": since}, headers=H("u1"))
        assert response.status_code == 200, response.text
        return response.json()

    pid = organized_page(wiki)
    original = PgRepo(services.pool).load("u1").state.pages[pid]
    before = original.model_dump(mode="json")
    after = original.model_dump(mode="json")
    after["page"]["texts"]["s2"]["body"] = "Learner-requested explanation"
    signup(client, "u2")
    append("u2", ("pages_trashed", {"page_ids": ["other-user"]}))
    start = append("u1", ("page_saved", {"action": "created", "record": {
        **before, "page_id": "old", "targets": ["child"]}}))
    prior = set(changes(0)["pages"])
    assert "other-user" not in prior
    seq = append("u1", ("page_saved", {"action": "feedback", "record": after}),
                 ("feedback_applied", {"page_id": pid, "feedback_id": "f", "signal_id": "s",
                                       "before": before, "after": after}),
                 ("pages_trashed", {"page_ids": ["b"]}),
                 ("page_opened", {"page_id": "read-only"}),
                 ("future_patch", {"record": {"page_id": "c"}}))
    assert changes(start) == {"seq": seq, "pages": sorted([pid, "b", "c"]), "truncated": False}
    assert set(changes(seq + 1)["pages"]) == prior | {pid, "b", "c"}
    assert changes(seq)["pages"] == []
    # The graph's parent name disambiguates filenames even without another page save.
    graph = {"nodes": [{"id": "child", "name": "Child"}, {"id": "parent", "name": "Parent"}],
             "relations": [{"kind": "part_of", "src": "child", "dst": "parent"}]}
    graph_seq = append("u1", ("graph_saved", {"graph": graph, "action": "user_edit"}))
    assert "old" in changes(seq)["pages"]
    append("u1", ("graph_saved", {"graph": graph, "action": "relayout"}))
    assert changes(graph_seq)["pages"] == []
    # A vault may have reconciled the intermediate filename before the parent was restored.
    end_graph = append("u1", ("graph_saved", {"graph": {}, "action": "reset"}),
                       ("graph_saved", {"graph": graph, "action": "user_edit"}))
    assert changes(graph_seq)["pages"] == ["old"]
    ids = [f"p{i}" for i in range(501)]
    end = append("u1", ("pages_trashed", {"page_ids": ids, "trashed": False}))
    batch = changes(end_graph)
    assert batch["seq"] == end and batch["truncated"] is True
    assert len(set(batch["pages"])) == 500 and set(batch["pages"]) < set(ids)
