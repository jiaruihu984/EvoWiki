"""The periodic database backup (service/backup.py): pg_dump is replaced by a function that writes a file."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from evowiki.service.backup import KEEP, BackupBusy, BackupConfig, BackupFailed, run_once, status


def cfg(tmp_path: Path, **o) -> BackupConfig:
    return BackupConfig("postgresql://u@h:1/evowiki", "evowiki", tmp_path / "backups",
                        tmp_path / "control" / "backup.json", **o)


def dump(c: BackupConfig, out: Path) -> None:
    out.write_bytes(b"PGDMP")


def test_a_dump_is_written_once_a_day_and_the_latest_14_are_kept(tmp_path):
    c = cfg(tmp_path)
    day = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
    for i in range(20):
        made = run_once(c, day + timedelta(days=i), dump)
        assert made is not None and made.name == f"evowiki-{(day + timedelta(days=i)):%Y%m%d-%H%M%S}.dump"
    names = sorted(p.name for p in c.folder.glob("*.dump"))
    assert len(names) == KEEP == 14
    assert names[0].startswith("evowiki-20261107") and names[-1].startswith("evowiki-20261120")


def test_a_restart_within_the_day_does_not_dump_again(tmp_path):
    c = cfg(tmp_path)
    now = datetime(2026, 11, 5, 9, 0, tzinfo=UTC)
    assert run_once(c, now, dump) is not None
    assert run_once(c, now + timedelta(hours=3), dump) is None
    assert run_once(c, now + timedelta(hours=21), dump) is not None
    assert len(list(c.folder.glob("*.dump"))) == 2


def test_a_clock_set_back_still_backs_up_and_keeps_the_new_file(tmp_path):
    c = cfg(tmp_path, keep=2)
    ahead = datetime(2026, 11, 5, 9, 0, tzinfo=UTC)
    for d in (0, 1):
        run_once(c, ahead + timedelta(days=d), dump)
    now = ahead - timedelta(days=30)
    made = run_once(c, now, dump)
    assert made is not None and made.is_file() and len(list(c.folder.glob("*.dump"))) == 2
    assert run_once(c, now + timedelta(hours=1), dump) is None


def test_after_the_clock_was_set_back_the_order_is_that_of_writing(tmp_path):
    """Status and rotation follow what was written last, not the times in the names."""
    c = cfg(tmp_path, keep=3)
    ahead = datetime(2026, 11, 5, 9, 0, tzinfo=UTC)
    run_once(c, ahead, dump)
    back = ahead - timedelta(days=30)
    made = [run_once(c, back + timedelta(days=d), dump) for d in range(3)]
    assert {p.name for p in c.folder.glob("*.dump")} == {p.name for p in made}
    got = status(c)
    assert got["last_success_file"] == str(made[-1]) and got["files"] == [str(p) for p in made]
    assert got["last_success_at"] == (back + timedelta(days=2)).isoformat() and got["warning"] is None


def test_an_old_backup_that_cannot_be_removed_does_not_fail_the_new_one(tmp_path, monkeypatch):
    c = cfg(tmp_path, keep=1)
    day = datetime(2026, 11, 1, tzinfo=UTC)
    old = run_once(c, day, dump)
    unlink = Path.unlink

    def held(self, missing_ok=False):
        if self.name == old.name:
            raise PermissionError("in use")
        unlink(self, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", held)
    made = run_once(c, day + timedelta(days=1), dump)
    got = status(c)
    assert got["last_success_file"] == str(made) and got["last_failure_at"] is None and old.is_file()
    monkeypatch.undo()
    last = run_once(c, day + timedelta(days=2), dump)
    assert [p.name for p in c.folder.glob("*.dump")] == [last.name]


def test_a_status_without_a_zone_or_with_a_deleted_file_is_read(tmp_path):
    c = cfg(tmp_path)
    c.folder.mkdir(parents=True)
    c.state_file.parent.mkdir(parents=True)
    c.state_file.write_text(json.dumps({"last_success_at": "2026-11-05T09:00:00",
                                        "last_success_file": str(c.folder / "gone.dump")}), encoding="utf-8")
    assert status(c)["last_success_file"] is None and status(c)["last_success_at"] is None
    run_once(c, datetime(2026, 11, 6, 9, 0, tzinfo=UTC), dump)
    assert status(c)["last_success_at"] == "2026-11-06T09:00:00+00:00"


def test_a_failed_dump_leaves_nothing_that_looks_whole_and_keeps_the_old_ones(tmp_path):
    c = cfg(tmp_path)
    old = run_once(c, datetime(2026, 11, 1, tzinfo=UTC), dump)

    def broken(_c: BackupConfig, out: Path) -> None:
        out.write_bytes(b"half")
        raise BackupFailed("disk full")

    with pytest.raises(BackupFailed, match="disk full"):
        run_once(c, datetime(2026, 11, 2, tzinfo=UTC), broken)
    assert [p.name for p in c.folder.glob("*.dump")] == [old.name]
    assert not list(c.folder.glob("*.part"))


def test_other_databases_dumps_are_not_counted_or_removed(tmp_path):
    c = cfg(tmp_path, keep=1)
    c.folder.mkdir(parents=True)
    other = c.folder / "other-20260101-000000.dump"
    other.write_bytes(b"x")
    for d in (1, 2):
        run_once(c, datetime(2026, 11, d, tzinfo=UTC), dump)
    assert other.exists() and len(list(c.folder.glob("evowiki-*.dump"))) == 1


def test_only_the_database_the_env_file_names_is_backed_up(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("EVOWIKI_DATABASE_URL=postgresql://evowiki_app:pw@127.0.0.1:15432/evowiki", encoding="utf-8")
    env = {"EVOWIKI_DATABASE_URL": "postgresql://evowiki_app:pw@127.0.0.1:15432/evowiki",
           "EVOWIKI_ADMIN_DATABASE_URL": "postgresql://postgres:pw@127.0.0.1:15432/evowiki"}
    c = BackupConfig.from_env(env, env_file)
    assert c is not None and c.url.startswith("postgresql://postgres:") and c.dbname == "evowiki"
    assert c.folder == tmp_path / ".evowiki-run" / "backups"
    external = BackupConfig.from_env({**env, "EVOWIKI_BACKUP_DIR": str(tmp_path / "external" / "dumps")}, env_file)
    assert external is not None and external.state_file == c.state_file
    assert c.state_file.is_relative_to(tmp_path / ".evowiki-run" / "backup-state")
    assert BackupConfig.from_env({**env, "EVOWIKI_BACKUP_DIR": "off"}, env_file) is None
    assert BackupConfig.from_env({}, env_file) is None
    # a rig / audit / test database, or the same name on another port, is never backed up
    for other in ("postgresql://postgres@127.0.0.1:15433/audit_x", "postgresql://postgres@127.0.0.1:15433/evowiki_t_1_ab",
                  "postgresql://postgres@127.0.0.1:15433/evowiki", "postgresql://postgres@127.0.0.1:15432/evowiki_copy"):
        assert BackupConfig.from_env({"EVOWIKI_DATABASE_URL": other, "EVOWIKI_ADMIN_DATABASE_URL": other}, env_file) is None
    assert BackupConfig.from_env(env, tmp_path / "missing.env") is None


def test_the_password_never_reaches_a_message(tmp_path, monkeypatch):
    import subprocess

    from evowiki.service import backup

    c = BackupConfig("postgresql://postgres:s3cret!@127.0.0.1:1/evowiki", "evowiki", tmp_path,
                     tmp_path / "control" / "backup.json")
    seen = {}

    def fake_run(cmd, env, **_kw):
        seen.update(cmd=cmd, env=env)
        return subprocess.CompletedProcess(cmd, 1, "", 'FATAL: password "s3cret!" rejected for dbname=evowiki password=s3cret!')

    monkeypatch.setattr(backup, "pg_dump_path", lambda: "pg_dump")
    monkeypatch.setattr(backup.subprocess, "run", fake_run)
    with pytest.raises(BackupFailed) as e:
        backup._pg_dump(c, tmp_path / "x.part")
    assert "s3cret" not in str(e.value) and "***" in str(e.value)
    assert "s3cret" not in " ".join(seen["cmd"]) and seen["env"]["PGPASSWORD"] == "s3cret!"


def test_pg_dump_is_found_from_config_path_or_the_stable_copy_and_never_by_a_guess(tmp_path, monkeypatch):
    import sys

    from evowiki.service import backup

    exe = "pg_dump.exe" if sys.platform == "win32" else "pg_dump"
    monkeypatch.setattr(backup.shutil, "which", lambda _n: None)
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    with pytest.raises(BackupFailed, match="EVOWIKI_PG_DUMP"):
        backup.pg_dump_path({}, env_file)
    stable = tmp_path / ".pg18" / "bin"
    stable.mkdir(parents=True)
    (stable / exe).write_text("", encoding="utf-8")
    assert backup.pg_dump_path({}, env_file) == str(stable / exe)
    monkeypatch.setattr(backup.shutil, "which", lambda _n: "C:/pg/bin/pg_dump.exe")
    assert backup.pg_dump_path({}, env_file) == "C:/pg/bin/pg_dump.exe"
    assert backup.pg_dump_path({"EVOWIKI_PG_DUMP": "D:/x/pg_dump.exe"}, env_file) == "D:/x/pg_dump.exe"


def test_status_exposes_newer_failure_and_recovers_from_corrupt_state(tmp_path):
    from evowiki.service import backup
    c = cfg(tmp_path)
    day = datetime(2026, 11, 1, tzinfo=UTC)
    first = run_once(c, day, dump)

    def broken(_cfg, _out):
        raise BackupFailed("disk full")

    with pytest.raises(BackupFailed):
        run_once(c, day + timedelta(days=1), broken)
    state = backup.status(c)
    assert state["last_success_file"] == str(first)
    assert state["warning"] == "disk full" and not state["running"]
    run_once(c, day + timedelta(days=2), dump)
    assert backup.status(c)["warning"] is None
    c.state_file.write_text("broken", encoding="utf-8")
    assert backup.status(c)["last_success_file"].endswith("20261103-000000.dump")
    assert backup.status(None)["disabled"] is True


def test_running_backup_is_fenced_and_interrupted_status_is_reconciled(tmp_path):
    from evowiki.service import backup
    c = cfg(tmp_path)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    with backup._backup_lock(c):
        assert backup.status(c)["running"]
        with pytest.raises(BackupBusy, match="already running"):
            run_once(c, now, dump)
        assert backup.status(c)["last_failure_at"] is None
        assert not c.state_file.exists()
    c.state_file.parent.mkdir(parents=True, exist_ok=True)
    backup.atomic_json(c.state_file, {"running": True})
    assert backup.status(c)["running"] is False


def test_ledger_is_bundled_and_missing_ledger_fails_without_a_complete_dump(tmp_path):
    from evowiki.service import backup
    ledger = tmp_path / "forget-ledger.jsonl"
    ledger.write_text("", encoding="utf-8")
    c = cfg(tmp_path, ledger=ledger)
    day = datetime(2026, 11, 1, tzinfo=UTC)
    made = run_once(c, day, dump)
    assert made.with_suffix(".ledger.jsonl").read_text(encoding="utf-8") == ""
    ledger.unlink()
    with pytest.raises(BackupFailed, match="ledger is missing"):
        run_once(c, day + timedelta(days=1), dump)
    assert len(list(c.folder.glob("*.dump"))) == 1
    assert "ledger" in backup.status(c)["warning"]


@pytest.mark.parametrize("obstruction", ["destination", "parent", "lock"])
def test_filesystem_failure_keeps_success_and_failure_until_complete_retry(tmp_path, obstruction):
    from dataclasses import replace

    from evowiki.service import backup

    c = replace(cfg(tmp_path), folder=tmp_path / "external" / "backups")
    day = datetime(2026, 11, 1, tzinfo=UTC)
    first = run_once(c, day, dump)
    original = first.read_bytes()
    blocked = c.folder if obstruction == "destination" else c.folder.parent if obstruction == "parent" else c.folder / "evowiki.lock"
    hold = blocked.with_name(blocked.name + "-hold")
    blocked.rename(hold)
    if obstruction == "lock":
        blocked.mkdir()
    else:
        blocked.write_text("owned blocker", encoding="utf-8")
    try:
        with pytest.raises(BackupFailed):
            run_once(c, day + timedelta(hours=1), dump, force=True)
        state = backup.status(c)
        assert state["last_success_file"] == str(first)
        assert state["last_failure_at"] == (day + timedelta(hours=1)).isoformat()
        assert state["last_failure_reason"] and state["warning"]
        assert not state["running"]
        # Reconstructing the config reads durable control state, not an in-memory cache.
        assert backup.status(replace(c))["last_failure_reason"] == state["last_failure_reason"]
    finally:
        blocked.rmdir() if obstruction == "lock" else blocked.unlink()
        hold.rename(blocked)
    assert first.read_bytes() == original
    assert backup.status(c)["last_failure_reason"] == state["last_failure_reason"]
    assert run_once(c, day + timedelta(hours=2), dump) is None
    assert backup.status(c)["last_failure_at"] is not None
    run_once(c, day + timedelta(hours=3), dump, force=True)
    state = backup.status(c)
    assert state["last_success_at"] == (day + timedelta(hours=3)).isoformat()
    assert state["last_failure_at"] is None and state["last_failure_reason"] is None
    assert state["warning"] is None


def test_automatic_failure_is_visible_after_destination_returns(tmp_path, monkeypatch):
    from threading import Event

    from evowiki.service import backup

    c = cfg(tmp_path)
    day = datetime(2026, 11, 1, tzinfo=UTC)
    first = run_once(c, day, dump)
    hold = c.folder.with_name("backups-hold")
    c.folder.rename(hold)
    c.folder.write_text("owned blocker", encoding="utf-8")
    reported = Event()
    monkeypatch.setattr(backup.log, "error", lambda *_args: reported.set())
    try:
        worker, stop = backup.start_background(c, lambda: day + timedelta(days=1))
        try:
            assert reported.wait(5)
        finally:
            stop.set()
            worker.join(5)
        assert not worker.is_alive()
        assert backup.status(c)["last_failure_reason"]
    finally:
        c.folder.unlink()
        hold.rename(c.folder)
    state = backup.status(c)
    assert state["last_success_file"] == str(first)
    assert state["warning"] == state["last_failure_reason"]


def test_control_state_write_failure_is_explicit_and_never_reported_as_success(tmp_path):
    from evowiki.service import backup

    c = cfg(tmp_path)
    c.state_file.parent.write_text("owned control blocker", encoding="utf-8")
    with pytest.raises(BackupFailed, match="cannot lock backup status"):
        run_once(c, datetime(2026, 11, 1, tzinfo=UTC), dump)
    assert "backup status lock" in backup.status(c)["warning"]
    assert not list(c.folder.glob("*.part"))


def test_result_write_failure_under_control_lock_is_not_silently_ignored(tmp_path, monkeypatch):
    import errno

    from evowiki.service import backup

    c = cfg(tmp_path)
    write = backup.atomic_json

    def full_state_disk(path, state):
        if path == c.state_file:
            raise OSError(errno.ENOSPC, "control disk full")
        write(path, state)

    monkeypatch.setattr(backup, "atomic_json", full_state_disk)
    with pytest.raises(BackupFailed, match="cannot save backup status: .*control disk full"):
        run_once(c, datetime(2026, 11, 1, tzinfo=UTC), dump)
    assert not list(c.state_file.parent.glob("*.part"))


def test_lock_io_failure_is_not_mistaken_for_another_running_backup(tmp_path, monkeypatch):
    import errno
    import sys

    from evowiki.service import backup

    c = cfg(tmp_path)
    day = datetime(2026, 11, 1, tzinfo=UTC)
    first = run_once(c, day, dump)

    def broken_lock(*_args):
        raise OSError(errno.EIO, "lock I/O failed")

    if sys.platform == "win32":
        import msvcrt
        monkeypatch.setattr(msvcrt, "locking", broken_lock)
    else:
        import fcntl
        monkeypatch.setattr(fcntl, "flock", broken_lock)
    with pytest.raises(BackupFailed, match="lock I/O failed"):
        run_once(c, day + timedelta(days=1), dump)
    state = backup.status(c)
    assert not state["running"] and "lock I/O failed" in state["warning"]
    assert state["last_success_file"] == str(first)


def test_old_failure_cannot_overwrite_a_new_success(tmp_path, monkeypatch):
    from threading import Event, Thread, current_thread

    from evowiki.service import backup

    c = cfg(tmp_path)
    day = datetime(2026, 11, 1, tzinfo=UTC)
    run_once(c, day, dump)
    hold = c.folder.with_name("backups-hold")
    c.folder.rename(hold)
    c.folder.write_text("owned blocker", encoding="utf-8")
    paused, resume = Event(), Event()
    save = backup._save_status
    failures = []

    def gated_save(config, state):
        if current_thread().name == "old-failure" and state["last_failure_at"]:
            paused.set()
            assert resume.wait(5)
        save(config, state)

    def first_attempt():
        try:
            run_once(c, day + timedelta(hours=1), dump, force=True)
        except BackupFailed as exc:
            failures.append(str(exc))

    monkeypatch.setattr(backup, "_save_status", gated_save)
    worker = Thread(target=first_attempt, name="old-failure")
    worker.start()
    try:
        assert paused.wait(5)
        c.folder.unlink()
        hold.rename(c.folder)
        with pytest.raises(BackupBusy):
            run_once(c, day + timedelta(hours=2), dump, force=True)
        assert backup.status(c)["running"]
    finally:
        resume.set()
        worker.join(5)
        if hold.exists():
            c.folder.unlink()
            hold.rename(c.folder)
    assert not worker.is_alive() and failures
    run_once(c, day + timedelta(hours=3), dump, force=True)
    state = backup.status(c)
    assert state["last_success_at"] == (day + timedelta(hours=3)).isoformat()
    assert state["last_failure_at"] is None and state["warning"] is None


def test_instances_with_separate_control_state_still_share_destination_lock(tmp_path):
    from dataclasses import replace

    from evowiki.service import backup

    c = cfg(tmp_path)
    other = replace(c, state_file=tmp_path / "other-instance" / "backup.json")
    with backup._backup_lock(c):
        with pytest.raises(BackupBusy):
            run_once(other, datetime(2026, 11, 1, tzinfo=UTC), dump)
        assert backup.status(other)["running"]
        assert not other.state_file.exists()


@pytest.mark.parametrize("operation", ["dump", "restore"])
def test_database_tools_preserve_all_libpq_options_without_password_argv(tmp_path, monkeypatch, operation):
    import subprocess

    import evowiki_backup
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from evowiki.service import backup

    options = {"host": "db.example", "hostaddr": "192.0.2.1", "port": "5433", "dbname": "archive",
                   "user": "backup", "password": "fake-db-secret", "sslmode": "verify-full",
                   "sslrootcert": "D:/证书/root.pem", "sslcert": "D:/cert/client.pem", "sslkey": "D:/cert/client.key",
                   "options": "-c statement_timeout=4321",
                   "keepalives_idle": "23", "application_name": "backup test"}
    seen = {}
    def fake_run(cmd, env, **kwargs):
        assert "fake-db-secret" not in " ".join(cmd)
        assert "fake-key-secret" not in " ".join(cmd)
        assert "PGSERVICEFILE" not in env
        seen["options"] = conninfo_to_dict(cmd[cmd.index("--dbname") + 1])
        seen["options"]["password"] = env["PGPASSWORD"]
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(backup.subprocess, "run", fake_run)
    monkeypatch.setenv("PGSSLMODE", "disable")
    url = make_conninfo(**options)
    if operation == "dump":
        backup._pg_dump(BackupConfig(url, "archive", tmp_path, tmp_path / "state", pg_dump="pg_dump"), tmp_path / "x")
    else:
        evowiki_backup._pg_restore(url, tmp_path / "x", pg_dump="pg_dump")
    assert seen["options"] == options


@pytest.mark.parametrize("operation", ["dump", "restore"])
def test_database_tools_resolve_named_service_with_libpq(db_url, tmp_path, monkeypatch, operation):
    import subprocess

    import evowiki_backup
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from evowiki.service import backup

    source = tmp_path / "original-service.conf"
    original = {**conninfo_to_dict(db_url), "application_name": "named-service-backup",
                "options": "-c statement_timeout=4321", "password": "fake-test-password"}
    source.write_text("[test_service]\n" + "".join(f"{k}={v}\n" for k, v in original.items()), encoding="utf-8")
    monkeypatch.setenv("PGSERVICEFILE", str(source))
    def fake_run(cmd, env, **kwargs):
        assert "PGSERVICEFILE" not in env
        values = conninfo_to_dict(cmd[cmd.index("--dbname") + 1])
        assert "service" not in values and "password" not in values
        values["password"] = env["PGPASSWORD"]
        assert values.items() >= original.items()
        assert "fake-test-password" not in " ".join(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(backup.subprocess, "run", fake_run)
    url = make_conninfo(service="test_service")
    if operation == "dump":
        backup._pg_dump(BackupConfig(url, original["dbname"], tmp_path, tmp_path / "state", pg_dump="pg_dump"), tmp_path / "x")
    else:
        evowiki_backup._pg_restore(url, tmp_path / "x", pg_dump="pg_dump")
    assert source.exists()


def test_shared_backup_dir_isolates_instances_by_port_and_preserves_legacy_manifests(tmp_path):
    """Two instances with the same DB name on different ports sharing one backup
    directory with keep=1 must not skip on or prune each other's backups; legacy manifests of
    unknown ownership are preserved read-only with explanation."""
    import json

    from evowiki.service import backup

    shared = tmp_path / "shared-backups"
    cfg_a = BackupConfig("postgresql://postgres@127.0.0.1:15432/evowiki", "evowiki", shared,
                         tmp_path / "state-a" / "backup.json", keep=1)
    cfg_b = BackupConfig("postgresql://postgres@127.0.0.1:25432/evowiki", "evowiki", shared,
                         tmp_path / "state-b" / "backup.json", keep=1)

    # Plant a legacy backup without instance/target ownership metadata
    shared.mkdir(parents=True)
    legacy_dump = shared / "evowiki-20261001-000000.dump"
    legacy_dump.write_bytes(b"PGDMPlegacy-body")
    legacy_manifest = legacy_dump.with_suffix(".manifest.json")
    legacy_manifest.write_text(json.dumps({
        "format": 1, "created_at": "2026-10-01T00:00:00+00:00", "database": "evowiki",
        "files": {legacy_dump.name: backup.file_hash(legacy_dump)}, "migrations": [], "inventory": {},
    }), encoding="utf-8")

    day = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
    made_a = run_once(cfg_a, day, dump)
    assert made_a is not None

    # B runs 1 hour later (within FRESH_S): must NOT skip based on A's backup, nor prune A or legacy
    made_b1 = run_once(cfg_b, day + timedelta(hours=1), dump, force=False)
    assert made_b1 is not None, "B must not skip backup based on A's backup"
    assert made_a.exists(), "B must not prune A's backup"
    assert legacy_dump.exists(), "B must not prune legacy backup of unknown ownership"

    # B runs again next day with keep=1: only B's older backup is pruned; A and legacy stay
    made_b2 = run_once(cfg_b, day + timedelta(days=1, hours=1), dump, force=False)
    assert made_b2 is not None
    assert not made_b1.exists()
    assert made_a.exists(), "A's backup must remain untouched"
    assert legacy_dump.exists(), "legacy unknown-ownership backup must remain read-only/preserved"

    st_b = backup.status(cfg_b)
    assert st_b["files"] == [str(made_b2)]
    assert str(legacy_dump) in st_b.get("legacy_files", [])
    assert st_b.get("legacy_notice")


def test_live_worktree_uses_instance_root_for_backup_config(tmp_path, monkeypatch):
    """Running from a sibling live worktree resolves the main checkout via
    EVOWIKI_INSTANCE_ROOT so backups are not silently disabled."""
    from evowiki.service import backup

    main_root = tmp_path / "EvoWiki"
    live_root = tmp_path / "EvoWiki-live"
    main_root.mkdir()
    (live_root / "src" / "evowiki" / "service").mkdir(parents=True)
    db = "postgresql://evowiki_app:pw@127.0.0.1:15432/evowiki"
    (main_root / ".env").write_text(f"EVOWIKI_DATABASE_URL={db}\n", encoding="utf-8")

    fake_file = live_root / "src" / "evowiki" / "service" / "backup.py"
    fake_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(backup, "__file__", str(fake_file))

    env = {"EVOWIKI_DATABASE_URL": db, "EVOWIKI_INSTANCE_ROOT": str(main_root)}
    c = BackupConfig.from_env(env)
    assert c is not None, "sibling live worktree with EVOWIKI_INSTANCE_ROOT must not disable backups"
    assert c.folder == main_root / ".evowiki-run" / "backups"
    assert c.state_file.is_relative_to(main_root / ".evowiki-run" / "backup-state")


def test_corrupted_truncated_dump_is_exposed_triggers_replacement_and_preserves_last_good(tmp_path, monkeypatch):
    """Truncating a backup down to only the PGDMP header while keeping its manifest
    must be exposed by status, allow replacement backup to run, preserve the last known-good
    backup, and avoid re-hashing intact dumps on every UI refresh."""
    from evowiki.service import backup

    def full_dump(_c: BackupConfig, out: Path) -> None:
        out.write_bytes(b"PGDMP" + b"0123456789abcdef" * 64)

    c = cfg(tmp_path, keep=2)
    day = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
    good1 = run_once(c, day, full_dump)
    good2 = run_once(c, day + timedelta(days=1), full_dump)
    assert good1 is not None and good2 is not None

    # Repeated UI status refreshes on intact dumps must NOT re-hash the dump file
    hash_calls: list[Path] = []
    real_hash = backup.file_hash

    def spy_hash(path: Path) -> str:
        hash_calls.append(path)
        return real_hash(path)

    monkeypatch.setattr(backup, "file_hash", spy_hash)
    st_ok1 = backup.status(c)
    st_ok2 = backup.status(c)
    assert st_ok1["warning"] is None and st_ok2["warning"] is None
    assert hash_calls == [], f"UI status refreshes must not re-hash intact dumps: {hash_calls}"

    # Truncate latest dump to only the 5-byte PGDMP header while keeping its manifest intact
    good2.write_bytes(b"PGDMP")
    st_bad = backup.status(c)
    assert st_bad["warning"] is not None and "corrupt" in st_bad["warning"].lower()
    assert st_bad["last_success_file"] == str(good1), "last known-good backup must be surfaced"
    assert str(good2) in st_bad.get("corrupted_files", [])
    assert str(good2) not in st_bad["files"]

    # Replacement backup MUST trigger (not skip within FRESH_S) and MUST NOT lose good1
    good3 = run_once(c, day + timedelta(days=1, hours=1), full_dump, force=False)
    assert good3 is not None, "replacement backup must trigger when latest dump is corrupted"
    assert good1.exists(), "last known-good backup must not be pruned due to a corrupted dump"
    assert backup.status(c)["warning"] is None


def test_backup_before_migration_rejects_mismatched_admin_and_app_database_target(tmp_path):
    """App and admin connections may use different roles, but pre-migration backup
    must refuse when they point to different databases (host/port/dbname)."""
    from evowiki.service import backup

    env_file = tmp_path / ".env"
    app_url = "postgresql://evowiki_app:pw@127.0.0.1:15432/evowiki"
    admin_wrong_port = "postgresql://postgres:pw@127.0.0.1:25432/evowiki"
    env_file.write_text(
        f"EVOWIKI_DATABASE_URL={app_url}\nEVOWIKI_ADMIN_DATABASE_URL={admin_wrong_port}\n",
        encoding="utf-8",
    )
    with pytest.raises(BackupFailed, match="different database|same database"):
        backup.backup_before_migration(
            {"EVOWIKI_DATABASE_URL": app_url, "EVOWIKI_ADMIN_DATABASE_URL": admin_wrong_port},
            env_file, tmp_path / "backups",
        )
