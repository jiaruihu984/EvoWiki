"""scripts/evowiki_ctl.py: port choice, vault guard, plugin freshness, data.json sync, process ownership."""

import argparse
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

import psutil
import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "evowiki_ctl.py"


@pytest.fixture(scope="module")
def ev():
    spec = importlib.util.spec_from_file_location("evowiki_launcher", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_preferred_port_is_used_when_free(ev):
    assert ev.choose_port(8002, free=lambda p: True) == 8002


def test_no_free_port_fails_closed(ev):
    with pytest.raises(ev.Refused):
        ev.choose_port(8002, free=lambda p: False)


def test_foreign_managed_vault_is_refused(ev, tmp_path):
    vault = tmp_path / "wiki"
    (vault / ".obsidian").mkdir(parents=True)
    marker = vault / ".evowiki-owner.json"
    marker.write_text(json.dumps({"instance_root": str(tmp_path / "other")}))
    with pytest.raises(ev.Refused):
        ev.check_vault(vault, tmp_path)
    marker.write_text("{broken")
    with pytest.raises(ev.Refused):
        ev.check_vault(vault, tmp_path)
    marker.write_text(json.dumps({"instance_root": str(tmp_path)}))
    ev.check_vault(vault, tmp_path)
    marker.unlink()
    ev.check_vault(vault, tmp_path)  # explicitly selected ordinary Obsidian vault
    with pytest.raises(ev.Refused):
        ev.check_vault(tmp_path, tmp_path)


def test_needs_build_follows_source_mtimes(ev, tmp_path):
    (tmp_path / "src").mkdir()
    src_file = tmp_path / "src" / "main.ts"
    src_file.write_text("x")
    assert ev.needs_build(tmp_path)                    # no main.js yet
    out = tmp_path / "main.js"
    out.write_text("built")
    now = time.time()
    os.utime(src_file, (now - 100, now - 100))
    os.utime(out, (now, now))
    assert not ev.needs_build(tmp_path)
    os.utime(src_file, (now + 100, now + 100))
    assert ev.needs_build(tmp_path)


def test_sync_settings_changes_only_server_url(ev, tmp_path):
    data = tmp_path / "data.json"
    assert ev.sync_settings(data, "http://127.0.0.1:8002") == "created"
    data.write_text(json.dumps({"settings": {"serverUrl": "http://127.0.0.1:8000", "userId": "u"},
                                "sessions": {"a": 1}}))
    assert ev.sync_settings(data, "http://127.0.0.1:8002") == "updated"
    assert json.loads(data.read_text()) == {"settings": {"serverUrl": "http://127.0.0.1:8002", "userId": "u"},
                                            "sessions": {"a": 1}}
    assert ev.sync_settings(data, "http://127.0.0.1:8002") == "same"
    data.write_text("{broken")
    with pytest.raises(ev.Refused):
        ev.sync_settings(data, "http://127.0.0.1:8002")
    assert data.read_text() == "{broken"               # left as it was


def test_owned_process_checks_start_time(ev):
    me = psutil.Process()
    assert ev.owned_process({"pid": me.pid, "create_time": me.create_time()}).pid == me.pid
    assert ev.owned_process({"pid": me.pid, "create_time": me.create_time() - 3600}) is None  # pid reused
    assert ev.owned_process(None) is None
    assert ev.owned_process({}) is None


def test_read_env_parses_without_exporting(ev, tmp_path):
    env = tmp_path / ".env"
    env.write_text('# c\nEVOWIKI_DATABASE_URL="postgresql://u@127.0.0.1:15432/db"\nX=1\n', encoding="utf-8")
    assert ev.read_env(env) == {"EVOWIKI_DATABASE_URL": "postgresql://u@127.0.0.1:15432/db", "X": "1"}
    assert "X" not in os.environ


# ---------- up --from live / supervise: tmp repos and fakes only ----------

def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout.strip()


def test_live_constants_mirror_forge_limits(ev):
    from evowiki.forge import limits
    assert ev.LIVE_ROOT == Path(limits.LIVE_ROOT) and ev.LIVE_BRANCH == limits.LIVE_BRANCH
    assert ev.SUPERVISE_POLL_S == limits.SUPERVISE_POLL_S


def test_live_backend_cmd_sets_commit(ev, tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "git_head_full", lambda root: "f" * 40)
    paths = ev.Paths(tmp_path, tmp_path / "live", tmp_path / "vault")
    paths.run.mkdir(parents=True)
    ev.write_backend_cmd(paths, 8002, "uv", bot=True, commit="abc", live=True)
    text = paths.backend_cmd.read_text(encoding="utf-8")
    assert 'set "EVOWIKI_COMMIT=abc"' in text and "EVOWIKI_LIVE_ROOT" in text
    ev.write_backend_cmd(paths, 8002, "uv", bot=True)
    assert 'set "EVOWIKI_COMMIT=' + "f" * 40 in paths.backend_cmd.read_text(encoding="utf-8")
    assert "EVOWIKI_LIVE_ROOT" not in paths.backend_cmd.read_text(encoding="utf-8")


def test_supervisor_cmd_runs_supervise_from_live_and_loops_on_restart_code(ev, tmp_path):
    paths = ev.Paths(tmp_path, tmp_path / "live", tmp_path / "vault")
    paths.run.mkdir(parents=True)
    ev.write_supervisor_cmd(paths, 8003, "uv")
    text = paths.supervisor_cmd.read_text(encoding="utf-8")
    assert "supervise --port 8003" in text and (tmp_path / "live").as_posix() in text
    assert str(paths.supervisor_log) in text and f"=={ev.RESTART_CODE}" in text


def test_ensure_live_creates_branch_from_master_once(ev, git_repo, tmp_path):
    live = tmp_path / "rsi-live"
    ev.ensure_live(git_repo, live)
    assert (live / ".git").exists()
    assert _git(live, "rev-parse", "--abbrev-ref", "HEAD") == ev.LIVE_BRANCH
    head1 = ev.git_head(live)
    (live / "landed.txt").write_text("forge", encoding="utf-8")
    _git(live, "add", "-A")
    _git(live, "commit", "-q", "-m", "landed")
    head2 = ev.git_head_full(live)
    ev.ensure_live(git_repo, live)                       # idempotent, never resets
    assert ev.git_head_full(live) == head2 and ev.git_head(live) != head1


def test_ensure_live_reuses_existing_branch_without_reset(ev, git_repo, tmp_path):
    _git(git_repo, "branch", ev.LIVE_BRANCH)
    wt = tmp_path / "wt"
    _git(git_repo, "worktree", "add", "-q", str(wt), ev.LIVE_BRANCH)
    (wt / "x.txt").write_text("x", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "on live")
    tip = ev.git_head_full(wt)
    _git(git_repo, "worktree", "remove", str(wt))
    live = tmp_path / "rsi-live"
    ev.ensure_live(git_repo, live)
    assert ev.git_head_full(live) == tip                 # the branch kept its commits


def test_ensure_live_refuses_foreign_dir(ev, git_repo, tmp_path):
    (tmp_path / "rsi-live").mkdir()
    (tmp_path / "rsi-live" / "x.txt").write_text("mine")
    with pytest.raises(ev.Refused):
        ev.ensure_live(git_repo, tmp_path / "rsi-live")
    assert (tmp_path / "rsi-live" / "x.txt").read_text() == "mine"


def test_ensure_live_refuses_worktree_on_another_branch(ev, git_repo, tmp_path):
    other = tmp_path / "rsi-live"
    _git(git_repo, "worktree", "add", "-q", "-b", "other", str(other), "master")
    with pytest.raises(ev.Refused):
        ev.ensure_live(git_repo, other)


def _live_paths(ev, tmp_path, state=None):
    paths = ev.Paths(tmp_path, tmp_path / "live", tmp_path / "vault")
    paths.run.mkdir(parents=True, exist_ok=True)
    if state is not None:
        ev.save_state(paths.state, state)
    return paths


def test_launcher_backend_only_restarts_owned(ev, tmp_path, monkeypatch):
    paths = _live_paths(ev, tmp_path, {})
    killed, launched = [], []
    b = ev.LauncherBackend(paths, 8002, kill=killed.append,
                           launch=lambda *a, **k: launched.append((a, k)))
    with pytest.raises(ev.Refused, match="不是本脚本启动的"):
        b.restart()
    assert killed == [] and launched == []
    me = psutil.Process()
    ev.save_state(paths.state, {"backend": {"pid": me.pid, "create_time": me.create_time(),
                                            "port": 8002, "bot": False, "root": str(paths.root),
                                            "instance_root": str(paths.main)}})
    monkeypatch.setattr(psutil.Process, "cwd", lambda self: str(paths.root))
    monkeypatch.setattr(ev, "git_head_full", lambda root: "f" * 40)
    b.restart()
    assert [p.pid for p in killed] == [me.pid]
    (_args, kw), = launched
    assert kw["commit"] == "f" * 40 and kw["live"] is True and kw["bot"] is False


def test_launcher_backend_http_fails_closed(ev, tmp_path):
    def boom(*a, **k):
        raise OSError("refused")
    b = ev.LauncherBackend(_live_paths(ev, tmp_path, {}), 8002, http=boom)
    assert b.health() is None and b.smoke() is False


def test_canary_reads_the_real_app_database(ev, tmp_path, pool):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from evowiki.service.app import create_app

    client = TestClient(create_app(SimpleNamespace(pool=pool, durable=None)), base_url="http://127.0.0.1")
    seen = []

    def http(method, url, *args):
        from urllib.parse import urlsplit
        path = urlsplit(url).path
        seen.append(path)
        response = client.request(method, path)
        return response.status_code, response.content

    backend = ev.LauncherBackend(_live_paths(ev, tmp_path, {}), 8002, http=http)
    assert backend.smoke() is True
    assert seen == ["/health/ready"]
    assert client.get("/versions").status_code == 404


def test_failed_drain_prevents_automatic_restart(ev, tmp_path):
    backend = ev.LauncherBackend(_live_paths(ev, tmp_path, {}), 8002,
                                http=lambda *a: (500, b""))
    with pytest.raises(ev.Refused, match="取消本次更新"):
        backend.drain(True)


def test_gpu_backend_uses_gpu_extra_and_starts_drained_on_restart(ev, tmp_path, monkeypatch):
    paths = _live_paths(ev, tmp_path, {})
    paths.env.write_text("EVOWIKI_EMBED_PROVIDERS=cuda\n", encoding="utf-8")
    monkeypatch.delenv("EVOWIKI_EMBED_PROVIDERS", raising=False)
    monkeypatch.setattr(ev, "git_head_full", lambda root: "f" * 40)
    ev.write_backend_cmd(paths, 8002, "uv", True, live=True, start_drained=True)
    command = paths.backend_cmd.read_text(encoding="utf-8")
    assert "--no-sync" in command and "--reinstall-package" not in command
    assert 'set "EVOWIKI_START_DRAINED=1"' in command
    assert 'set "EVOWIKI_EMBED_PROVIDERS=cuda"' in command


class _FakeLive:
    def __init__(self, bases):
        self.bases = list(bases)

    def merge_base(self, a, b):
        return self.bases.pop(0) if len(self.bases) > 1 else self.bases[0]


def _tick(ev, paths, step, *, env=None, pool=None, bases=("m1",)):
    return ev.supervise_tick(paths, pool=pool, backend=object(), live=_FakeLive(bases), main=object(),
                             step=step, now=lambda: None, env=env if env is not None else {},
                             forge_on=lambda pool: True)


def test_supervise_kill_switch_still_reverts(ev, tmp_path):
    from evowiki.forge.patch.live import StepResult
    seen = []

    def step(pool, **kw):
        seen.append(kw["landings"])
        return StepResult("reverted", ("fc_1",))

    paths = _live_paths(ev, tmp_path, {})
    r, reexec = _tick(ev, paths, step, env={"EVOWIKI_FORGE": "off"})
    assert seen == [False] and r.did == "reverted" and not reexec       # step still ran: undo works
    r, _ = ev.supervise_tick(paths, pool=None, backend=object(), live=_FakeLive(["m1"]), main=object(),
                             step=step, now=lambda: None, env={}, forge_on=lambda pool: False)
    assert seen == [False, False]
    _tick(ev, paths, step)
    assert seen == [False, False, True]


def test_forge_switch_error_fails_closed(ev):
    def broken(pool):
        raise RuntimeError("db down")
    assert ev.landings_allowed(None, {}, {}, forge_on=broken)[0] is False


def test_supervise_pauses_after_fallback_and_resume_clears(ev, tmp_path):
    from evowiki.forge.patch.live import StepResult
    seen = []
    results = [StepResult("canary_failed", ("fc_1",), "fallback:pre-tick；服务没有响应"),
               StepResult("nothing")]

    def step(pool, **kw):
        seen.append(kw["landings"])
        return results.pop(0)

    paths = _live_paths(ev, tmp_path, {})
    _tick(ev, paths, step)
    state = ev.load_state(paths.state)
    assert "启动失败" in state["live_paused"]
    _tick(ev, paths, step)
    assert seen == [True, False]                       # paused: only reverts are served
    ev.resume_live(paths)
    assert "live_paused" not in ev.load_state(paths.state)


def test_supervise_pauses_after_two_canary_failures_in_a_row(ev, tmp_path):
    from evowiki.forge.patch.live import StepResult
    results = [StepResult("canary_failed", ("a",), "x"), StepResult("landed", ("b",)),
               StepResult("canary_failed", ("c",), "x"), StepResult("canary_failed", ("d",), "x")]
    paths = _live_paths(ev, tmp_path, {})
    for _ in range(3):
        _tick(ev, paths, lambda pool, **kw: results.pop(0))
        assert "live_paused" not in ev.load_state(paths.state)
    _tick(ev, paths, lambda pool, **kw: results.pop(0))
    assert ev.load_state(paths.state)["live_paused"]


def test_supervise_reexecs_after_rebase(ev, tmp_path):
    from evowiki.forge.patch.live import StepResult
    paths = _live_paths(ev, tmp_path, {})
    _, reexec = _tick(ev, paths, lambda pool, **kw: StepResult("rebased"))
    assert reexec
    _, reexec = _tick(ev, paths, lambda pool, **kw: StepResult("landed", ("a",)), bases=("m1", "m2"))
    assert reexec                                      # rebase + landing in one tick
    _, reexec = _tick(ev, paths, lambda pool, **kw: StepResult("landed", ("a",)), bases=("m1", "m1"))
    assert not reexec


def test_supervise_exits_when_backend_not_owned(ev, tmp_path):
    paths = _live_paths(ev, tmp_path, {})
    assert ev.supervise(paths, 8002, tick=lambda: pytest.fail("ticked"), sleep=lambda s: None) == 1


def test_supervise_loop_reexecs_with_restart_code(ev, tmp_path, monkeypatch):
    from evowiki.forge.patch.live import StepResult
    paths = _live_paths(ev, tmp_path, {})
    monkeypatch.setattr(ev, "backend_proc", lambda state: psutil.Process())
    ticks = [(StepResult("nothing"), False), (StepResult("rebased"), True)]
    slept = []
    rc = ev.supervise(paths, 8002, tick=lambda: ticks.pop(0), sleep=slept.append)
    assert rc == ev.RESTART_CODE and slept == [ev.SUPERVISE_POLL_S]


def test_down_stops_owned_supervisor_before_backend(ev, tmp_path, monkeypatch):
    order = []
    from types import SimpleNamespace

    sup, back = SimpleNamespace(cwd=lambda: str(tmp_path)), object()
    state = {"supervisor": {"pid": 1, "create_time": 0, "instance_root": str(tmp_path), "root": str(tmp_path)},
             "backend": {"pid": 2, "create_time": 0, "port": 8002}}
    paths = _live_paths(ev, tmp_path, state)
    monkeypatch.setattr(ev, "owned_process",
                        lambda e: {1: sup, 2: back}.get((e or {}).get("pid")))
    monkeypatch.setattr(ev, "kill_tree", lambda p: order.append("supervisor" if p is sup else "backend"))
    monkeypatch.setattr(ev, "owned_backend", lambda p, s: back)
    monkeypatch.setattr(ev, "stop_owned_backend", lambda p, s: order.append("backend"))
    ev.cmd_down(paths, argparse.Namespace(db=False, port=8002))
    assert order == ["supervisor", "backend"]
    assert "supervisor" not in ev.load_state(paths.state)


def test_step_db_explains_a_port_windows_reserved(ev, monkeypatch, tmp_path):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.env.write_text("EVOWIKI_DATABASE_URL=postgresql://postgres:@127.0.0.1:9800/postgres\n", encoding="utf-8")
    log = ev.dev_db.log_path(paths.data_dir)
    log.write_text("an older run\n")
    started = []

    def fake_run(cmd, **kw):
        started.append(cmd)
        log.write_text('an older run\nLOG:  could not bind IPv4 address "127.0.0.1": Permission denied\n')
        return subprocess.CompletedProcess(cmd, 1, "", "pg_ctl: could not start server")
    monkeypatch.setattr(ev.dev_db, "_info", lambda d: None)
    monkeypatch.setattr(ev.dev_db, "excluded_ranges", lambda text=None: [(9767, 9866)])
    monkeypatch.setattr(ev, "port_free", lambda port: True)            # taken between the check and the start
    monkeypatch.setattr(ev.subprocess, "run", fake_run)
    with pytest.raises(ev.Refused) as e:
        ev.step_db(paths, {})
    assert started[0][-2:] == ["--port", "9800"]                       # the port in .env
    msg = str(e.value)
    assert "9767–9866" in msg and "net stop winnat" in msg and str(paths.env) in msg


def test_a_taken_database_port_moves_to_a_free_one_in_env(ev, monkeypatch, tmp_path):
    """A first start on a computer where 15432 is in use, or reserved by Windows, used to stop and ask for a .env edit."""
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.env.write_bytes(b"# a note :15432/\r\nEVOWIKI_DATABASE_URL=postgresql://evowiki_app:@127.0.0.1:15432/postgres\r\n"
                          b"EVOWIKI_ADMIN_DATABASE_URL=postgresql://postgres:@127.0.0.1:15432/postgres\r\nKEY=x:15432/\r\n")
    monkeypatch.setattr(ev, "port_free", lambda port: port >= 15434)
    assert ev.move_db_port(paths, 15432) == 15434
    assert paths.env.read_bytes() == (
        b"# a note :15432/\r\nEVOWIKI_DATABASE_URL=postgresql://evowiki_app:@127.0.0.1:15434/postgres\r\n"
        b"EVOWIKI_ADMIN_DATABASE_URL=postgresql://postgres:@127.0.0.1:15434/postgres\r\nKEY=x:15432/\r\n")
    assert ev.move_db_port(paths, 15434) == 15434


def test_step_db_refuses_a_remote_env_url(ev, tmp_path):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.env.write_text("EVOWIKI_DATABASE_URL=postgresql://u:secret@db.example:5432/x\n", encoding="utf-8")
    with pytest.raises(ev.Refused, match="主机") as e:
        ev.step_db(paths, {})
    assert "secret" not in str(e.value)


SVC = {"name": "EvoWikiPG", "status": "stopped", "port": 15432}


def _env_15432(ev, tmp_path):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.env.write_text("EVOWIKI_DATABASE_URL=postgresql://postgres:@127.0.0.1:15432/postgres\n", encoding="utf-8")
    return paths


def test_step_db_uses_the_windows_service_when_it_serves_the_data_dir(ev, monkeypatch, tmp_path):
    paths = _env_15432(ev, tmp_path)
    monkeypatch.setattr(ev.dev_db, "service_info", lambda d: SVC)
    monkeypatch.setattr(ev.dev_db, "ensure_service", lambda d, port, name: "started")
    monkeypatch.setattr(ev.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("dev_db.py run")))
    state = {}
    assert ev.step_db(paths, state).endswith(":15432/postgres")
    assert state["db"] == {"service": "EvoWikiPG", "data_dir": str(paths.data_dir.resolve())}


def test_step_db_service_failure_fails_closed(ev, monkeypatch, tmp_path):
    paths = _env_15432(ev, tmp_path)
    monkeypatch.setattr(ev.dev_db, "service_info", lambda d: SVC)

    def denied(d, port, name):
        raise RuntimeError("sc start EvoWikiPG 失败（错误 5）")
    monkeypatch.setattr(ev.dev_db, "ensure_service", denied)
    with pytest.raises(ev.Refused, match="错误 5"):
        ev.step_db(paths, {})


def test_down_db_preserves_the_shared_service(ev, monkeypatch, tmp_path):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    stopped = []
    monkeypatch.setattr(ev.dev_db, "service_info", lambda d: {**SVC, "status": "running"})
    monkeypatch.setattr(ev.dev_db, "stop_service", lambda name: stopped.append(name))
    monkeypatch.setattr(ev, "is_evowiki", lambda port, timeout=2.0: False)
    ev.cmd_down(paths, argparse.Namespace(db=True, port=8002))
    assert stopped == []


def test_backend_log_is_rotated_before_a_launch(ev, monkeypatch, tmp_path):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.run.mkdir()
    paths.backend_log.write_bytes(b"x" * (ev.dev_db.LOG_MAX_BYTES + 1))
    monkeypatch.setattr(ev.shutil, "which", lambda n: "uv")
    monkeypatch.setattr(ev, "git_head_full", lambda root: "f" * 40)
    monkeypatch.setattr(ev.dev_db, "start_detached", lambda cmd, cwd: (9, 0))
    with pytest.raises(ev.Refused, match="WMI"):
        ev.launch_backend(paths, 8002, {}, bot=False)
    assert (paths.run / "backend.log.1").stat().st_size == ev.dev_db.LOG_MAX_BYTES + 1
    assert not paths.backend_log.exists()


def test_title_only_server_is_never_reused(ev, monkeypatch):
    monkeypatch.setattr(ev, "is_evowiki", lambda port, **kw: True)
    assert ev.choose_port(19000, free=lambda port: port == 19001) == 19001


def test_identity_requires_exact_commit_instance_and_contract(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    monkeypatch.setattr(ev, "git_head_full", lambda root: "new-version")
    health = {"commit": "new-version", "instance_root": str(tmp_path), "protocol_version": 4}
    assert ev.matches_identity(paths, health)
    assert not ev.matches_identity(paths, {**health, "commit": "old-version"})
    assert not ev.matches_identity(paths, {**health, "instance_root": str(tmp_path / "other")})
    assert not ev.matches_identity(paths, {"commit": "new-version"})


def test_safe_stop_waits_for_drain_and_work_before_killing(ev, tmp_path, monkeypatch):
    paths = _live_paths(ev, tmp_path, {"backend": {"port": 19000}})
    class Process:
        def wait(self, timeout):
            assert (paths.run / "stop-19000").exists()
            events.append("shutdown")
            raise psutil.TimeoutExpired(timeout)

    proc = Process()
    events = []
    health = [{"drained": True, "in_flight": 1}, {"drained": True, "in_flight": 0}]
    monkeypatch.setattr(ev, "owned_backend", lambda p, s: proc)
    monkeypatch.setattr(ev, "listener_owned", lambda p, port: True)
    monkeypatch.setattr(ev.LauncherBackend, "drain", lambda self, on: events.append("drain"))
    monkeypatch.setattr(ev.LauncherBackend, "health", lambda self: health.pop(0))
    monkeypatch.setattr(ev.time, "sleep", lambda seconds: events.append("wait"))
    monkeypatch.setattr(ev, "kill_tree", lambda p: events.append("kill"))
    ev.stop_owned_backend(paths, ev.load_state(paths.state))
    assert events == ["drain", "wait", "shutdown", "kill"]
    assert "backend" not in ev.load_state(paths.state)


def test_drain_timeout_preserves_process_and_state(ev, tmp_path, monkeypatch):
    paths = _live_paths(ev, tmp_path, {"backend": {"port": 19000}})
    monkeypatch.setattr(ev, "owned_backend", lambda p, s: object())
    monkeypatch.setattr(ev, "listener_owned", lambda p, port: True)
    monkeypatch.setattr(ev.LauncherBackend, "drain", lambda self, on: None)
    monkeypatch.setattr(ev.LauncherBackend, "health", lambda self: {"drained": True, "in_flight": 1})
    monkeypatch.setattr(ev, "DRAIN_TIMEOUT", 0)
    monkeypatch.setattr(ev, "kill_tree", lambda p: pytest.fail("must not kill in-flight work"))
    with pytest.raises(ev.Refused, match="排空等待"):
        ev.stop_owned_backend(paths, ev.load_state(paths.state))
    assert "backend" in ev.load_state(paths.state)


@pytest.mark.parametrize("answers", [False, True])
def test_a_backend_that_never_answers_can_still_be_stopped(ev, tmp_path, monkeypatch, answers):
    """A stuck backend cannot drain: without this neither `down` nor an update could ever end it."""
    paths = _live_paths(ev, tmp_path, {"backend": {"port": 19000}})
    killed = []

    class Process:
        def wait(self, timeout):
            raise psutil.TimeoutExpired(timeout)

    def refuse(self, on):
        raise ev.Refused("无法暂停新请求")

    monkeypatch.setattr(ev, "owned_backend", lambda p, s: Process())
    monkeypatch.setattr(ev, "listener_owned", lambda p, port: True)
    monkeypatch.setattr(ev.LauncherBackend, "drain", refuse)
    monkeypatch.setattr(ev.LauncherBackend, "health", lambda self: {"in_flight": 1} if answers else None)
    monkeypatch.setattr(ev, "HUNG_AFTER", 0.05)
    monkeypatch.setattr(ev.time, "sleep", lambda s: None)
    monkeypatch.setattr(ev, "kill_tree", killed.append)
    if answers:
        with pytest.raises(ev.Refused, match="无法暂停"):
            ev.stop_owned_backend(paths, ev.load_state(paths.state))
        assert killed == [] and "backend" in ev.load_state(paths.state)
    else:
        ev.stop_owned_backend(paths, ev.load_state(paths.state))
        assert len(killed) == 1 and "backend" not in ev.load_state(paths.state)


def test_pid_creation_time_alone_does_not_authorize_another_root(ev, tmp_path):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    me = psutil.Process()
    state = {"backend": {"pid": me.pid, "create_time": me.create_time(), "root": str(tmp_path / "foreign")}}
    with pytest.raises(ev.Refused, match="归属"):
        ev.owned_backend(paths, state)


def test_plugin_files_are_replaced_one_by_one_and_a_failure_leaves_complete_files(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.plugin_src.mkdir()
    paths.plugin_dest.mkdir(parents=True)
    for name in ev.PLUGIN_FILES:
        (paths.plugin_src / name).write_text("new", encoding="utf-8")
        (paths.plugin_dest / name).write_text("old", encoding="utf-8")
    (paths.plugin_dest / "data.json").write_text('{"sessions":{"mine":1}}', encoding="utf-8")
    (paths.plugin_dest / ".evowiki-install.json").write_text(
        json.dumps({"instance_root": str(paths.main)}), encoding="utf-8")
    stale = paths.plugin_dest.with_name(".evowiki-previous")      # left by the old whole-folder install
    stale.mkdir()
    (stale / "main.js").write_text("older", encoding="utf-8")
    monkeypatch.setattr(ev, "needs_build", lambda src: False)
    original = ev.os.replace
    def replace(source, target):
        if Path(target).name == "manifest.json":
            raise PermissionError("held open by Obsidian")
        return original(source, target)
    monkeypatch.setattr(ev.os, "replace", replace)
    with pytest.raises(PermissionError):
        ev.step_plugin(paths, 19000)
    contents = {name: (paths.plugin_dest / name).read_text(encoding="utf-8") for name in ev.PLUGIN_FILES}
    assert set(contents.values()) <= {"old", "new"} and contents["manifest.json"] == "old"
    assert json.loads((paths.plugin_dest / "data.json").read_text(encoding="utf-8"))["sessions"] == {"mine": 1}
    assert not stale.exists() and not list(paths.plugin_dest.glob("*.evowiki-tmp"))
    monkeypatch.setattr(ev.os, "replace", original)
    ev.step_plugin(paths, 19000)                                  # the same command again finishes it
    assert all((paths.plugin_dest / name).read_text(encoding="utf-8") == "new" for name in ev.PLUGIN_FILES)


def test_unmarked_complete_plugin_install_is_not_auto_claimed(ev, tmp_path, monkeypatch):
    # Revised under T02: a complete plugin installation lacking an owned install marker
    # (unknown origin, even with manifest id="evowiki") must never be auto-claimed.
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.plugin_src.mkdir()
    paths.plugin_dest.mkdir(parents=True)
    for name in ev.PLUGIN_FILES:
        (paths.plugin_src / name).write_text("new", encoding="utf-8")
        (paths.plugin_dest / name).write_text("directory", encoding="utf-8")
    (paths.plugin_dest / "manifest.json").write_text('{"id": "evowiki", "version": "0.1.0"}', encoding="utf-8")
    (paths.plugin_dest / "data.json").write_text('{"sessions":{"mine":1}}', encoding="utf-8")
    monkeypatch.setattr(ev, "needs_build", lambda src: False)
    monkeypatch.setattr(ev, "enable_managed_default_plugin", lambda p: None)
    monkeypatch.setattr(ev.shutil, "which", lambda name: "uv")
    with pytest.raises(ev.Refused, match="未知来源|自动认领"):
        ev.step_plugin(paths, 19000)
    assert (paths.plugin_dest / "main.js").read_text(encoding="utf-8") == "directory"
    assert (paths.plugin_dest / "styles.css").read_text(encoding="utf-8") == "directory"
    assert json.loads((paths.plugin_dest / "data.json").read_text(encoding="utf-8"))["sessions"] == {"mine": 1}
    assert not (paths.plugin_dest / ".evowiki-install.json").exists()


def test_plugin_of_another_id_without_marker_is_refused(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.plugin_dest.mkdir(parents=True)
    (paths.plugin_dest / "manifest.json").write_text('{"id": "something-else"}', encoding="utf-8")
    monkeypatch.setattr(ev.shutil, "which", lambda name: "uv")
    with pytest.raises(ev.Refused, match="另一个目录"):
        ev.step_plugin(paths, 19000)


@pytest.mark.skipif(os.name != "nt", reason="real Windows task scheduler query")
def test_autostart_preview_accepts_no_task_for_this_instance(ev, tmp_path):
    # Read-only: the fresh temporary instance has never registered a startup task.
    # A filtered Get-ScheduledTask query reports this normal absence as exit 1.
    ev._autostart(ev.Paths(tmp_path, tmp_path, tmp_path / "vault"), False)


def test_uninstall_preview_and_apply_preserve_notes_config_and_plugin_data(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.plugin_dest.mkdir(parents=True)
    paths.env.write_text("DEEPSEEK_API_KEY=local-only", encoding="utf-8")
    note = paths.vault / "my note.md"
    note.write_text("personal", encoding="utf-8")
    (paths.plugin_dest / "data.json").write_text('{"sessions":{"mine":1}}', encoding="utf-8")
    (paths.plugin_dest / ".evowiki-install.json").write_text(
        json.dumps({"instance_root": str(paths.main)}), encoding="utf-8")
    enabled = paths.vault / ".obsidian" / "community-plugins.json"
    enabled.write_text('["evowiki","other-plugin"]', encoding="utf-8")
    for name in ev.PLUGIN_FILES:
        (paths.plugin_dest / name).write_text("owned", encoding="utf-8")
    marker = paths.plugin_dest / ".evowiki-install.json"
    marker.write_text(json.dumps({"instance_root": str(tmp_path), "files": {name: ev.digest(paths.plugin_dest / name) for name in ev.PLUGIN_FILES}}), encoding="utf-8")
    monkeypatch.setattr(ev, "_autostart", lambda p, apply: None)
    monkeypatch.setattr(ev, "cmd_down", lambda p, a: 0)
    args = argparse.Namespace(port=19000, apply=False, remove_runtime=False, delete_data=False)
    assert ev.cmd_uninstall(paths, args) == 0
    assert marker.exists() and (paths.plugin_dest / "main.js").exists()
    assert json.loads(enabled.read_text(encoding="utf-8")) == ["evowiki", "other-plugin"]
    args.apply = True
    assert ev.cmd_uninstall(paths, args) == 0
    assert not marker.exists() and not (paths.plugin_dest / "main.js").exists()
    assert note.read_text(encoding="utf-8") == "personal" and paths.env.exists()
    assert (paths.plugin_dest / "data.json").exists()
    assert json.loads(enabled.read_text(encoding="utf-8")) == ["other-plugin"]


def test_uninstall_keeps_externally_replaced_plugin_and_enabled_list(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.plugin_dest.mkdir(parents=True)
    for name in ev.PLUGIN_FILES:
        (paths.plugin_dest / name).write_text("original", encoding="utf-8")
    marker = paths.plugin_dest / ".evowiki-install.json"
    marker.write_text(json.dumps({"instance_root": str(tmp_path), "files": {name: ev.digest(paths.plugin_dest / name) for name in ev.PLUGIN_FILES}}), encoding="utf-8")
    (paths.plugin_dest / "main.js").write_text("externally replaced", encoding="utf-8")
    enabled = paths.vault / ".obsidian" / "community-plugins.json"
    enabled.write_text('["evowiki","other-plugin"]', encoding="utf-8")
    monkeypatch.setattr(ev, "_autostart", lambda *a: None)
    monkeypatch.setattr(ev, "cmd_down", lambda *a: 0)
    args = argparse.Namespace(port=19000, apply=True, remove_runtime=False, delete_data=False)
    assert ev.cmd_uninstall(paths, args) == 0
    assert all((paths.plugin_dest / name).exists() for name in ev.PLUGIN_FILES) and marker.exists()
    assert json.loads(enabled.read_text(encoding="utf-8")) == ["evowiki", "other-plugin"]


def test_reinstall_reenables_only_the_owned_default_vault_plugin(ev, tmp_path, monkeypatch):
    from evowiki_run import initialize

    (tmp_path / ".env.example").write_text("DEEPSEEK_API_KEY=\n", encoding="utf-8")
    initialize(tmp_path)
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "EvoWiki")
    paths.plugin_src.mkdir()
    for name in ev.PLUGIN_FILES:
        (paths.plugin_src / name).write_text("owned", encoding="utf-8")
    enabled = paths.vault / ".obsidian" / "community-plugins.json"
    enabled.write_text('["other-plugin"]', encoding="utf-8")
    monkeypatch.setattr(ev, "needs_build", lambda *a: False)
    monkeypatch.setattr(ev, "_autostart", lambda *a: None)
    monkeypatch.setattr(ev, "cmd_down", lambda *a: 0)
    ev.step_plugin(paths, 19000)
    assert json.loads(enabled.read_text(encoding="utf-8")) == ["other-plugin", "evowiki"]
    args = argparse.Namespace(port=19000, apply=True, remove_runtime=False, delete_data=False)
    ev.cmd_uninstall(paths, args)
    assert json.loads(enabled.read_text(encoding="utf-8")) == ["other-plugin"]
    ev.step_plugin(paths, 19000)
    assert json.loads(enabled.read_text(encoding="utf-8")) == ["other-plugin", "evowiki"]


def test_runtime_uninstall_stops_owned_db_and_refuses_other_runtime_users(ev, tmp_path, monkeypatch):
    from types import SimpleNamespace

    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    (paths.vault / ".obsidian").mkdir(parents=True)
    runtime = tmp_path / ".venv"
    runtime.mkdir()
    calls = []
    monkeypatch.setattr(ev, "_autostart", lambda *a: None)
    monkeypatch.setattr(ev, "cmd_down", lambda p, a: calls.append(a.db))
    other = SimpleNamespace(pid=os.getpid() + 10000, info={"exe": str(runtime / "postgres.exe")})
    monkeypatch.setattr(ev.psutil, "process_iter", lambda attrs: [other])
    args = argparse.Namespace(port=19000, apply=True, remove_runtime=True, delete_data=False)
    with pytest.raises(ev.Refused, match="仍被进程"):
        ev.cmd_uninstall(paths, args)
    assert calls == [True] and runtime.exists()


def test_unknown_migration_refuses_old_code_before_backup_or_mutation(ev, tmp_path, monkeypatch):
    from types import SimpleNamespace

    import psycopg

    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    class Connection:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: Connection())
    monkeypatch.setattr(ev, "load_migrate", lambda root: SimpleNamespace(MIGRATIONS_DIR=tmp_path, migrate=lambda conn: pytest.fail("old code must not migrate")))
    monkeypatch.setattr(ev, "pending_migrations", lambda conn, path: ([], ["9999_future"]))
    with pytest.raises(ev.Refused, match="不能直接降级"):
        ev.step_migrate(paths, "postgresql://local/db", backend_running=False)
    assert not paths.backups.exists()


def test_up_orders_old_shutdown_before_migration_and_plugin_before_new_backend(ev, tmp_path, monkeypatch):
    paths = _live_paths(ev, tmp_path)
    events = []
    monkeypatch.setattr(ev, "cmd_preflight", lambda p, a: events.append("old_drained_stopped") or 75)
    monkeypatch.setattr(ev, "step_db", lambda p, s: events.append("database") or "postgresql://local/db")
    monkeypatch.setattr(ev, "step_migrate", lambda *a, **kw: events.append("backup_migrate"))
    monkeypatch.setattr(ev, "build_plugin", lambda *a: events.append("plugin_prebuild"))
    monkeypatch.setattr(ev, "step_port", lambda *a: (19000, False))
    monkeypatch.setattr(ev.shutil, "which", lambda name: name)
    monkeypatch.setattr(ev.subprocess, "run", lambda *a, **kw: events.append("prepare") or subprocess.CompletedProcess(a, 0))
    monkeypatch.setattr(ev, "runtime_args", lambda *a: ["--locked"])
    monkeypatch.setattr(ev, "step_plugin", lambda *a: events.append("plugin"))
    monkeypatch.setattr(ev, "step_backend", lambda *a, **kw: events.append("new_backend"))
    monkeypatch.setattr(ev, "git_head_full", lambda root: "new")
    monkeypatch.setattr(ev, "_http", lambda *a: (503, b""))
    args = argparse.Namespace(port=19000, no_bot=True, from_="master")
    assert ev.cmd_up(paths, args) == 0
    assert events == ["old_drained_stopped", "database", "plugin_prebuild", "backup_migrate", "prepare", "new_backend", "plugin"]


def test_corrupt_state_refuses_instead_of_discarding_process_ownership(ev, tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ev.Refused, match="无法核验"):
        ev.load_state(path)


@pytest.mark.parametrize("mode", ["custom", "unknown", "malformed", "ambiguous", "unquoted"])
def test_uninstall_cannot_delete_service_data_when_stopped_or_unknown(ev, tmp_path, monkeypatch, mode):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.data_dir.mkdir()
    (paths.data_dir / ".evowiki-owner.json").write_text(
        json.dumps({"instance_root": str(tmp_path)}), encoding="utf-8")
    monkeypatch.setattr(ev.dev_db.sys, "platform", "win32")

    def rows():
        if mode == "unknown":
            raise PermissionError("access denied")
        if mode == "ambiguous":
            return [("CustomPG", "stopped", f'pg_ctl runservice -D "{tmp_path}" -D "{paths.data_dir}"')]
        if mode == "unquoted":
            return [("CustomPG", "stopped", f'C:/Program Files/Postgres/pg_ctl.exe runservice -D "{paths.data_dir}"')]
        if mode == "malformed":
            return [("CustomPG", "stopped", "pg_ctl runservice -N CustomPG -D")]
        return [("CustomPG", "stopped", f'pg_ctl.exe runservice -N CustomPG -D "{paths.data_dir}" -w')]

    monkeypatch.setattr(ev.dev_db, "_service_rows", rows)
    monkeypatch.setattr(ev.dev_db, "_info", lambda path: None)
    args = argparse.Namespace(apply=False, remove_runtime=False, delete_data=True, confirm_delete_root=tmp_path)
    with pytest.raises(ev.Refused, match="服务"):
        ev.plan_uninstall(paths, args)
    assert paths.data_dir.exists()


def test_data_deletion_refuses_an_external_or_unmarked_vault(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    (paths.vault / ".obsidian").mkdir(parents=True)
    (tmp_path / "EvoWiki").mkdir()
    monkeypatch.setattr(ev.dev_db, "service_info", lambda path: None)
    args = argparse.Namespace(port=19000, apply=True, remove_runtime=False, delete_data=True, confirm_delete_root=tmp_path)
    with pytest.raises(ev.Refused, match="创建记录"):
        ev.cmd_uninstall(paths, args)
    assert (tmp_path / "EvoWiki").exists()


def test_detached_backend_keeps_explicit_caches_and_bot_choice_without_key_files(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.run.mkdir()
    monkeypatch.setattr(ev, "git_head_full", lambda root: "f" * 40)
    monkeypatch.setenv("HF_HOME", str(tmp_path / "cache 中文"))
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path / "embedding cache"))
    monkeypatch.setenv("EVOWIKI_BOT", "off")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "never-in-command-file")
    ev.write_backend_cmd(paths, 19000, "uv", True)
    text = paths.backend_cmd.read_text(encoding="utf-8")
    assert str(tmp_path / "cache 中文") in text and str(tmp_path / "embedding cache") in text
    assert 'set "EVOWIKI_BOT=off"' in text
    assert "never-in-command-file" not in text


@pytest.mark.parametrize("configured", [None, "D:/external tools/pg_dump.exe"])
def test_launcher_injects_an_explicit_postgres_tool_without_runtime_discovery(ev, tmp_path, monkeypatch, configured):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.run.mkdir()
    monkeypatch.setattr(ev, "git_head_full", lambda root: "f" * 40)
    if configured:
        monkeypatch.setenv("EVOWIKI_PG_DUMP", configured)
        monkeypatch.setattr(ev, "pg_dump_path", lambda: pytest.fail("explicit tool must be kept"))
    else:
        monkeypatch.delenv("EVOWIKI_PG_DUMP", raising=False)
        monkeypatch.setattr(ev, "pg_dump_path", lambda: Path("D:/bundled tools/pg_dump.exe"))
    ev.write_backend_cmd(paths, 19000, "uv", True)
    expected = configured or str(Path("D:/bundled tools/pg_dump.exe"))
    assert f'set "EVOWIKI_PG_DUMP={expected}"' in paths.backend_cmd.read_text(encoding="utf-8")


def test_process_embedding_change_prevents_reusing_previous_runtime(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    monkeypatch.setenv("EVOWIKI_EMBED_PROVIDERS", "cpu")
    cpu = ev.runtime_signature(paths)
    monkeypatch.setenv("EVOWIKI_EMBED_PROVIDERS", "cuda")
    assert ev.runtime_signature(paths) != cpu


def test_cli_display_language_does_not_restart_the_business_runtime(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    monkeypatch.setenv("EVOWIKI_CLI_LANGUAGE", "zh")
    signature = ev.runtime_signature(paths)
    monkeypatch.setenv("EVOWIKI_CLI_LANGUAGE", "en")
    assert ev.runtime_signature(paths) == signature


def test_unowned_existing_plugin_is_not_overwritten(ev, tmp_path):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    paths.plugin_dest.mkdir(parents=True)
    entry = paths.plugin_dest / "main.js"
    entry.write_text("unowned", encoding="utf-8")
    with pytest.raises(ev.Refused, match="归属|另一个目录"):
        ev.step_plugin(paths, 19000)
    assert entry.read_text(encoding="utf-8") == "unowned"


@pytest.mark.parametrize("scenario,apply", [
    ("missing-folder", False), ("missing-task", True), ("foreign-path", True),
    ("foreign-directory", True), ("blank-directory", True), ("unknown-action", True),
    ("multiple-actions", True), ("owned", False), ("owned", True),
    ("connect-failure", False), ("folder-failure", False), ("task-failure", True),
    ("delete-failure", True), ("initialize-failure", False),
])
def test_autostart_cleanup_matches_native_executable(ev, tmp_path, monkeypatch, scenario, apply):
    import sys
    from types import SimpleNamespace

    events = []

    class ComError(Exception):
        def __init__(self, hresult, wrapped=None):
            self.hresult = hresult
            self.excepinfo = (None, None, None, None, None, wrapped) if wrapped is not None else None

    def fail(code=0x80070005, wrapped=None):
        raise ComError(code, wrapped)

    def initialize():
        events.append("initialize")
        if scenario == "initialize-failure":
            fail()

    action = SimpleNamespace(Type=5 if scenario == "unknown-action" else 0,
                             Path=str(tmp_path / ("foreign.exe" if scenario == "foreign-path" else "EvoWiki.exe")),
                             WorkingDirectory="" if scenario == "blank-directory" else str(tmp_path / "other" if scenario == "foreign-directory" else tmp_path))
    actions = SimpleNamespace(Count=2 if scenario == "multiple-actions" else 1,
                              Item=lambda index: events.append(("action", index)) or action)
    task = SimpleNamespace(Definition=SimpleNamespace(Actions=actions))

    def get_task(name):
        events.append(("task", name))
        if scenario == "missing-task":
            fail(-2147352567, -2147024894)  # Real Schedule.Service IDispatch wrapper.
        if scenario == "task-failure":
            fail(-2147352567, -2147024891)
        return task

    def delete_task(name, flags):
        events.append(("delete", name, flags))
        if scenario == "delete-failure":
            fail()

    folder = SimpleNamespace(GetTask=get_task, DeleteTask=delete_task)

    def get_folder(name):
        events.append(("folder", name))
        if scenario == "missing-folder":
            fail(0x80070003)
        if scenario == "folder-failure":
            fail(0x80070005)
        return folder

    def connect():
        events.append("connect")
        if scenario == "connect-failure":
            fail(0x80070002)  # Not-found during Connect is still a real failure.

    service = SimpleNamespace(Connect=connect, GetFolder=get_folder)
    client = SimpleNamespace(Dispatch=lambda name: events.append(("dispatch", name)) or service)
    monkeypatch.setitem(sys.modules, "pythoncom", SimpleNamespace(CoInitialize=initialize,
                        CoUninitialize=lambda: events.append("uninitialize"), com_error=ComError))
    monkeypatch.setitem(sys.modules, "win32com", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "win32com.client", client)
    monkeypatch.setattr(ev.sys, "platform", "win32")
    monkeypatch.setattr(ev.subprocess, "run", lambda *_a, **_kw: pytest.fail("no PowerShell or enumeration"))
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    if scenario.endswith("failure"):
        with pytest.raises(ev.Refused, match="自启动"):
            ev._autostart(paths, apply)
    else:
        ev._autostart(paths, apply)
    assert events[0] == "initialize"
    assert ("uninitialize" in events) == (scenario != "initialize-failure")
    if scenario != "initialize-failure":
        assert events[-1] == "uninitialize"
    assert (("delete", "Start", 0) in events) == (apply and scenario in {"owned", "delete-failure"})
    if "connect" in events and scenario != "connect-failure":
        assert ("folder", "\\EvoWiki") in events
    assert not any(isinstance(event, tuple) and event[0] == "task" and event[1] != "Start" for event in events)

@pytest.mark.parametrize("scenario", ["owned", "foreign", "busy", "gone", "exited", "reused", "denied", "timeout"])
def test_uninstall_stops_only_idle_owned_tray(ev, tmp_path, monkeypatch, scenario):
    calls = []
    tray_pid = os.getpid() + 10000

    class Process:
        pid = tray_pid

        def __init__(self):
            self.info = {"exe": str(tmp_path / ("other" if scenario == "foreign" else "") / "EvoWiki.exe")}

        def create_time(self):
            if scenario == "gone":
                raise psutil.NoSuchProcess(self.pid)
            return 123.0

        def exe(self):
            return self.info["exe"]

        def children(self, recursive):
            calls.append("children")
            if scenario == "denied":
                raise psutil.AccessDenied(self.pid)
            return [object()] if scenario == "busy" else []

        def terminate(self):
            calls.append("terminate")
            if scenario == "exited":
                raise psutil.NoSuchProcess(self.pid)

        def wait(self, timeout):
            calls.append(("wait", timeout))
            if scenario == "timeout":
                raise psutil.TimeoutExpired(timeout, self.pid)

    process = Process()
    monkeypatch.setattr(ev.psutil, "process_iter", lambda attrs: [process])
    def current_process(pid):
        assert pid == tray_pid
        if scenario == "reused":
            from types import SimpleNamespace
            return SimpleNamespace(create_time=lambda: 999.0)
        return process
    monkeypatch.setattr(ev.psutil, "Process", current_process)
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    if scenario in {"busy", "denied", "timeout"}:
        with pytest.raises(ev.Refused, match="托盘"):
            ev._stop_tray(paths)
    else:
        ev._stop_tray(paths)
    assert ("terminate" in calls) == (scenario in {"owned", "exited", "timeout"})
    assert (("wait", 10) in calls) == (scenario in {"owned", "timeout"})


@pytest.mark.parametrize("apply,down_fails", [(False, False), (True, False), (True, True)])
def test_uninstall_stops_tray_only_after_successful_down(ev, tmp_path, monkeypatch, apply, down_fails):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    (paths.vault / ".obsidian").mkdir(parents=True)
    events = []
    monkeypatch.setattr(ev, "_autostart", lambda paths, apply: events.append(("autostart", apply)))
    monkeypatch.setattr(ev, "_stop_tray", lambda paths: events.append("tray"))
    def down(paths, args):
        events.append("down")
        if down_fails:
            raise ev.Refused("down failed")
        return 0
    monkeypatch.setattr(ev, "cmd_down", down)
    args = argparse.Namespace(port=19000, apply=apply, remove_runtime=False, delete_data=False)
    if down_fails:
        with pytest.raises(ev.Refused, match="down failed"):
            ev.cmd_uninstall(paths, args)
    else:
        assert ev.cmd_uninstall(paths, args) == 0
    assert ("tray" in events) == (apply and not down_fails)
    if "tray" in events:
        assert events.index("down") < events.index("tray") < events.index(("autostart", True))


# ---------- #72 nested vault protection, #73 interrupted install recovery, #74 build integrity ----------

def _make_dir_link(link: Path, target: Path) -> None:
    if os.name == "nt":
        import _winapi
        try:
            _winapi.CreateJunction(str(target), str(link))
            return
        except OSError as exc:
            pytest.skip(f"junction creation unavailable in this environment: {exc}")
    else:
        os.symlink(target, link, target_is_directory=True)


def _setup_plugin_src(paths, *, main_js="// production bundle\n", manifest='{"id":"evowiki","version":"0.1.3"}',
                      styles="/* prod css */\n", with_node_modules=False):
    paths.plugin_src.mkdir(parents=True, exist_ok=True)
    (paths.plugin_src / "src").mkdir(exist_ok=True)
    (paths.plugin_src / "src" / "main.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (paths.plugin_src / "main.js").write_text(main_js, encoding="utf-8")
    (paths.plugin_src / "manifest.json").write_text(manifest, encoding="utf-8")
    (paths.plugin_src / "styles.css").write_text(styles, encoding="utf-8")
    now = time.time()
    for p in (paths.plugin_src / "src" / "main.ts", paths.plugin_src / "manifest.json", paths.plugin_src / "styles.css"):
        os.utime(p, (now - 100, now - 100))
    os.utime(paths.plugin_src / "main.js", (now, now))
    if with_node_modules:
        (paths.plugin_src / "node_modules").mkdir(exist_ok=True)


@pytest.mark.parametrize("variant", ["direct", "case", "relative", "junction"])
@pytest.mark.parametrize("apply", [False, True])
def test_t02_72_uninstall_blocks_nested_protected_vault(ev, tmp_path, monkeypatch, variant, apply):
    managed = tmp_path / "EvoWiki"
    (managed / ".obsidian").mkdir(parents=True)
    (managed / ".evowiki-owner.json").write_text(json.dumps({"instance_root": str(tmp_path)}), encoding="utf-8")
    nested = managed / "OtherVault"
    (nested / ".obsidian").mkdir(parents=True)
    personal = nested / "personal.md"
    personal.write_text("synthetic personal note", encoding="utf-8")

    if variant == "direct":
        specified_vault = nested
    elif variant == "case":
        if os.name != "nt":
            pytest.skip("case-insensitive path semantics test is Windows-specific")
        specified_vault = Path(str(managed).upper()) / "othervault"
    elif variant == "relative":
        (managed / "sub").mkdir(exist_ok=True)
        specified_vault = managed / "sub" / ".." / "OtherVault"
    else:
        link = tmp_path / "VaultLink"
        _make_dir_link(link, nested)
        specified_vault = link

    paths = ev.Paths(tmp_path, tmp_path, specified_vault)
    removed_dirs = []
    monkeypatch.setattr(ev.dev_db, "service_info", lambda _p: None)
    monkeypatch.setattr(ev, "_autostart", lambda _p, _a: None)
    monkeypatch.setattr(ev, "cmd_down", lambda _p, _a: 0)
    monkeypatch.setattr(ev, "_stop_tray", lambda _p: None)
    monkeypatch.setattr(ev.shutil, "rmtree", lambda p, *a, **kw: removed_dirs.append(Path(p)))

    args = argparse.Namespace(
        port=19000, apply=apply, remove_runtime=False, delete_data=True, confirm_delete_root=tmp_path,
    )
    with pytest.raises(ev.Refused, match="冲突|受保护|嵌套"):
        ev.cmd_uninstall(paths, args)
    assert removed_dirs == []
    assert personal.read_text(encoding="utf-8") == "synthetic personal note"


@pytest.mark.parametrize("kind", ["nested-vault", "internal-junction"])
def test_t02_72_uninstall_blocks_unlisted_nested_vault_or_junction(ev, tmp_path, monkeypatch, kind):
    managed = tmp_path / "EvoWiki"
    (managed / ".obsidian").mkdir(parents=True)
    (managed / ".evowiki-owner.json").write_text(json.dumps({"instance_root": str(tmp_path)}), encoding="utf-8")
    if kind == "nested-vault":
        nested = managed / "HiddenPersonal"
        (nested / ".obsidian").mkdir(parents=True)
        personal = nested / "personal.md"
        personal.write_text("nested note", encoding="utf-8")
        vault = managed
    else:
        external = tmp_path / "ExternalVault"
        (external / ".obsidian").mkdir(parents=True)
        personal = external / "personal.md"
        personal.write_text("linked note", encoding="utf-8")
        _make_dir_link(managed / "linked-external", external)
        vault = external

    paths = ev.Paths(tmp_path, tmp_path, vault)
    removed_dirs = []
    monkeypatch.setattr(ev.dev_db, "service_info", lambda _p: None)
    monkeypatch.setattr(ev, "_autostart", lambda _p, _a: None)
    monkeypatch.setattr(ev, "cmd_down", lambda _p, _a: 0)
    monkeypatch.setattr(ev, "_stop_tray", lambda _p: None)
    monkeypatch.setattr(ev.shutil, "rmtree", lambda p, *a, **kw: removed_dirs.append(Path(p)))

    args = argparse.Namespace(
        port=19000, apply=True, remove_runtime=False, delete_data=True, confirm_delete_root=tmp_path,
    )
    with pytest.raises(ev.Refused, match="冲突|受保护|嵌套|链接"):
        ev.cmd_uninstall(paths, args)
    assert removed_dirs == []
    assert personal.exists()


def test_t02_72_uninstall_reverifies_before_deleting_and_cleans_clean_vault(ev, tmp_path, monkeypatch):
    managed = tmp_path / "EvoWiki"
    (managed / ".obsidian").mkdir(parents=True)
    (managed / ".evowiki-owner.json").write_text(json.dumps({"instance_root": str(tmp_path)}), encoding="utf-8")
    (managed / "owned-note.md").write_text("owned", encoding="utf-8")
    external = tmp_path / "ExternalVault"
    (external / ".obsidian").mkdir(parents=True)
    personal = external / "personal.md"
    personal.write_text("keep", encoding="utf-8")

    paths = ev.Paths(tmp_path, tmp_path, external)
    args = argparse.Namespace(
        port=19000, apply=False, remove_runtime=False, delete_data=True, confirm_delete_root=tmp_path,
    )
    monkeypatch.setattr(ev.dev_db, "service_info", lambda _p: None)
    monkeypatch.setattr(ev, "_autostart", lambda _p, _a: None)
    monkeypatch.setattr(ev, "_stop_tray", lambda _p: None)

    plan = ev.plan_uninstall(paths, args)
    assert any(ev._same_path(d, managed) for d in plan.directories)
    assert ev.cmd_uninstall(paths, args) == 0
    assert managed.exists()

    # Simulate a nested vault appearing between planning and execution (during cmd_down)
    def inject_nested_during_down(_p, _a):
        (managed / "LateNested" / ".obsidian").mkdir(parents=True)
        (managed / "LateNested" / "personal.md").write_text("late", encoding="utf-8")
        return 0

    removed_dirs = []
    monkeypatch.setattr(ev, "cmd_down", inject_nested_during_down)
    real_rmtree = ev.shutil.rmtree
    monkeypatch.setattr(ev.shutil, "rmtree", lambda p, *a, **kw: removed_dirs.append(Path(p)))
    args.apply = True
    with pytest.raises(ev.Refused, match="冲突|受保护|嵌套"):
        ev.cmd_uninstall(paths, args)
    assert removed_dirs == []
    assert (managed / "LateNested" / "personal.md").exists()

    # Remove the injected nested vault: now clean non-nested owned vault is deleted as expected
    real_rmtree(managed / "LateNested")
    monkeypatch.setattr(ev, "cmd_down", lambda _p, _a: 0)
    monkeypatch.setattr(ev.shutil, "rmtree", real_rmtree)
    assert ev.cmd_uninstall(paths, args) == 0
    assert not managed.exists()
    assert personal.read_text(encoding="utf-8") == "keep"


def test_t02_72_uninstall_blocks_resolvable_link_and_internal_junction_semantics(ev, tmp_path, monkeypatch):
    # Deterministic verification of realpath/junction conflict detection even when OS blocks creating junctions.
    managed = tmp_path / "EvoWiki"
    (managed / ".obsidian").mkdir(parents=True)
    (managed / ".evowiki-owner.json").write_text(json.dumps({"instance_root": str(tmp_path)}), encoding="utf-8")
    nested = managed / "OtherVault"
    (nested / ".obsidian").mkdir(parents=True)
    (nested / "personal.md").write_text("secret", encoding="utf-8")
    link_alias = tmp_path / "AliasVault"
    (link_alias / ".obsidian").mkdir(parents=True)

    real_realpath = ev.os.path.realpath
    def fake_realpath(p, *a, **kw):
        if os.path.normcase(os.path.abspath(os.fspath(p))) == os.path.normcase(os.path.abspath(str(link_alias))):
            return real_realpath(str(nested))
        return real_realpath(p, *a, **kw)

    real_rmtree = ev.shutil.rmtree
    removed_dirs = []
    monkeypatch.setattr(ev.os.path, "realpath", fake_realpath)
    monkeypatch.setattr(ev.dev_db, "service_info", lambda _p: None)
    monkeypatch.setattr(ev, "_autostart", lambda _p, _a: None)
    monkeypatch.setattr(ev, "cmd_down", lambda _p, _a: 0)
    monkeypatch.setattr(ev, "_stop_tray", lambda _p: None)
    monkeypatch.setattr(ev.shutil, "rmtree", lambda p, *a, **kw: removed_dirs.append(Path(p)))

    paths = ev.Paths(tmp_path, tmp_path, link_alias)
    args = argparse.Namespace(
        port=19000, apply=True, remove_runtime=False, delete_data=True, confirm_delete_root=tmp_path,
    )
    with pytest.raises(ev.Refused, match="冲突|受保护|嵌套"):
        ev.cmd_uninstall(paths, args)
    assert removed_dirs == []
    assert (nested / "personal.md").exists()

    # Now test an internal junction inside managed pointing to an external protected vault
    monkeypatch.setattr(ev.os.path, "realpath", real_realpath)
    real_rmtree(nested)
    internal_link = managed / "linked-dir"
    internal_link.mkdir()
    real_is_link = ev._is_link_or_junction
    monkeypatch.setattr(ev, "_is_link_or_junction", lambda p: p == internal_link or real_is_link(p))
    monkeypatch.setattr(
        ev.os.path,
        "realpath",
        lambda p, *a, **kw: real_realpath(str(link_alias))
        if os.path.normcase(os.path.abspath(os.fspath(p))) == os.path.normcase(os.path.abspath(str(internal_link)))
        else real_realpath(p, *a, **kw),
    )
    with pytest.raises(ev.Refused, match="链接|受保护"):
        ev.cmd_uninstall(paths, args)
    assert removed_dirs == []


@pytest.mark.parametrize("fail_at", ["before_first_copy", "after_main_js", "after_manifest", "before_owner_marker"])
def test_t02_73_interrupted_first_install_resumes_and_preserves_user_files(ev, tmp_path, monkeypatch, fail_at):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    (paths.vault / ".obsidian").mkdir(parents=True)
    _setup_plugin_src(paths)
    paths.plugin_dest.mkdir(parents=True)
    (paths.plugin_dest / "data.json").write_text('{"sessions":{"mine":1}}', encoding="utf-8")
    (paths.plugin_dest / "user-extra.txt").write_text("preserve-me", encoding="utf-8")

    monkeypatch.setattr(ev.shutil, "which", lambda _n: "uv")
    monkeypatch.setattr(ev, "run_npm", lambda *a, **kw: pytest.fail("npm should not run"))

    original_replace = ev._replace_file
    target_to_fail = {
        "before_first_copy": "main.js",
        "after_main_js": "manifest.json",
        "after_manifest": "styles.css",
        "before_owner_marker": ".evowiki-install.json",
    }[fail_at]

    def failing_replace(path, data):
        if Path(path).name == target_to_fail:
            raise PermissionError(f"simulated crash at {fail_at}")
        return original_replace(path, data)

    monkeypatch.setattr(ev, "_replace_file", failing_replace)
    with pytest.raises(PermissionError, match=fail_at):
        ev.step_plugin(paths, 19000)

    # Restore and retry: must resume cleanly because pending manifest proves ownership & hashes
    monkeypatch.setattr(ev, "_replace_file", original_replace)
    ev.step_plugin(paths, 19000)
    for name in ev.PLUGIN_FILES:
        assert (paths.plugin_dest / name).read_bytes() == (paths.plugin_src / name).read_bytes()
    assert ev._owned_marker(paths.plugin_dest / ".evowiki-install.json", paths.main)
    assert not (paths.plugin_dest / ".evowiki-installing.json").exists()
    assert json.loads((paths.plugin_dest / "data.json").read_text(encoding="utf-8"))["sessions"] == {"mine": 1}
    assert (paths.plugin_dest / "user-extra.txt").read_text(encoding="utf-8") == "preserve-me"


def test_t02_73_interrupted_install_rejects_tampered_file_and_foreign_instance(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path / "inst_a", tmp_path / "inst_a", tmp_path / "vault")
    paths.main.mkdir(parents=True)
    (paths.vault / ".obsidian").mkdir(parents=True)
    _setup_plugin_src(paths)
    monkeypatch.setattr(ev.shutil, "which", lambda _n: "uv")
    monkeypatch.setattr(ev, "run_npm", lambda *a, **kw: pytest.fail("npm should not run"))

    original_replace = ev._replace_file
    def fail_at_manifest(path, data):
        if Path(path).name == "manifest.json":
            raise PermissionError("crash after main.js")
        return original_replace(path, data)

    monkeypatch.setattr(ev, "_replace_file", fail_at_manifest)
    with pytest.raises(PermissionError):
        ev.step_plugin(paths, 19000)
    monkeypatch.setattr(ev, "_replace_file", original_replace)

    # Another instance cannot claim inst_a's interrupted install
    foreign = ev.Paths(tmp_path / "inst_b", tmp_path / "inst_b", paths.vault)
    foreign.main.mkdir(parents=True)
    _setup_plugin_src(foreign)
    with pytest.raises(ev.Refused):
        ev.step_plugin(foreign, 19000)

    # If the partially written file is modified externally, even inst_a must refuse auto-resume
    (paths.plugin_dest / "main.js").write_text("// externally tampered", encoding="utf-8")
    with pytest.raises(ev.Refused):
        ev.step_plugin(paths, 19000)
    assert (paths.plugin_dest / "main.js").read_text(encoding="utf-8") == "// externally tampered"


def test_t02_73_incomplete_install_without_marker_uses_backup_then_repair(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    (paths.vault / ".obsidian").mkdir(parents=True)
    _setup_plugin_src(paths)
    paths.plugin_dest.mkdir(parents=True)
    (paths.plugin_dest / "main.js").write_text("// partial unknown install", encoding="utf-8")
    (paths.plugin_dest / "data.json").write_text('{"sessions":{"keep":7}}', encoding="utf-8")
    (paths.plugin_dest / "extra.json").write_text('{"custom":true}', encoding="utf-8")

    monkeypatch.setattr(ev.shutil, "which", lambda _n: "uv")
    monkeypatch.setattr(ev, "run_npm", lambda *a, **kw: pytest.fail("npm should not run"))

    # Normal step_plugin refuses without overwriting
    with pytest.raises(ev.Refused):
        ev.step_plugin(paths, 19000)
    assert (paths.plugin_dest / "main.js").read_text(encoding="utf-8") == "// partial unknown install"

    # Safe repair entry backs up existing files first, then installs and preserves user files
    backup_dir = ev.repair_plugin_install(paths, 19000)
    assert backup_dir is not None and backup_dir.is_dir()
    assert (backup_dir / "main.js").read_text(encoding="utf-8") == "// partial unknown install"
    for name in ev.PLUGIN_FILES:
        assert (paths.plugin_dest / name).read_bytes() == (paths.plugin_src / name).read_bytes()
    assert ev._owned_marker(paths.plugin_dest / ".evowiki-install.json", paths.main)
    assert json.loads((paths.plugin_dest / "data.json").read_text(encoding="utf-8"))["sessions"] == {"keep": 7}
    assert (paths.plugin_dest / "extra.json").read_text(encoding="utf-8") == '{"custom":true}'


def test_t02_73_complete_install_of_unknown_origin_is_never_auto_claimed(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    (paths.vault / ".obsidian").mkdir(parents=True)
    _setup_plugin_src(paths)
    paths.plugin_dest.mkdir(parents=True)
    (paths.plugin_dest / "main.js").write_text("// unknown origin", encoding="utf-8")
    (paths.plugin_dest / "manifest.json").write_text('{"id":"evowiki","version":"0.1.0"}', encoding="utf-8")
    (paths.plugin_dest / "styles.css").write_text("/* unknown */", encoding="utf-8")
    (paths.plugin_dest / "data.json").write_text('{"sessions":{"mine":1}}', encoding="utf-8")
    (paths.plugin_dest / "user-extra.txt").write_text("stay", encoding="utf-8")

    monkeypatch.setattr(ev.shutil, "which", lambda _n: "uv")
    monkeypatch.setattr(ev, "run_npm", lambda *a, **kw: pytest.fail("npm should not run"))

    with pytest.raises(ev.Refused):
        ev.step_plugin(paths, 19000)
    with pytest.raises(ev.Refused):
        ev.repair_plugin_install(paths, 19000)
    assert (paths.plugin_dest / "main.js").read_text(encoding="utf-8") == "// unknown origin"
    assert not (paths.plugin_dest / ".evowiki-install.json").exists()
    assert json.loads((paths.plugin_dest / "data.json").read_text(encoding="utf-8"))["sessions"] == {"mine": 1}
    assert (paths.plugin_dest / "user-extra.txt").read_text(encoding="utf-8") == "stay"


def test_t02_74_build_stamp_detects_truncation_replacement_dev_and_deletion(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    (paths.vault / ".obsidian").mkdir(parents=True)
    original_js = "// production bundle 0123456789\n"
    _setup_plugin_src(paths, main_js=original_js, with_node_modules=True)
    src = paths.plugin_src
    ev.record_build(src)

    # Normal second check/launch does NOT rebuild unnecessarily
    assert not ev.needs_build(src)
    npm_calls = []
    monkeypatch.setattr(ev.shutil, "which", lambda _n: "uv")
    monkeypatch.setattr(ev, "run_npm", lambda args, cwd: npm_calls.append(args))
    ev.step_plugin(paths, 19000)
    ev.step_plugin(paths, 19000)
    assert npm_calls == []

    # 1. Truncate main.js to empty
    (src / "main.js").write_text("", encoding="utf-8")
    assert ev.needs_build(src)

    # 2. Truncate main.js to partial content
    (src / "main.js").write_text("// prod", encoding="utf-8")
    assert ev.needs_build(src)

    # 3. Replace main.js with wrong content of exact same byte length
    wrong_same_len = "// WRONG_SAME_LENGTH 0123456789\n"
    assert len(wrong_same_len) == len(original_js)
    (src / "main.js").write_text(wrong_same_len, encoding="utf-8")
    assert ev.needs_build(src)

    # 4. Replace main.js with dev content (inline sourcemap)
    (src / "main.js").write_text("// dev\n//# sourceMappingURL=data:application/json;base64,e30=\n", encoding="utf-8")
    assert ev.needs_build(src)

    # 5. Delete main.js
    (src / "main.js").unlink()
    assert ev.needs_build(src)

    # 6. Restore main.js, delete styles.css
    (src / "main.js").write_text(original_js, encoding="utf-8")
    (src / "styles.css").unlink()
    assert ev.needs_build(src)

    # 7. Restore styles.css (with original mtime <= main.js) -> back to valid, no rebuild needed
    (src / "styles.css").write_text("/* prod css */\n", encoding="utf-8")
    main_mtime = (src / "main.js").stat().st_mtime
    os.utime(src / "styles.css", (main_mtime - 100, main_mtime - 100))
    assert not ev.needs_build(src)

    # 8. Build mode = development in stamp -> must require production rebuild
    stamp_path = src / ev.BUILD_STAMP
    stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
    stamp["mode"] = "development"
    stamp_path.write_text(json.dumps(stamp), encoding="utf-8")
    assert ev.needs_build(src)

    # 9. Restore production stamp, write development BUILD_META -> must require rebuild and refuse record_build
    ev.record_build(src)
    assert not ev.needs_build(src)
    meta_path = src / ev.BUILD_META
    meta_path.write_text(json.dumps({
        "mode": "development",
        "outfile": "main.js",
        "outputs": {"main.js": ev._artifact_info(src / "main.js")},
    }), encoding="utf-8")
    assert ev.needs_build(src)
    with pytest.raises(ev.Refused, match="production|元数据"):
        ev.record_build(src)

    # 10. With styles/ dir present, deleting assembled styles.css triggers needs_build even if inputs unchanged
    meta_path.unlink()
    (src / "styles").mkdir()
    (src / "styles" / "base.css").write_text("body {}\n", encoding="utf-8")
    os.utime(src / "styles" / "base.css", (main_mtime - 100, main_mtime - 100))
    ev.record_build(src)
    assert not ev.needs_build(src)
    (src / "styles.css").unlink()
    assert ev.needs_build(src)


def test_t02_74_bad_or_dev_artifact_never_copied_to_vault(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    (paths.vault / ".obsidian").mkdir(parents=True)
    _setup_plugin_src(paths, main_js="// production\n", with_node_modules=True)
    ev.record_build(paths.plugin_src)

    monkeypatch.setattr(ev.shutil, "which", lambda _n: "uv")
    # Simulate a broken build that leaves dev content in main.js
    def bad_build(args, cwd):
        if args == ["run", "build"]:
            (cwd / "main.js").write_text("// dev\n//# sourceMappingURL=data:application/json;base64,e30=\n", encoding="utf-8")

    monkeypatch.setattr(ev, "run_npm", bad_build)
    (paths.plugin_src / "main.js").write_text("", encoding="utf-8")
    with pytest.raises(ev.Refused):
        ev.step_plugin(paths, 19000)
    assert not (paths.plugin_dest / "main.js").exists()

    # Even if needs_build is bypassed, corrupted/mismatched output must not be copied
    monkeypatch.setattr(ev, "needs_build", lambda _src: False)
    (paths.plugin_src / "main.js").write_text("// replaced without stamp", encoding="utf-8")
    with pytest.raises(ev.Refused):
        ev.step_plugin(paths, 19000)
    assert not (paths.plugin_dest / "main.js").exists()


def test_t02_73_uninstall_cleans_proven_interrupted_install_and_keeps_user_files(ev, tmp_path, monkeypatch):
    paths = ev.Paths(tmp_path, tmp_path, tmp_path / "vault")
    (paths.vault / ".obsidian").mkdir(parents=True)
    _setup_plugin_src(paths)
    paths.plugin_dest.mkdir(parents=True)
    (paths.plugin_dest / "data.json").write_text('{"sessions":{"keep":1}}', encoding="utf-8")
    (paths.plugin_dest / "extra.txt").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(ev.shutil, "which", lambda _n: "uv")
    monkeypatch.setattr(ev, "run_npm", lambda *a, **kw: pytest.fail("npm should not run"))

    original_replace = ev._replace_file
    def fail_at_manifest(path, data):
        if Path(path).name == "manifest.json":
            raise PermissionError("crash after main.js")
        return original_replace(path, data)

    monkeypatch.setattr(ev, "_replace_file", fail_at_manifest)
    with pytest.raises(PermissionError):
        ev.step_plugin(paths, 19000)
    monkeypatch.setattr(ev, "_replace_file", original_replace)

    monkeypatch.setattr(ev, "_autostart", lambda _p, _a: None)
    monkeypatch.setattr(ev, "cmd_down", lambda _p, _a: 0)
    monkeypatch.setattr(ev, "_stop_tray", lambda _p: None)
    args = argparse.Namespace(port=19000, apply=True, remove_runtime=False, delete_data=False)
    assert ev.cmd_uninstall(paths, args) == 0
    assert not (paths.plugin_dest / "main.js").exists()
    assert not (paths.plugin_dest / ".evowiki-installing.json").exists()
    assert json.loads((paths.plugin_dest / "data.json").read_text(encoding="utf-8"))["sessions"] == {"keep": 1}
    assert (paths.plugin_dest / "extra.txt").read_text(encoding="utf-8") == "keep"


def test_t02_74_esbuild_config_isolates_dev_from_prod_and_writes_build_meta(ev):
    config_path = Path(__file__).resolve().parents[2] / "obsidian-plugin" / "esbuild.config.mjs"
    text = config_path.read_text(encoding="utf-8")
    assert ".evowiki-build-meta.json" in text
    assert ".evowiki-dev" in text
    assert "EVOWIKI_DEV_BUILD" in text


# ---------- #10 supervisor reuse, #11 vault update on reuse, #57 port validation ----------

def test_t10_10_up_reuse_restarts_exited_live_supervisor(ev, tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    paths = ev.Paths(tmp_path, tmp_path / "live", vault)
    paths.run.mkdir(parents=True)
    me = psutil.Process()
    ev.save_state(paths.state, {
        "backend": {
            "pid": me.pid,
            "create_time": me.create_time(),
            "port": 8002,
            "vault": str(vault.resolve()),
            "root": str(paths.root),
            "instance_root": str(paths.main.resolve()),
            "from": "live",
            "bot": True,
        },
        "supervisor": {"pid": 999999, "create_time": 1.0, "port": 8002},
    })

    supervisor_calls = []
    monkeypatch.setattr(ev, "cmd_preflight", lambda p, a: 0)
    monkeypatch.setattr(ev, "step_plugin", lambda p, port: None)
    monkeypatch.setattr(ev, "_owned_live_backend", lambda p: True)
    monkeypatch.setattr(ev, "step_supervisor", lambda p, port, st: supervisor_calls.append(port))

    args = argparse.Namespace(port=8002, no_bot=False, from_="live", resume=False, root=None)
    assert ev.cmd_up(paths, args) == 0
    assert supervisor_calls == [8002], "reuse path MUST restart missing live supervisor"


def test_t10_11_up_reuse_with_new_vault_updates_state_and_status(ev, tmp_path, monkeypatch, capsys):
    vault_a = tmp_path / "VaultA"
    vault_b = tmp_path / "VaultB"
    (vault_a / ".obsidian").mkdir(parents=True)
    (vault_b / ".obsidian").mkdir(parents=True)
    paths_b = ev.Paths(tmp_path, tmp_path, vault_b)
    paths_b.run.mkdir(parents=True)
    me = psutil.Process()
    ev.save_state(paths_b.state, {
        "backend": {
            "pid": me.pid,
            "create_time": me.create_time(),
            "port": 8002,
            "vault": str(vault_a.resolve()),
            "root": str(tmp_path),
            "instance_root": str(tmp_path.resolve()),
            "head": "abc123",
            "bot": True,
        },
    })

    installed = []
    monkeypatch.setattr(ev, "cmd_preflight", lambda p, a: 0)
    monkeypatch.setattr(ev, "step_plugin", lambda p, port: installed.append((p.vault.resolve(), port)))

    args = argparse.Namespace(port=8002, no_bot=False, from_="master", resume=False, root=None)
    assert ev.cmd_up(paths_b, args) == 0
    assert installed == [(vault_b.resolve(), 8002)]

    state = ev.load_state(paths_b.state)
    assert Path(state["backend"]["vault"]).resolve() == vault_b.resolve()

    # cmd_status without explicit --vault reports the active backend's Vault B (not stale Vault A or default)
    monkeypatch.setattr(ev.dev_db, "_info", lambda d: None)
    monkeypatch.setattr(ev.dev_db, "service_info", lambda d: None)
    monkeypatch.setattr(ev, "backend_identity", lambda port: None)
    monkeypatch.setattr(ev, "needs_build", lambda p: False)
    status_paths = ev.Paths(tmp_path, tmp_path, tmp_path / "EvoWiki")
    capsys.readouterr()
    assert ev.cmd_status(status_paths, argparse.Namespace(port=8002, vault=None)) == 0
    out = capsys.readouterr().out
    assert str(vault_b.resolve()) in out
    assert str(vault_a.resolve()) not in out


def test_t10_57_choose_port_skips_forbidden_8001_and_never_exceeds_65535(ev):
    from evowiki_args import parse_launcher_args
    from evowiki_run import restart_args

    # 8000 occupied, 8001 forbidden -> must skip 8001 and pick 8002
    chosen_from_8000 = ev.choose_port(8000, free=lambda p: p != 8000)
    assert chosen_from_8000 != 8001
    assert chosen_from_8000 == 8002
    parsed = parse_launcher_args(["up", "--port", str(chosen_from_8000)])
    assert parsed.port == chosen_from_8000

    # 65535 occupied -> must NOT pick 65536; must pick a valid port passing evowiki_args
    chosen_from_65535 = ev.choose_port(65535, free=lambda p: p != 65535)
    assert 1 <= chosen_from_65535 <= 65535
    assert chosen_from_65535 != 8001
    parsed_max = parse_launcher_args(["up", "--port", str(chosen_from_65535)])
    assert parsed_max.port == chosen_from_65535

    # restart_args must also never emit forbidden 8001 or out-of-range 65536
    for bad in (8001, 65536, 0, -1):
        cmd = restart_args({"backend": {"port": bad}}, 8002)
        parsed_restart = parse_launcher_args(cmd)
        assert parsed_restart.port != 8001
        assert 1 <= parsed_restart.port <= 65535


def test_wmi_database_matches_file_even_with_machine_overrides(ev, tmp_path):
    paths = _env_15432(ev, tmp_path)
    inherited = {"EVOWIKI_DATABASE_URL": "wrong", "EVOWIKI_ADMIN_DATABASE_URL": "wrong-admin",
                 "EVOWIKI_BOT": "off"}
    effective = ev.child_env(paths.env, inherited)
    assert effective["EVOWIKI_DATABASE_URL"] == ev.read_env(paths.env)["EVOWIKI_DATABASE_URL"]
    assert "EVOWIKI_ADMIN_DATABASE_URL" not in effective
    assert effective["EVOWIKI_BOT"] == "off"


def test_wmi_reports_only_local_target(ev, tmp_path, monkeypatch, capsys):
    paths = _env_15432(ev, tmp_path)
    paths.env.write_text("EVOWIKI_DATABASE_URL=postgresql://app:private@localhost:15432/hidden # comment\n",
                         encoding="utf-8")
    monkeypatch.setenv("EVOWIKI_DATABASE_URL", "postgresql://other:secret@localhost:5432/other")
    monkeypatch.setattr(ev, "default_fastembed_cache", lambda env: None)
    monkeypatch.setattr(ev, "embed_device", lambda env: "cpu")
    calls = []
    monkeypatch.setattr(ev.subprocess, "call", lambda cmd, env: calls.append(env) or 0)
    assert ev.run_with_env(paths.env, ["test"]) == 0
    assert calls[0]["EVOWIKI_DATABASE_URL"].endswith(":15432/hidden")
    report = capsys.readouterr().err
    assert "localhost:15432" in report
    assert not any(value in report for value in ("5432/", "private", "hidden", "secret"))
    for invalid in ("postgresql://private:bad/secret", "postgresql://[broken", "postgresql://private:123/secret",
                    "postgresql://localhost:15432/secret?host=private"):
        assert ev.database_summary({"EVOWIKI_DATABASE_URL": invalid}).endswith("unverified")


def test_uninstall_rechecks_service_registered_after_preview(ev, tmp_path, monkeypatch):
    paths = _env_15432(ev, tmp_path)
    paths.data_dir.mkdir()
    (paths.data_dir / ".evowiki-owner.json").write_text(
        json.dumps({"instance_root": str(tmp_path)}), encoding="utf-8")
    args = argparse.Namespace(port=19000, apply=True, remove_runtime=False, delete_data=True,
                              confirm_delete_root=tmp_path)
    monkeypatch.setattr(ev.dev_db.sys, "platform", "win32")
    rows = []
    monkeypatch.setattr(ev.dev_db, "_service_rows", lambda: rows)
    monkeypatch.setattr(ev.dev_db, "_info", lambda p: None)
    monkeypatch.setattr(ev, "_autostart", lambda p, apply: None)
    monkeypatch.setattr(ev, "_stop_tray", lambda p: None)

    def register_on_down(*args):
        rows.append(("NewPG", "stopped", f'pg_ctl.exe runservice -D "{paths.data_dir}"'))
        return 0

    monkeypatch.setattr(ev, "cmd_down", register_on_down)
    monkeypatch.setattr(ev.shutil, "rmtree", lambda *a, **kw: pytest.fail("unexpected deletion"))
    with pytest.raises(ev.Refused, match="服务"):
        ev.cmd_uninstall(paths, args)
    assert rows and paths.env.exists() and paths.data_dir.exists()
