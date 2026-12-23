from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from evowiki.llm import usage
from evowiki.memory.forget import ForgetService
from evowiki.memory.tombstone import Ledger
from evowiki.store import migrate
from evowiki.wikiapp import events
from evowiki.wikiapp.repo import Commit, PgRepo
from tests.memory.forget_world import build
from tests.service.conftest import H, client, services, signup  # noqa: F401
from tests.test_migrations_upgrade import upgrade_db  # noqa: F401


def test_upgrade_twice(upgrade_db):  # noqa: F811
    assert "0129_phase3_single_source" in migrate.migrate(upgrade_db)
    assert migrate.migrate(upgrade_db) == []
    upgrade_db.execute((migrate.MIGRATIONS_DIR / "0129_phase3_single_source.sql").read_text("utf8"))
    for table in ("forget_tombstone", "user_settings", "wiki_state_domain"):
        assert upgrade_db.execute("select to_regclass(%s)", (table,)).fetchone()[0] == table


def test_ledger(pool, tmp_path, monkeypatch, t0):
    world = build(pool, tmp_path)
    path = world.ledger.path
    world.ledger.append("old", "u1", "x", None, "requested", revoke_rule_ids=["r"])
    world.ledger.append("old", "u1", "x", None, "committed")
    ledger = Ledger(path, pool)
    assert path.exists()                 # the outside copy stays, now written from the database
    assert len(Ledger(path, pool).rows()) == 2
    assert ledger.requests()["old"].revoke_rule_ids == ("r",)
    with pool.connection() as conn, conn.transaction(force_rollback=True):
        ledger.append("rollback", "u1", "x", None, "requested", conn=conn)
        assert "rollback" in ledger.requests(conn=conn)
    assert "rollback" not in ledger.requests()
    service = ForgetService(pool, ledger, harness=world.harness, spec=world.spec,
                            clock=lambda: t0, new_id=lambda prefix: f"{prefix}_{uuid4()}")
    rid = service.request_session("u1", "A", requested_by="test")
    original = ledger.append

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("rollback after tombstone")

    monkeypatch.setattr(ledger, "append", fail)
    assert service.run(rid).state == "failed"
    assert ledger.requests()[rid].state == "requested"
    assert world.count("select 1 from assistant_session where session_id='A'") == 1
    monkeypatch.setattr(ledger, "append", original)
    assert service.run(rid).state == ledger.requests()[rid].state == "committed"
    assert world.count("select 1 from assistant_session where session_id='A'") == 0


def test_settings(client, pool):  # noqa: F811
    uid = signup(client)
    url = "/wiki/settings"
    headers = H(uid)
    for name, payload in [("language", {"language": "en"}), ("review", {"max_per_day": 15}),
                          ("bot", {"memory_consolidation": False}), ("usage", {"daily_limit_usd": 7})]:
        version = client.get(url, params={"namespace": name}, headers=headers).json()["version"]
        body = {"namespace": name, "payload": payload, "expected_version": version}
        response = client.patch(url, headers=headers, json=body)
        assert response.status_code == 200, response.text
        assert response.json()["version"] > version
        assert payload.items() <= response.json()["payload"].items()
        assert client.patch(url, headers=headers, json=body).status_code == 409
    assert client.get(url, headers=headers).json() == {
        "language": "en", "review_per_day": 15, "page_limit_usd": None}
    legacy = client.put(url, headers=headers, json={"review_per_day": 8})
    assert legacy.status_code == 200
    assert client.get(url + "?namespace=review", headers=headers).json()["payload"]["max_per_day"] == 8
    assert client.get("/wiki/bot/settings", headers=headers).json()["memory_consolidation"] is False
    with pool.connection() as conn:
        assert not conn.execute("select 1 from wiki_snapshot where user_id=%s", (uid,)).fetchone()


def test_disjoint_writers(client, pool, t0):  # noqa: F811
    uid = signup(client)
    repo = PgRepo(pool)

    def write(snap, body):
        event = events.WikiEvent(event_id=str(uuid4()), ts=t0, body=body)
        return repo.commit(snap, Commit(wiki=[event]))

    with ThreadPoolExecutor(2) as threads:
        for i in range(20):
            snap = repo.load(uid)
            card = events.ReviewCardHidden(card_id=str(i), kind="drop")
            page = events.PageRecord(page_id="p", title=str(i), goal="g", concepts=(),
                                     targets=(), created_at=t0)
            a = threads.submit(write, snap, card)
            b = threads.submit(write, snap, events.PageSaved(record=page, action="edit"))
            a.result()
            b.result()
    state = repo.load(uid).state
    assert state.hidden_cards == frozenset(map(str, range(20)))
    assert state.pages["p"].title == "19"
    with pool.connection() as conn:
        row = conn.execute("select version from wiki_state_domain where user_id=%s "
                           "and domain='hidden_cards'", (uid,)).fetchone()
        assert row["version"] == 20


def test_domain_replay(client, pool, t0):  # noqa: F811
    uid = signup(client)
    repo = PgRepo(pool)
    bodies = [
        events.ReviewCardHidden(card_id="c", kind="drop"),
        events.ReviewPostponed(until={"cell": t0}),
        events.DraftClosed(draft_id="d", outcome="skipped"),
        events.PagesTrashed(page_ids=("p",)),
        events.ReviewCardRestored(card_id="c"),
    ]
    for body in bodies:
        snap = repo.commit(repo.load(uid), Commit(wiki=[
            events.WikiEvent(event_id=str(uuid4()), ts=t0, body=body)]))
        historical = repo.load_at(uid, snap.wiki_seq, snap.aspect_seq, snap.infer_version)
        assert repo.load(uid).state == historical.state == snap.state
    assert not snap.state.hidden_cards
    assert snap.state.review_postponed == {"cell": t0}
    assert snap.state.trashed_pages == {"p"}
    assert snap.state.closed_drafts == {"d"}


def test_records():
    assert usage.Usage is usage.UsageRecord is usage.BillingUsageRecord
    assert events.UsageRecord is events.ActivityRecord
    for record in (usage.Usage(provider="p", model="m", input_tokens=1, output_tokens=2),
                   events.ActivityRecord(action="read")):
        assert isinstance(record, usage.UsageRecord) != isinstance(record, events.UsageRecord)
        assert type(record).model_validate_json(record.model_dump_json()) == record
