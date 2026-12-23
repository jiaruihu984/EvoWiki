"""C6 service shutdown & hot-reload regression tests (R-13 wiring):
- `stop_runtime()` explicitly shuts down `services.assistant` and `services.page_fit_prefetcher`
  (and handles `None` / stub services safely).
- `reload_models()` cancels `page_fit_prefetcher` and explicitly calls `shutdown(wait=False)`
  on the previous `svc.assistant` (closing its `AsyncCompactor` thread pool) before replacing it.
- Across multiple reload cycles, old thread pools exit cleanly and the new service stays usable.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from evowiki.assistant.async_compact import AsyncCompactor
from evowiki.assistant.service import AssistantService
from evowiki.service import deps
from evowiki.service.app import create_app
from evowiki.service.wiring.assistant_wiring import _ManagedAssistantService
from evowiki.wikiapp.page_fit_prefetch import PageFitPrefetcher
from tests.runtime.helpers import T0, FixedClock


def _fake_assistant_with_compactor(*, managed: bool = True) -> tuple[AssistantService, AsyncCompactor]:
    compactor = AsyncCompactor(max_workers=1)
    # Spin up at least one real worker thread in the pool so we can verify thread exit on shutdown.
    fut = compactor._pool.submit(lambda: "warm")
    assert fut.result(timeout=2.0) == "warm"
    fake_deps = SimpleNamespace(async_compactor=compactor)
    cls = _ManagedAssistantService if managed else AssistantService
    svc = cls(fake_deps, applier=SimpleNamespace(), runs=SimpleNamespace(user_busy=lambda _u: False))
    return svc, compactor


def test_f22_stop_runtime_shuts_down_assistant_and_prefetcher():
    """App lifespan shutdown explicitly shuts down assistant + page_fit_prefetcher."""
    assistant, compactor = _fake_assistant_with_compactor(managed=False)
    prefetcher = PageFitPrefetcher(max_workers=2, enabled=True)
    # Start a worker thread on prefetcher pool too
    assert prefetcher._pool is not None
    assert prefetcher._pool.submit(lambda: 42).result(timeout=2.0) == 42

    services = SimpleNamespace(
        pool=None,
        clock=FixedClock(T0),
        durable=None,
        forget=None,
        forget_ledger=None,
        assistant=assistant,
        page_fit_prefetcher=prefetcher,
    )
    app = create_app(services)
    with TestClient(app, base_url="http://127.0.0.1"):
        assert not compactor._closed
        assert not prefetcher._closed

    assert compactor._closed is True
    assert compactor._pool._shutdown is True
    assert prefetcher._closed is True
    assert prefetcher._pool is None


def test_f22_stop_runtime_guards_none_services():
    """App lifespan shutdown does not fail when assistant or page_fit_prefetcher is None/absent."""
    services = SimpleNamespace(
        pool=None,
        clock=FixedClock(T0),
        durable=None,
        forget=None,
        forget_ledger=None,
        assistant=None,
        page_fit_prefetcher=None,
    )
    with TestClient(create_app(services), base_url="http://127.0.0.1"):
        pass


def test_f22_reload_models_shuts_down_old_assistant_pools_across_multiple_cycles(monkeypatch):
    """Multiple `refresh_models()` / `reload_models()` cycles shut down every replaced
    `svc.assistant` (with `wait=False`), let old `async-compact` threads exit cleanly,
    cancel `page_fit_prefetcher`, and leave the new service usable."""
    class _FakePool:
        conninfo = "postgresql://fake"
        closed = False

        def close(self):
            self.closed = True

    class _FakeDurable:
        def __init__(self, *args, **kwargs):
            self.schedules = False
            self.running = False
            self.after_launch = []
            self.sources = None
            self.matches = None
            self.exams = None
            self.groups = None
            self.forget_retry = None
            self.source_runs = None

    created_assistants: list[tuple[AssistantService, AsyncCompactor, list[bool]]] = []

    def fake_build_assistant(*args, **kwargs):
        a, comp = _fake_assistant_with_compactor(managed=True)
        calls: list[bool] = []
        orig_shutdown = a.shutdown

        def tracked_shutdown(*, wait: bool = False) -> None:
            calls.append(wait)
            orig_shutdown(wait=wait)

        a.shutdown = tracked_shutdown  # type: ignore[method-assign]
        created_assistants.append((a, comp, calls))
        return a

    monkeypatch.setattr(deps, "runtime_gateway_config", lambda env: None)
    monkeypatch.setattr(deps, "make_pool", lambda url: _FakePool())
    monkeypatch.setattr(deps, "prepare_runtime", lambda pool, policy, now: SimpleNamespace(policy=policy))
    monkeypatch.setattr(deps, "embedder_from_env", lambda env: SimpleNamespace())
    monkeypatch.setattr(deps, "source_embedder_from_env", lambda env, emb: emb)
    monkeypatch.setattr(deps, "build_forget", lambda env, pool, clock: (None, None))
    monkeypatch.setattr(deps, "PgLibrary", lambda pool: SimpleNamespace())
    monkeypatch.setattr(deps, "PgMemoryFileStore", lambda pool: SimpleNamespace(forget_generation=lambda u: 0))
    monkeypatch.setattr(deps, "DurableRuntime", _FakeDurable)
    monkeypatch.setattr(deps, "DbosPageRuns", lambda store: SimpleNamespace())
    monkeypatch.setattr(deps, "PgPageRunStore", lambda pool: SimpleNamespace())
    monkeypatch.setattr(deps, "DbosSourceRuns", lambda pool: SimpleNamespace())
    monkeypatch.setattr(deps, "DbosTurnRuns", lambda conninfo: SimpleNamespace(user_busy=lambda u: False))
    monkeypatch.setattr(deps, "import_deps", lambda svc, **kw: SimpleNamespace())
    monkeypatch.setattr(deps, "match_deps", lambda svc: SimpleNamespace())
    monkeypatch.setattr(deps, "exam_deps", lambda svc, **kw: SimpleNamespace())
    monkeypatch.setattr(deps, "naming_deps", lambda svc: SimpleNamespace())
    monkeypatch.setattr(deps, "register_page_actions", lambda svc, ledger: None)
    monkeypatch.setattr(deps, "WriteQueue", lambda *a, **kw: SimpleNamespace(path_changed=lambda *x: None, kick_soon=lambda *x: None))
    monkeypatch.setattr(deps, "_cancel_on_path_changes", lambda q: None)
    monkeypatch.setattr(deps, "_kick_on_path_changes", lambda q: None)
    monkeypatch.setattr(deps, "build_page_readers", lambda *a, **kw: (None, None, None))
    monkeypatch.setattr(deps, "build_deep", lambda *a, **kw: SimpleNamespace(tag="deep"))
    monkeypatch.setattr(deps, "build_assistant", fake_build_assistant)

    reload_seq = [0]

    def fake_model_gateway(*args, **kwargs):
        reload_seq[0] += 1
        cfg = SimpleNamespace(generator=SimpleNamespace(provider="deepseek"))
        choice = SimpleNamespace(configs={}, health_since=T0)
        return (
            SimpleNamespace(tag=f"gw-{reload_seq[0]}"),
            choice,
            None,
            (cfg, {}, {}, SimpleNamespace()),
        )

    monkeypatch.setattr(deps, "_model_gateway", fake_model_gateway)
    monkeypatch.setattr(deps, "runtime_deep_config", lambda env: SimpleNamespace())
    monkeypatch.setattr(deps, "runtime_writer_configs", lambda env: {})
    monkeypatch.setattr(deps, "default_model", lambda cfg: None)
    monkeypatch.setattr(deps, "user_model", lambda *a, **kw: None)

    svc = deps.build_services(
        {"EVOWIKI_DATABASE_URL": "postgresql://fake", "EVOWIKI_EMBEDDER": "hash"},
        clock=FixedClock(T0),
    )
    cancel_count = [0]
    orig_cancel_all = svc.page_fit_prefetcher.cancel_all

    def tracked_cancel_all():
        cancel_count[0] += 1
        orig_cancel_all()

    monkeypatch.setattr(svc.page_fit_prefetcher, "cancel_all", tracked_cancel_all)

    try:
        assert len(created_assistants) == 1
        # Perform 3 consecutive hot-reloads
        for cycle in range(1, 4):
            svc.refresh_models({"EVOWIKI_DATABASE_URL": "postgresql://fake", "EVOWIKI_EMBEDDER": "hash"})
            assert len(created_assistants) == cycle + 1
            _prev_assistant, prev_comp, prev_shutdown_calls = created_assistants[cycle - 1]
            cur_assistant, cur_comp, cur_shutdown_calls = created_assistants[cycle]
            assert prev_shutdown_calls == [False]  # explicitly called shutdown(wait=False)
            assert prev_comp._closed is True
            assert prev_comp._pool._shutdown is True
            assert svc.assistant is cur_assistant
            assert cur_comp._closed is False
            assert cur_shutdown_calls == []
            # New service's compactor pool remains fully usable!
            assert cur_comp._pool.submit(lambda c=cycle: c * 10).result(timeout=2.0) == cycle * 10

        assert cancel_count[0] >= 3
        # Verify old worker threads exit cleanly
        old_threads = [
            t
            for _a, comp, _calls in created_assistants[:-1]
            for t in list(comp._pool._threads)
        ]
        deadline = time.monotonic() + 3.0
        while any(t.is_alive() for t in old_threads) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert all(not t.is_alive() for t in old_threads)
        # Active prefetcher remains usable after reloads
        assert svc.page_fit_prefetcher._pool is not None
        assert svc.page_fit_prefetcher._pool.submit(lambda: "ok").result(timeout=2.0) == "ok"
    finally:
        if svc.assistant is not None:
            svc.assistant.shutdown(wait=True)
        svc.page_fit_prefetcher.shutdown(wait=True)
        # Ensure all threads from the final assistant exited too
        final_threads = list(created_assistants[-1][1]._pool._threads)
        for t in final_threads:
            t.join(timeout=2.0)
        assert all(not t.is_alive() for t in final_threads if t is not threading.current_thread())
