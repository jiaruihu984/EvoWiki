"""startup forget-reconcile recovery, single durable activation, health & shutdown."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi.testclient import TestClient

from evowiki.agent import dbos_app, lifecycle
from evowiki.memory import tombstone
from evowiki.service import routes_health
from evowiki.service.app import create_app


class _FakePool:
    def __init__(self, migrations: set[str]):
        self._migrations = migrations

    @contextmanager
    def connection(self):
        class _Cur:
            def __init__(self, rows):
                self._rows = rows

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                return self

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return self._rows

        class _Conn:
            def __init__(self, migrations):
                self._migrations = migrations

            def cursor(self, row_factory=None):
                return _Cur([])

            def execute(self, sql, params=None):
                if "schema_migrations" in sql:
                    return _Cur([{"id": m} for m in self._migrations])
                return _Cur([])

        yield _Conn(self._migrations)


class _FakeDurable:
    def __init__(self, *, fail_first: bool = False):
        self.lock = threading.Lock()
        self.starts = 0
        self.stops = 0
        self.running = False
        self.started_event = threading.Event()
        self.stopped_event = threading.Event()
        self._fail_first = fail_first

    def start(self, deps, *, sweep=None, assistant=None):
        with self.lock:
            if self._fail_first:
                self._fail_first = False
                raise RuntimeError("durable start transient failure")
            self.starts += 1
            self.running = True
            self.started_event.set()

    def stop(self):
        with self.lock:
            self.stops += 1
            self.running = False
            self.stopped_event.set()


def _make_services(durable: _FakeDurable):
    expected = set(routes_health._expected_migrations())
    forget = SimpleNamespace(retry_open=list)
    ledger = SimpleNamespace(transactional=False, export_pending=False)
    return SimpleNamespace(
        pool=_FakePool(expected),
        memory_files=None,
        clock=lambda: datetime.now(UTC),
        durable=durable,
        forget=forget,
        forget_ledger=ledger,
        assistant=None,
        runs=None,
        material_embedder=None,
    )


def _patch_runtime_env(monkeypatch, durable: _FakeDurable):
    import dbos as dbos_mod

    import evowiki.service.deps as service_deps
    import evowiki.sources.reembed as reembed_mod

    class _FakeDBOS:
        @staticmethod
        def list_workflows(**kwargs):
            if not durable.running:
                raise RuntimeError("DBOS not launched")
            return []

    lifecycle.DRAINED.clear()
    monkeypatch.setattr(dbos_mod, "DBOS", _FakeDBOS)
    monkeypatch.setattr(dbos_app, "launched", lambda: durable.running)
    monkeypatch.setattr("evowiki.memory.migration.migrate_existing_users", lambda *a: None)
    monkeypatch.setattr(service_deps, "page_deps", lambda svc: SimpleNamespace())
    monkeypatch.setattr(reembed_mod, "start_background", lambda *a, **kw: None)
    monkeypatch.delenv("EVOWIKI_OTEL_ENDPOINT", raising=False)
    monkeypatch.delenv("EVOWIKI_BACKUP_DIR", raising=False)
    monkeypatch.delenv("EVOWIKI_INSTANCE_ROOT", raising=False)


def test_t10_22_startup_reconcile_fails_then_background_retry_activates_durable_once(monkeypatch):
    durable = _FakeDurable()
    _patch_runtime_env(monkeypatch, durable)

    gate_retry = threading.Event()
    reconcile_calls = 0

    def fake_reconcile(pool, ledger, forget):
        nonlocal reconcile_calls
        reconcile_calls += 1
        if reconcile_calls == 1:
            raise RuntimeError("transient startup reconcile failure")
        gate_retry.wait(timeout=5.0)
        return tombstone.ReconcileReport()

    monkeypatch.setattr(tombstone, "reconcile", fake_reconcile)
    monkeypatch.setattr(tombstone, "RETRY_SECONDS", 0.02)

    orig_start_bg = tombstone.start_background
    monkeypatch.setattr(
        tombstone,
        "start_background",
        lambda state, pool, ledger, service, **kw: orig_start_bg(
            state, pool, ledger, service, every=0.02, **{k: v for k, v in kw.items() if k != "every"}
        ),
    )

    services = _make_services(durable)
    app = create_app(services)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # While reconcile has not succeeded yet:
        # 1. durable.start must NOT have been called
        assert durable.starts == 0
        assert app.state.memory_ready is False
        # 2. /health must return 200 (never 500!) even before DBOS launches
        health_before = client.get("/health")
        assert health_before.status_code == 200
        assert health_before.json()["ok"] is True
        assert health_before.json()["in_flight"] == 0
        # 3. /health/ready returns 503 while memory is recovering
        ready_before = client.get("/health/ready")
        assert ready_before.status_code == 503
        assert ready_before.json()["code"] == "memory_recovering"
        # 4. Operations depending on reconcile remain blocked (503)
        blocked_assistant = client.get("/assistant/sessions", headers={"X-EvoWiki-User": "u1"})
        assert blocked_assistant.status_code == 503
        assert blocked_assistant.json()["code"] == "memory_unavailable"
        blocked_wiki = client.get("/wiki/setup", headers={"X-EvoWiki-User": "u1"})
        assert blocked_wiki.status_code == 503
        assert blocked_wiki.json()["code"] == "memory_unavailable"

        # Now let background retry #2 succeed
        gate_retry.set()
        assert durable.started_event.wait(timeout=5.0), "durable.start was never called after background reconcile succeeded"

        # Wait until memory_ready flips True
        deadline = threading.Event()
        for _ in range(100):
            if app.state.memory_ready:
                break
            deadline.wait(0.02)

        assert app.state.memory_ready is True
        assert durable.starts == 1

        # /health/ready recovers to 200 and /health stays 200
        ready_after = client.get("/health/ready")
        assert ready_after.status_code == 200
        assert ready_after.json() == {"ok": True}
        health_after = client.get("/health")
        assert health_after.status_code == 200
        assert health_after.json()["in_flight"] == 0

    # Shutdown drains durable cleanly (stop called exactly once)
    assert durable.stopped_event.wait(timeout=5.0), "durable.stop was not called on shutdown"
    assert durable.starts == 1
    assert durable.stops == 1


def test_t10_22_concurrent_ready_notifications_start_durable_exactly_once(monkeypatch):
    durable = _FakeDurable()
    _patch_runtime_env(monkeypatch, durable)

    captured_on_ready = []
    orig_start_bg = tombstone.start_background

    def capture_start_bg(state, pool, ledger, service, **kw):
        on_ready = kw.get("on_ready")
        if on_ready is not None:
            captured_on_ready.append(on_ready)
        return orig_start_bg(state, pool, ledger, service, every=60.0, **{k: v for k, v in kw.items() if k != "every"})

    calls = 0

    def fail_always(pool, ledger, forget):
        nonlocal calls
        calls += 1
        raise RuntimeError("still failing")

    monkeypatch.setattr(tombstone, "reconcile", fail_always)
    monkeypatch.setattr(tombstone, "start_background", capture_start_bg)

    services = _make_services(durable)
    app = create_app(services)

    with TestClient(app, base_url="http://127.0.0.1"):
        assert len(captured_on_ready) == 1, "app.py must wire an on_ready callback into tombstone.start_background"
        barrier = threading.Barrier(4)
        errors: list[BaseException] = []

        def worker():
            try:
                barrier.wait(timeout=5.0)
                captured_on_ready[0]()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        assert not errors
        assert durable.starts == 1

    assert durable.stops == 1


def test_t10_22_failed_durable_start_on_recovery_keeps_memory_closed_until_retry_succeeds(monkeypatch):
    durable = _FakeDurable(fail_first=True)
    _patch_runtime_env(monkeypatch, durable)

    attempts = 0

    def fake_reconcile(pool, ledger, forget):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("startup reconcile failed")
        return tombstone.ReconcileReport()

    orig_start_bg = tombstone.start_background
    monkeypatch.setattr(tombstone, "reconcile", fake_reconcile)
    monkeypatch.setattr(
        tombstone,
        "start_background",
        lambda state, pool, ledger, service, **kw: orig_start_bg(
            state, pool, ledger, service, every=0.02, **{k: v for k, v in kw.items() if k != "every"}
        ),
    )

    services = _make_services(durable)
    app = create_app(services)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert durable.started_event.wait(timeout=5.0), "retry after failed durable.start must eventually start durable"
        wait = threading.Event()
        for _ in range(100):
            if app.state.memory_ready:
                break
            wait.wait(0.02)
        assert app.state.memory_ready is True
        assert durable.starts == 1
        assert client.get("/health/ready").status_code == 200

    assert durable.stops == 1


def test_t10_22_control_normal_startup_starts_and_stops_durable_once(monkeypatch):
    durable = _FakeDurable()
    _patch_runtime_env(monkeypatch, durable)
    monkeypatch.setattr(tombstone, "reconcile", lambda pool, ledger, forget: tombstone.ReconcileReport())

    services = _make_services(durable)
    app = create_app(services)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert app.state.memory_ready is True
        assert durable.starts == 1
        assert client.get("/health/ready").status_code == 200
        assert client.get("/health").status_code == 200

    assert durable.starts == 1
    assert durable.stops == 1
