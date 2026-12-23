"""Desktop launcher boundaries. All process and file operations use test instances."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import evowiki_backup as cli
import evowiki_ctl as ctl
import evowiki_run as run
import evowiki_setup as setup
import pytest
from envfile import read_env_file

from evowiki.service import backup, routes_setup

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def paths(tmp_path):
    result = ctl.Paths(tmp_path, tmp_path, tmp_path / "missing-vault")
    result.run.mkdir()
    return result


@pytest.mark.parametrize("value", ["C:\\笔记\\a'b\"c\\", "x # y", "a$VAR", "a\\n\\t\\\\"])
def test_env_round_trip(paths, monkeypatch, value):
    raw = "KEEP=原值\nKEY=old\n".encode("utf-8-sig")
    payload = setup.render(raw, {"KEY": value})
    paths.env.write_bytes(payload)
    expected = {"KEEP": "原值", "KEY": value}
    assert setup.parse_config(payload) == read_env_file(paths.env) == ctl.child_env(paths.env, {}) == expected
    assert ctl.child_env(paths.env, {"KEY": "override"})["KEY"] == "override"
    paths.env.write_bytes(raw)
    monkeypatch.setenv("EVOWIKI_ENV_FILE", str(paths.env))
    routes_setup._persist({"KEY": value})
    assert paths.env.read_text(encoding="utf-8-sig") == payload.decode("utf-8-sig")
    assert ctl.dotenv_file_env(paths.env) == expected


@pytest.mark.parametrize("extra", [{}, {"expected_revision": "stale"}, {"expected_revision": None}])
def test_check_revision_conflict(paths, extra):
    result = setup.handle({"op": "check", **extra}, paths.main)
    assert not result["ok"] and result["code"] == "revision_conflict" and result["status"] == 409
    assert not paths.env.exists()


def test_key_and_model():
    with pytest.raises(setup.SetupError):
        setup.proposed({"provider": "deepseek", "api_key": "   "}, {"DEEPSEEK_API_KEY": "old"})
    updates = setup.proposed({"provider": "deepseek", "model": "  abc  "}, {})
    assert updates[setup.PROVIDERS["deepseek"].model_env] == "abc"


def test_bom_settings(paths):
    data = paths.run / "data.json"
    data.write_text('{"sessions":[1]}', encoding="utf-8-sig")
    ctl.sync_settings(data, "http://localhost:8002")
    assert json.loads(data.read_text(encoding="utf-8"))["sessions"] == [1]


@pytest.mark.parametrize("raw", ["[]", "null", "42", '"x"'])
def test_state_recovery(paths, raw, monkeypatch):
    paths.state.write_text(raw, encoding="utf-8")
    assert run.read_state(paths.state) == ctl.load_state(paths.state) == {}
    calls = []
    original = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd) or original(fd))
    ctl.save_state(paths.state, {"version": 1})
    assert calls and run.read_state(paths.state) == {"version": 1}
    assert not list(paths.run.glob("*.tmp"))


def test_uninstall_ignores_launch_chain(paths, monkeypatch):
    runtime = paths.main / ".venv"
    runtime.mkdir()
    old = paths.run / "EvoWiki-previous-123.exe"
    old.touch()
    chain = [SimpleNamespace(pid=i, info={"exe": str(runtime / "python.exe")}) for i in range(1, 5)]
    chain[0].parents = lambda: chain[1:]
    monkeypatch.setattr(ctl.psutil, "Process", lambda: chain[0])
    monkeypatch.setattr(ctl.psutil, "process_iter", lambda attrs: chain)
    monkeypatch.setattr(ctl, "_autostart", lambda *args: None)
    monkeypatch.setattr(ctl, "_stop_tray", lambda *args: None)
    monkeypatch.setattr(ctl, "cmd_down", lambda *args: 0)
    args = SimpleNamespace(port=8002, remove_runtime=True, apply=True, delete_data=False)
    assert ctl.cmd_uninstall(paths, args) == 0
    assert runtime.exists() and not old.exists()


def test_pg_dump_env_only(paths, monkeypatch):
    monkeypatch.setattr(backup.tempfile, "gettempdir", lambda: str(paths.run))
    stale = paths.run / "evowiki-pg-old"
    stale.mkdir()
    os.utime(stale, (0, 0))

    def invoke(cmd, *, env, **kwargs):
        assert env["PGPASSWORD"] == "a@b" and "PGSERVICEFILE" not in env
        assert "a@b" not in str(cmd) and "password=" not in str(cmd)
        assert not list(paths.run.rglob("pg_service.conf")) and not stale.exists()
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(backup.subprocess, "run", invoke)
    cfg = backup.BackupConfig("postgresql://user:a%40b@localhost/db", "db", paths.run, paths.state, pg_dump="pg_dump")
    backup._pg_dump(cfg, paths.run / "test.dump")


@pytest.mark.parametrize("name", ["styles/part.css", "styles/order.json", "styles/assemble.mjs", "package.json"])
def test_plugin_change_same_size_same_time(paths, name):
    src = paths.plugin_src
    (src / "node_modules").mkdir(parents=True)
    item = src / name
    item.parent.mkdir(exist_ok=True)
    item.write_bytes(b"one")
    (src / "styles.css").write_bytes(b"body {}")
    (src / "manifest.json").write_bytes(b"{}")
    (src / "main.js").write_bytes(b"void 0;")
    ctl.record_build(src)
    assert not ctl.needs_build(src)
    before = ctl.runtime_signature(paths)
    stamp = item.stat().st_mtime_ns
    item.write_bytes(b"two")
    os.utime(item, ns=(stamp, stamp))
    assert ctl.needs_build(src)
    assert ctl.runtime_signature(paths) != before


def test_backend_cmd(paths, monkeypatch):
    monkeypatch.setenv("PATH", '"C:\\tools"&echo bad"')
    monkeypatch.setenv("LOCALAPPDATA", str(paths.main))
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    monkeypatch.setenv("EVOWIKI_PG_DUMP", "pg_dump")
    ctl.write_backend_cmd(paths, 8002, "uv", True, commit="test")
    cmd = paths.backend_cmd.read_text(encoding="utf-8")
    assert 'set "PATH=C:\\tools&echo bad"' in cmd and 'set "PYTHONUTF8=1"' in cmd
    assert "--env-file" not in cmd and ctl.ENV_EXEC in cmd
    assert ctl.default_fastembed_cache(dict(os.environ)) in cmd


def test_cache_and_extras(paths, monkeypatch):
    monkeypatch.setattr(ctl.sys, "platform", "win32")
    env = {"LOCALAPPDATA": str(paths.main)}
    assert Path(ctl.default_fastembed_cache(env)) == paths.main / "EvoWiki" / "fastembed"
    assert ctl.default_fastembed_cache({"FASTEMBED_CACHE_PATH": "custom"}) == "custom"
    monkeypatch.setattr(ctl.sys, "platform", "linux")
    assert Path(ctl.default_fastembed_cache({})) == Path.home() / ".cache/evowiki/fastembed"
    both = {"EVOWIKI_EMBED_PROVIDERS": "cuda", "EVOWIKI_SOURCE_EMBEDDER": "qwen3"}
    args = run.runtime_args(both)
    assert run.embed_conflict(both) and run.embed_device(both) == "cpu"
    assert "embed" in args and "embed-qwen" in args and "embed-gpu" not in args


def test_drain_timeout_undo(paths, monkeypatch):
    calls = []
    monkeypatch.setattr(ctl, "owned_backend", lambda *a: object())
    monkeypatch.setattr(ctl, "listener_owned", lambda *a: True)
    monkeypatch.setattr(ctl.LauncherBackend, "drain", lambda self, on: calls.append(on))
    monkeypatch.setattr(ctl.LauncherBackend, "health", lambda self: {"drained": True, "in_flight": 1})
    monkeypatch.setattr(ctl, "DRAIN_TIMEOUT", 0)
    with pytest.raises(ctl.Refused):
        ctl.stop_owned_backend(paths, {"backend": {"port": 8002}})
    assert calls == [True, False]


def test_restart_args_and_restore_port(paths):
    state = {"backend": {"bot": False, "from": "live", "vault": "my vault", "port": 9999}}
    assert run.restart_args(state, 8002) == ["up", "--port", "9999", "--vault", "my vault", "--no-bot", "--from", "live"]
    args = ["restore", "--backup=x", "--database=new", "--target-dir=out", "--confirm"]
    parsed, forwarded = run.launcher_options([*args, "--port", "9000"], paths.main)
    assert parsed.port == 9000 and forwarded == args


def test_english_catalog():
    messages = json.loads((ROOT / "scripts/launcher.en.json").read_text(encoding="utf-8-sig"))
    assert all(not re.search(r"[\u3400-\u9fff]", text) for text in messages.values())


def test_tray_contract():
    cs = (ROOT / "desktop/EvoWikiDesktop.cs").read_text(encoding="utf-8-sig")
    assert r"(postgresql://)[^:\s]+:[^@\s]+@" in cs and "AIza[0-9A-Za-z_-]{20,}" in cs
    assert "lock (portLock) servicePort = port" in cs and "lock (portLock) port = servicePort" in cs
    assert "仅退出托盘" in cs and "停止全部服务并退出" in cs
    assert cs.count('args.Add("--db")') == 1 and 'if (action == "down" && stopDatabase)' in cs
    assert "LauncherVault()" in cs and ": ConfiguredVault()" in cs


def test_preparation_inherits_env_and_exit_code(paths, monkeypatch):
    paths.env.write_bytes(setup.render(b"", {"T17_TEST": "a'\\b\"q"}))
    monkeypatch.delenv("T17_TEST", raising=False)
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    script = "import os,sys;sys.exit(17 if os.environ['T17_TEST']==%r and os.environ['FASTEMBED_CACHE_PATH'] else 1)"
    result = subprocess.run([sys.executable, str(ROOT / "scripts/evowiki_ctl.py"), ctl.ENV_EXEC,
                             str(paths.env), "-c", script % "a'\\b\"q"], timeout=20, check=False)
    assert result.returncode == 17


def test_state_lock_across_processes(paths):
    # A second interpreter must wait for the lock before replacing state.json.
    from evowiki.file_lock import file_lock

    code = """import sys
from pathlib import Path
from evowiki_ctl import save_state
path = Path(sys.argv[1])
print("ready", flush=True)
save_state(path, {"written": True})
"""
    lock = paths.state.with_name("state.json.lock")
    with file_lock(lock):
        child = subprocess.Popen([sys.executable, "-c", code, str(paths.state)], cwd=ROOT / "scripts",
                                 stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        assert child.stdout.readline().strip() == "ready"
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=0.3)
        assert not paths.state.exists()
    with child:
        assert child.wait(timeout=15) == 0
    assert run.read_state(paths.state) == {"written": True}


def test_graceful_stop(paths, monkeypatch):
    state = {"backend": {"port": 19000}}
    calls = []

    def wait(timeout):
        assert timeout == ctl.GRACE_TIMEOUT and (paths.run / "stop-19000").exists()
        calls.append("exit")

    monkeypatch.setattr(ctl, "owned_backend", lambda *a: SimpleNamespace(wait=wait))
    monkeypatch.setattr(ctl, "listener_owned", lambda *a: True)
    monkeypatch.setattr(ctl.LauncherBackend, "drain", lambda self, on: calls.append(on))
    monkeypatch.setattr(ctl.LauncherBackend, "health", lambda self: {"drained": True, "in_flight": 0})
    monkeypatch.setattr(ctl, "kill_tree", lambda proc: pytest.fail("already exited"))
    ctl.stop_owned_backend(paths, state)
    assert calls == [True, "exit"] and "backend" not in state and not (paths.run / "stop-19000").exists()


def test_listener_survives_disappearing_child():
    def gone(kind):
        raise ctl.psutil.NoSuchProcess(222)

    connection = SimpleNamespace(status=ctl.psutil.CONN_LISTEN, laddr=SimpleNamespace(port=8002))
    children = [SimpleNamespace(net_connections=gone), SimpleNamespace(net_connections=lambda kind: [connection])]
    root = SimpleNamespace(children=lambda recursive: children, net_connections=lambda kind: [])
    assert ctl.listener_owned(root, 8002)


def test_backup_exit_status_and_redaction(paths, monkeypatch, capsys):
    paths.env.write_text("EVOWIKI_DATABASE_URL=postgresql://user:private@localhost/db\nEVOWIKI_PG_DUMP=pg_dump\n",
                         encoding="utf-8")

    def fail(*args, **kwargs):
        raise backup.BackupFailed("private", returncode=23)

    monkeypatch.setattr(backup, "run_once", fail)
    monkeypatch.setattr(backup.tempfile, "gettempdir", lambda: str(paths.run))
    assert cli.main(["--env", str(paths.env), "backup"]) == 23
    err = capsys.readouterr().err
    assert "private" not in err
    assert "ignoring shell DB URLs" in err


def test_unsupported_libpq_secrets_fail_closed(paths, monkeypatch):
    monkeypatch.setattr(backup.tempfile, "gettempdir", lambda: str(paths.run))
    monkeypatch.setattr(backup.subprocess, "run", lambda *a, **kw: pytest.fail("secret reached child"))
    with pytest.raises(backup.BackupFailed, match="no safe"):
        cli._pg_restore("dbname=db sslpassword=fake-key-secret", paths.run / "in.dump", pg_dump="pg_dump")


def test_restore_stops_explicit_port_and_propagates_exit(paths, monkeypatch):
    calls = []
    monkeypatch.setattr(run.subprocess, "check_output", lambda *a, **kw: str(paths.main / ".git"))
    monkeypatch.setattr(run.shutil, "which", lambda name: name)
    monkeypatch.setattr(run.subprocess, "call", lambda cmd: calls.append(cmd) or (0 if "down" in cmd else 27))
    monkeypatch.setattr(sys, "argv", ["evowiki_run.py", "restore", "--backup=x", "--database=new",
                                      "--target-dir=out", "--confirm", "--port", "9200"])
    assert run.main() == 27
    assert calls[0][-3:] == ["down", "--port", "9200"] and "--port" not in calls[1]


def test_update_explicit_vault(paths):
    parsed, _ = run.launcher_options(["update", "--vault", "中文 vault", "--port", "8003"], paths.main)
    assert parsed.vault == "中文 vault" and parsed.port == 8003
