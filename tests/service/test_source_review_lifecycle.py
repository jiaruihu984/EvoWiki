import pytest

import tests.sources.test_transcript_and_retention as v
from tests.service.test_routes_exam import NOW, H, _seed, exam_store, organized_page, replace
from tests.service.test_routes_sources import c, progress, upload  # noqa: F401
from tests.service.test_wiki_api import wiki  # noqa: F401


@pytest.mark.parametrize("explicit", [False, True])
def test_delete_transcript(c, services, tmp_path, explicit):  # noqa: F811
    sid = upload(c).json()["id"]
    progress(c, sid)
    db = v.PgTranscriptStore(services.pool)
    _, _, _, gens, a = v._setup_vision(
        tmp_path, store=db, picks={("u1", "vision"): "openai/gpt-5.4"}
    )
    gens["u1"] = 0
    a.transcribe_images([v._img(v.vis.PNG_1, sid, 1)], user_id="u1")

    def lookup():
        return db.get_latest(user_id="u1", source_id=sid, page=1, forget_generation=0)

    assert lookup()
    image = v._img(v.vis.PNG_1, sid, 1)
    other = v._img(v.vis.PNG_1, "other", 1)
    assert a.get_cached(other, user_id="u1")
    assert c.delete(f"/wiki/sources/{sid}", headers=H("u1")).status_code == 204
    assert c.get(f"/wiki/sources/{sid}", headers=H("u1")).status_code == 404
    if explicit:
        a.evict_source("u1", sid)
    assert lookup() is None
    assert a.get_cached(image, user_id="u1") is None
    assert a.get_cached(other, user_id="u1") is not None


@pytest.mark.parametrize("same", [False, True])
def test_exam_marks(wiki, services, same):  # noqa: F811
    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid)

    def card():
        return client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).json()["items"][0]

    def answer(choice):
        return client.post(
            f"/wiki/exam/items/{card()['item_id']}/answer",
            headers=H("u1"),
            json={"choice": [choice], "page_id": pid, "item_version": card()["item_version"]},
        )

    assert answer(1).json()["status"] == "score"
    with services.pool.connection() as conn:
        items = exam_store.items_of_source(conn, "u1", "s1")
        items[0] = replace(items[0], item_id="i1" if same else "fresh", answer="A", stem="new stem")
        exam_store.replace_items(conn, "u1", "s1", items, gen=2, now=NOW)
    new = card()
    assert new["stem"] == "new stem"
    status = answer(0).json()["status"]
    assert new["answered"] is None and not new["done"] and status == "score"
    assert answer(0).json()["status"] == "duplicate"
    with services.pool.connection() as conn:
        exam_store.replace_items(conn, "u1", "s1", items, gen=3, now=NOW)
    assert card()["answered"] == [0]
    assert client.delete("/wiki/sources/s1", headers=H("u1")).status_code == 204
    with services.pool.connection() as conn:
        assert not conn.execute("select 1 from source_item_mark where user_id='u1'").fetchall()


@pytest.mark.parametrize("tomorrow", [False, True])
def test_repeat_offered(wiki, services, tomorrow):  # noqa: F811
    client, _ = wiki
    pid = organized_page(wiki)

    def get():
        return client.get(f"/wiki/review/page/{pid}", headers=H("u1")).json()["items"]

    card = next(x for x in get() if x["mode"] == "cue")

    def grade(x):
        data = {k: x[k] for k in ("cell", "cells", "page_id", "section_id", "artifact_id")}
        return client.post(
            "/wiki/review/grade",
            headers=H("u1"),
            json={**data, "grade": "recalled", "page_round": True},
        )

    resp = grade(card)
    assert resp.status_code == 200, resp.text
    if tomorrow:
        from datetime import timedelta

        now = services.clock()
        services.clock = lambda: now + timedelta(days=1)
    again = [x for x in get() if x["artifact_id"] == card["artifact_id"]]
    assert bool(again) == tomorrow
    if not tomorrow:
        stale = grade(card)
        assert stale.status_code == 409 and stale.json()["code"] == "review_already_right"
    if again:
        r = grade(again[0])
        assert r.status_code == 200


def test_source_question_residue(wiki, services):  # noqa: F811
    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid)
    assert client.delete("/wiki/sources/s1", headers=H("u1")).status_code == 204
    assert client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).json()["items"] == []
    with services.pool.connection() as conn:
        rows = conn.execute("select stem,answer from source_item where source_id='s1'").fetchall()
    assert not rows


@pytest.mark.parametrize("prior_delete", [True, False])
def test_delete_then_forget(services, client, tmp_path, prior_delete):
    from tests.memory.forget_world import build
    from tests.memory.test_forget import _source

    w = build(services.pool, tmp_path)
    with services.pool.connection() as conn:
        _source(conn, "src_priv", ("A", None))
        conn.execute(
            "insert into source_item (item_id,user_id,source_id,kind,stem,has_key) values ('q','u1','src_priv','open','private question',false)"
        )
    if prior_delete:
        assert client.delete("/wiki/sources/src_priv", headers=H("u1")).status_code == 204
    ids = [m.source_id for m in w.service.preview("u1", "A").materials]
    assert ids == ([] if prior_delete else ["src_priv"])
    out = w.service.forget_session("u1", "A", delete_source_ids=ids, requested_by="test")
    assert out.state == "committed"
    assert w.count("select 1 from source_item where item_id='q'") == 0


def test_0137_upgrade_only_removes_defunct_derivatives(pool):
    from evowiki.store.migrate import MIGRATIONS_DIR

    # Shadow production names on this connection with the columns used by the old schema.
    with pool.connection() as conn, conn.transaction(force_rollback=True):
        conn.execute("""
            create temp table source(user_id text, source_id text, deleted_at timestamptz);
            create temp table source_item(user_id text, item_id text, source_id text);
            create temp table source_item_mark(user_id text, item_id text);
            create temp table vision_transcript (like public.vision_transcript including all);
            create temp table vision_transcript_ref (like public.vision_transcript_ref including all);
            alter table vision_transcript_ref add foreign key
                (user_id,sha256,vision_model_key,prompt_version,visibility,forget_generation)
                references vision_transcript on delete cascade;
            insert into source values ('u','gone',now()), ('u','live',null);
            insert into source_item values ('u','old','gone'),('u','keep','live');
            insert into source_item_mark values ('u','old'),('u','keep'),('u','unknown');
            insert into vision_transcript(user_id,sha256,vision_model_key,prompt_version,payload,expires_at)
                values ('u','shared','v','p','{}',now()),('u','only','v','p','{}',now());
            insert into vision_transcript_ref values
                ('u','gone',1,'shared','v','p','chat',0,now()),
                ('u','live',1,'shared','v','p','chat',0,now()),
                ('u','gone',2,'only','v','p','chat',0,now());
        """)
        conn.execute((MIGRATIONS_DIR / "0137_source_derivatives.sql").read_text(encoding="utf8"))
        assert conn.execute("select item_id from source_item").fetchall() == [{"item_id": "keep"}]
        assert conn.execute(
            "select source_id from source_item_mark order by item_id"
        ).fetchall() == [{"source_id": "live"}, {"source_id": None}]
        assert conn.execute("select source_id from vision_transcript_ref").fetchall() == [
            {"source_id": "live"}
        ]
        assert conn.execute("select sha256 from vision_transcript").fetchall() == [
            {"sha256": "shared"}
        ]


def test_exam_group_change_separates_attempts_and_evidence(wiki, services):  # noqa: F811
    from tests.sources.test_exam_store import _item

    client, _ = wiki
    pid = organized_page(wiki)
    _seed(services, pid)

    def publish(context):
        with services.pool.connection() as conn:
            items = exam_store.items_of_source(conn, "u1", "s1")
            child = next(it for it in items if it.item_id == "i1")
            cell = next(it.cell for it in items if it.cell is not None)
            group = _item("g", kind="group", stem=context, answer=None, options=(), has_key=False)
            items = [it for it in items if it.item_id not in ("g", "i1")]
            items += [group, replace(child, parent_id="g", cell=cell)]
            exam_store.replace_items(conn, "u1", "s1", items, gen=2, now=NOW)

    def get():
        items = client.get(f"/wiki/pages/{pid}/exam", headers=H("u1")).json()["items"]
        return next(it for it in items if it["item_id"] == "i1")

    def answer(card):
        return client.post(
            "/wiki/exam/items/i1/answer",
            headers=H("u1"),
            json={"choice": [1], "page_id": pid, "item_version": card["item_version"]},
        )

    publish("first context")
    old = get()
    assert answer(old).status_code == 200
    first_ref = get()["answer_ref"]
    assert first_ref
    publish("new context")
    new = get()
    assert new["context"] == "new context" and new["answered"] is None
    assert answer(old).status_code == 409
    assert answer(new).status_code == 200
    assert get()["answer_ref"] != first_ref
