"""Backup/list/restore-check/restore without model calls or test infrastructure.

Restore creates a new database and directory. The launcher stops the owned backend before
a confirmed restore switches .env. The latest external forget ledger is required separately.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from envfile import database_summary, read_env_file
from evowiki_args import backup_parser

from evowiki.service import backup


def inspect_backup(path: Path) -> dict:
    """A complete bundle is the dump and both checksummed sidecars."""
    manifest = json.loads(path.with_suffix(".manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("format") != 1:
        raise backup.BackupFailed("unsupported backup format")
    if (not isinstance(manifest.get("migrations"), list) or not isinstance(manifest.get("inventory"), dict)
            or not isinstance(manifest.get("postgres_version"), int) or not isinstance(manifest.get("owner"), str)
            or not isinstance(manifest.get("files"), dict)):
        raise backup.BackupFailed("backup manifest metadata is missing or invalid")
    required = {path.name, path.with_suffix(".ledger.jsonl").name}
    if set(manifest.get("files", {})) != required:
        raise backup.BackupFailed("backup is missing the database or forget ledger")
    for name, digest in manifest["files"].items():
        if Path(name).name != name or backup.file_hash(path.parent / name) != digest:
            raise backup.BackupFailed("backup file checksum does not match its manifest")
    return manifest


def merge_ledger(
    archived: Path,
    latest: Path,
    target: Path,
    *,
    extra_rows: Sequence[Mapping[str, Any]] = (),
    verify_continuity: bool = True,
) -> dict[str, Any]:
    from evowiki.memory.tombstone import (
        Ledger,
        LedgerError,
        _canonical_payload,
        validate_external_ledger,
        write_external_ledger_atomic,
    )
    if not latest.is_file():
        raise backup.BackupFailed("latest external forget ledger is missing; provide --ledger before restoring")
    try:
        archived_rows = Ledger(archived).rows(strict=True)
        latest_rows, _meta = validate_external_ledger(latest)
    except LedgerError as exc:
        raise backup.BackupFailed(f"untrustworthy or unreadable forget ledger: {exc}") from exc

    if verify_continuity and archived_rows:
        latest_ids = {r.request_id for r in latest_rows}
        latest_ids.update(str(p.get("request_id")) for p in extra_rows if isinstance(p, Mapping) and p.get("request_id"))
        missing_ids = sorted({r.request_id for r in archived_rows} - latest_ids)
        if missing_ids:
            raise backup.BackupFailed(
                f"forget ledger continuity gap: latest ledger is missing {len(missing_ids)} request(s) "
                "already present in the backup snapshot; provide a trustworthy --ledger"
            )

    state_rank = {"requested": 0, "committed": 1, "superseded": 2}
    seen: set[str] = set()
    payloads: list[dict[str, Any]] = []

    def _add(raw: Mapping[str, Any]) -> None:
        canonical = _canonical_payload(raw)
        sig = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
        if sig not in seen:
            seen.add(sig)
            payloads.append(canonical)

    for path in (archived, latest):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                _add(json.loads(line))
    for raw in extra_rows:
        _add(raw)

    payloads.sort(key=lambda r: (
        r["at"],
        state_rank.get(r["state"], 9),
        json.dumps(r, sort_keys=True, ensure_ascii=False),
    ))
    return write_external_ledger_atomic(target, payloads, authority="merged")


def inventory_hash(conn) -> str:
    return hashlib.sha256(json.dumps(backup.inventory(conn), sort_keys=True).encode()).hexdigest()


def has_new_writes(admin_url: str, database: str, baseline_inventory_hash: str) -> bool:
    """Whether `database` has received any data changes since `baseline_inventory_hash`."""
    with psycopg.connect(make_conninfo(admin_url, dbname=database), connect_timeout=10) as conn:
        return inventory_hash(conn) != baseline_inventory_hash


def rollback_switch(
    env_file: Path,
    previous_env_bytes: bytes,
    *,
    admin_url: str,
    new_database: str,
    baseline_inventory_hash: str,
) -> None:
    """Roll back `.env` to `previous_env_bytes` ONLY if the new database is verified free of writes."""
    from evowiki_setup import write_atomic

    try:
        dirty = has_new_writes(admin_url, new_database, baseline_inventory_hash)
    except psycopg.Error as exc:
        raise backup.BackupFailed(
            f"cannot verify whether new database {new_database} received writes; refusing automatic rollback: "
            f"{backup.scrub(str(exc), admin_url)}"
        ) from exc
    if dirty:
        raise backup.BackupFailed(
            f"new database {new_database} has already received writes; refusing automatic rollback to an older snapshot"
        )
    write_atomic(env_file, previous_env_bytes)


def _probe_old_db_forget_state(admin: str) -> tuple[bool, list[dict[str, Any]], set[str]]:
    """Best-effort read of forget_tombstone and forget_request from the old DB when reachable."""
    try:
        with psycopg.connect(admin, connect_timeout=5) as conn:
            tombstones: list[dict[str, Any]] = []
            if conn.execute("select to_regclass('public.forget_tombstone')").fetchone()[0] is not None:
                tombstones = [
                    r[0] for r in conn.execute(
                        "select payload from forget_tombstone order by created_at, "
                        "case status when 'requested' then 0 when 'committed' then 1 else 2 end, id"
                    ).fetchall()
                ]
            request_ids: set[str] = set()
            if conn.execute("select to_regclass('public.forget_request')").fetchone()[0] is not None:
                request_ids = {r[0] for r in conn.execute("select request_id from forget_request").fetchall()}
            return True, tombstones, request_ids
    except psycopg.Error:
        return False, [], set()


def _pg_restore(url: str, path: Path, *, pg_dump: str | None = None) -> None:
    tool = Path(pg_dump or backup.pg_dump_path()).with_name("pg_restore.exe" if sys.platform == "win32" else "pg_restore")
    connection = url
    try:
        with backup.pg_tool_connection(url) as (env, connection):
            r = subprocess.run([str(tool), "--exit-on-error", "--dbname", backup.tool_dbname(connection), str(path)],
                               env=env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", check=False)
    except OSError as exc:
        raise backup.BackupFailed(backup.scrub(str(exc), connection)) from exc
    if r.returncode:
        raise backup.BackupFailed(backup.scrub(r.stderr.strip() or "pg_restore failed", connection), returncode=r.returncode)


def validate_application(env: dict[str, str], admin: str, ledger: Path) -> dict:
    """Real app startup/read routes, with durable work deliberately not resumed."""
    from fastapi.testclient import TestClient

    from evowiki.service.app import create_app
    from evowiki.service.deps import build_services
    from evowiki.store.db import role_problem
    validation_vault = ledger.resolve().parent / "validation-vault"
    (validation_vault / ".obsidian").mkdir(parents=True)
    safe_env = {k: v for k, v in env.items() if not k.endswith("_API_KEY")}
    safe_env.update(EVOWIKI_DATABASE_URL=make_conninfo(env["EVOWIKI_DATABASE_URL"],
                                                    dbname=conninfo_to_dict(admin)["dbname"]),
                    EVOWIKI_ADMIN_DATABASE_URL=admin, EVOWIKI_FORGET_LEDGER=str(ledger),
                    EVOWIKI_VAULT=str(validation_vault), EVOWIKI_EMBEDDER="hash",
                    EVOWIKI_SOURCE_EMBEDDER="shared", EVOWIKI_BOT="off", EVOWIKI_BACKUP_DIR="off", EVOWIKI_OTEL_ENDPOINT="")
    with psycopg.connect(safe_env["EVOWIKI_DATABASE_URL"], connect_timeout=10) as conn:
        if problem := role_problem(conn):
            raise backup.BackupFailed(problem)
        users = [r[0] for r in conn.execute("select user_id from app_user order by user_id")]
    svc = build_services(safe_env)
    svc.durable = None
    try:
        app = create_app(svc)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            ready = client.get("/health/ready")
            if ready.status_code != 200 or not app.state.memory_ready or app.state.forget_left:
                raise backup.BackupFailed("restored application is not ready, including forget reconciliation")
            for user in users:
                response = client.get("/wiki/graph", headers={"X-EvoWiki-User": user})
                if response.status_code != 200:
                    raise backup.BackupFailed("restored Wiki could not be read by the application")
        return {"ready": True, "wiki_users_verified": len(users), "forget_reconciled": True,
                "validation_vault": str(validation_vault)}
    finally:
        svc.pool.close()


def restore_backup(env: dict[str, str], path: Path, database: str, target: Path,
                   *, latest_ledger: Path | None = None) -> dict:
    from evowiki.memory.tombstone import LedgerError, ledger_path, validate_external_ledger
    from evowiki.store.migrate import MIGRATIONS_DIR
    backup.validate_database_targets(env.get("EVOWIKI_DATABASE_URL", ""), env.get("EVOWIKI_ADMIN_DATABASE_URL"))
    manifest = inspect_backup(path)
    known = sorted(p.stem for p in MIGRATIONS_DIR.glob("*.sql"))
    applied = manifest["migrations"]
    if not applied or applied != known[:len(applied)] or not any(x.startswith("0082_") for x in applied):
        raise backup.BackupFailed("unsupported backup migrations: use this release or a supported older schema (0082+)")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", database):
        raise backup.BackupFailed("new database name must use lowercase letters, numbers or underscores")
    admin = env.get("EVOWIKI_ADMIN_DATABASE_URL") or env["EVOWIKI_DATABASE_URL"]
    if database in {conninfo_to_dict(admin).get("dbname"), conninfo_to_dict(env["EVOWIKI_DATABASE_URL"]).get("dbname")}:
        raise backup.BackupFailed("restore requires a different, new database")
    target = target.resolve()
    if target.exists():
        raise backup.BackupFailed("restore target directory must not already exist")
    latest = latest_ledger or ledger_path(env)
    old_reachable, old_tombstones, old_request_ids = _probe_old_db_forget_state(admin)
    if not latest.is_file():
        raise backup.BackupFailed("latest external forget ledger is missing; provide --ledger")
    try:
        latest_rows, latest_meta = validate_external_ledger(latest)
    except LedgerError as exc:
        raise backup.BackupFailed(f"untrustworthy latest forget ledger: {exc}") from exc
    if old_reachable:
        covered = {r.request_id for r in latest_rows} | {
            str(p.get("request_id")) for p in old_tombstones if isinstance(p, Mapping) and p.get("request_id")
        }
        missing_in_ledger = old_request_ids - covered
        if missing_in_ledger:
            raise backup.BackupFailed(
                "old database contains forget requests missing from the forget ledger; refusing unsafe restore"
            )
    else:
        # Old DB is unreachable: require trustworthy external ledger metadata if snapshot tracked DB forgets.
        snap_forgets = manifest.get("inventory", {}).get("forget_request", {}).get("rows", 0)
        snap_auth = (manifest.get("forget_ledger") or {}).get("authority")
        if not latest_rows and latest_meta is None and (snap_forgets > 0 or snap_auth == "postgres"):
            raise backup.BackupFailed(
                "old database is unreachable and no trustworthy latest forget ledger exists; refusing unsafe restore"
            )
    target.mkdir(parents=True)
    created: list[str] = []          # the database, once this restore has created it
    try:
        return _restore_into(env, path, manifest, applied, admin, database, target, latest, created,
                             extra_rows=old_tombstones)
    except BaseException:
        _discard_restore(admin, created, target)
        raise


def _discard_restore(admin: str, created: list[str], target: Path) -> None:
    """A failed restore removes what it created, so the same command can simply be run again."""
    shutil.rmtree(target, ignore_errors=True)
    if not created:
        return
    database = created[0]
    try:
        with psycopg.connect(make_conninfo(admin, dbname="postgres"), autocommit=True, connect_timeout=10) as conn:
            conn.execute(psycopg.sql.SQL("drop database if exists {} with (force)").format(psycopg.sql.Identifier(database)))
    except psycopg.Error as exc:
        print(json.dumps({"cleanup": f"could not drop database {database}: {backup.scrub(str(exc), admin)}"},
                         ensure_ascii=False), file=sys.stderr)


def _restore_into(env, path, manifest, applied, admin, database, target, latest, created, *,
                  extra_rows: Sequence[Mapping[str, Any]] = ()):
    from evowiki.store.db import APP_ROLE
    from evowiki.store.migrate import migrate
    merged = target / "forget-ledger.jsonl"
    merge_ledger(path.with_suffix(".ledger.jsonl"), latest, merged, extra_rows=extra_rows)
    restored = make_conninfo(admin, dbname=database)
    with psycopg.connect(make_conninfo(admin, dbname="postgres"), autocommit=True, connect_timeout=10) as conn:
        if conn.execute("select 1 from pg_database where datname=%s", (database,)).fetchone():
            raise backup.BackupFailed("restore database already exists; choose a new name")
        if not conn.execute("select rolsuper from pg_roles where rolname=current_user").fetchone()[0]:
            raise backup.BackupFailed("restore needs the cluster administrator to prepare roles and extension grants")
        if conn.info.server_version // 10000 < manifest["postgres_version"] // 10000:
            raise backup.BackupFailed("restoring to an older PostgreSQL major version is unsupported")
        for role in {APP_ROLE, "evowiki_forget_owner", manifest["owner"]}:
            if not conn.execute("select 1 from pg_roles where rolname=%s", (role,)).fetchone():
                login = psycopg.sql.SQL("LOGIN") if role == APP_ROLE else psycopg.sql.SQL("NOLOGIN")
                conn.execute(psycopg.sql.SQL("create role {} {}").format(psycopg.sql.Identifier(role), login))
                password = conninfo_to_dict(env["EVOWIKI_DATABASE_URL"]).get("password")
                if role == APP_ROLE and password:
                    conn.execute(psycopg.sql.SQL("alter role {} password {}").format(
                        psycopg.sql.Identifier(role), psycopg.sql.Literal(password)))
        if not conn.execute("select 1 from pg_available_extensions where name='vector'").fetchone():
            raise backup.BackupFailed("pgvector is not installed on the target PostgreSQL server")
        conn.execute(psycopg.sql.SQL("create database {} template template0").format(psycopg.sql.Identifier(database)))
        created.append(database)
    _pg_restore(restored, path, pg_dump=env.get("EVOWIKI_PG_DUMP"))
    with psycopg.connect(restored) as conn:
        got, want = backup.inventory(conn), manifest["inventory"]
        if any("sha256" in v for v in want.values()):   # a backup made before fingerprints: counts only
            got = {t: {"rows": v["rows"]} for t, v in got.items()}
            want = {t: {"rows": v["rows"]} for t, v in want.items()}
        if got != want:
            raise backup.BackupFailed("restored table content differs from the backup snapshot")
        actual = [r[0] for r in conn.execute("select id from schema_migrations order by id")]
        if actual != applied:
            raise backup.BackupFailed("restored migration history differs from the manifest")
        conn.execute(psycopg.sql.SQL("grant connect, temporary on database {} to {}").format(
            psycopg.sql.Identifier(database), psycopg.sql.Identifier(APP_ROLE)))
        conn.commit()
        migrate(conn)
    app_report = validate_application(env, restored, merged)
    with psycopg.connect(restored, connect_timeout=10) as conn:
        post_hash = inventory_hash(conn)
    report = {"database": database, "directory": str(target), "dump_sha256": backup.file_hash(path),
              "content_verified": True, "migrations_verified": True,
              "post_validation_inventory_hash": post_hash, **app_report}
    backup.atomic_json(target / "restore-report.json", report)
    return report


def switch_config(env_file: Path, env: dict[str, str], database: str, ledger: Path) -> None:
    from evowiki_setup import render, write_atomic

    updates = {"EVOWIKI_FORGET_LEDGER": str(ledger)}
    for key in ("EVOWIKI_DATABASE_URL", "EVOWIKI_ADMIN_DATABASE_URL"):
        url = env.get(key) or env["EVOWIKI_DATABASE_URL"]
        parsed = urlsplit(url)
        if parsed.scheme not in {"postgresql", "postgres"}:
            raise backup.BackupFailed("restore configuration requires a postgresql:// database URL")
        updates[key] = urlunsplit(parsed._replace(path="/" + quote(database, safe="")))
    write_atomic(env_file, render(env_file.read_bytes(), updates))


def require_stopped(env: dict[str, str]) -> None:
    service = conninfo_to_dict(env["EVOWIKI_DATABASE_URL"])
    admin = env.get("EVOWIKI_ADMIN_DATABASE_URL") or env["EVOWIKI_DATABASE_URL"]
    with psycopg.connect(make_conninfo(admin, dbname="postgres"), connect_timeout=10) as conn:
        busy = conn.execute("select count(*) from pg_stat_activity where datname=%s and usename=%s"
                            " and pid <> pg_backend_pid()",
                            (service["dbname"], service.get("user", "evowiki_app"))).fetchone()[0]
    if busy:
        raise backup.BackupFailed("stop this instance with evowiki down before restoring; application connections remain")


def main(argv: list[str] | None = None) -> int:
    backup.cleanup_stale_pg_temp()
    parser = backup_parser(ROOT)
    args = parser.parse_args(argv)
    env = {}
    try:
        env = read_env_file(args.env)
        print(database_summary(env), file=sys.stderr)
        if env.get("EVOWIKI_FORGET_LEDGER") and not Path(env["EVOWIKI_FORGET_LEDGER"]).is_absolute():
            env["EVOWIKI_FORGET_LEDGER"] = str(args.env.resolve().parent / env["EVOWIKI_FORGET_LEDGER"])
        if args.command != "list" and (args.command != "restore" or args.confirm) and not env.get("EVOWIKI_PG_DUMP"):
            tool = os.environ.get("EVOWIKI_PG_DUMP") or shutil.which("pg_dump")
            if tool is None:
                from evowiki_ctl import pg_dump_path
                tool = str(pg_dump_path())
            env["EVOWIKI_PG_DUMP"] = tool
        if args.command in {"backup", "list"}:
            if args.command == "backup":
                backup.validate_database_targets(
                    env.get("EVOWIKI_DATABASE_URL", ""), env.get("EVOWIKI_ADMIN_DATABASE_URL")
                )
            cfg = backup.BackupConfig.from_env(env, args.env, strict_targets=(args.command == "backup"))
            if args.command == "backup":
                if cfg is None:
                    raise backup.BackupFailed("backups are disabled; set EVOWIKI_BACKUP_DIR in .env")
                backup.run_once(cfg, datetime.now(UTC), force=True)
            report = backup.status(cfg)
        else:
            if args.command == "restore" and not args.confirm:
                raise backup.BackupFailed("restore requires --confirm to switch configuration after successful verification")
            if args.command == "restore":
                from evowiki_run import lifecycle_lock
                with lifecycle_lock(args.env.resolve().parent):
                    require_stopped(env)
                    report = restore_backup(env, args.backup.resolve(), args.database, args.target_dir,
                                            latest_ledger=args.ledger)
                    report["switched"] = False
                    # Re-check right before switching .env so no connection snuck onto the old DB.
                    require_stopped(env)
                    report["previous_database"] = conninfo_to_dict(env["EVOWIKI_DATABASE_URL"])["dbname"]
                    switch_config(args.env, env, args.database, args.target_dir.resolve() / "forget-ledger.jsonl")
                    report["switched"] = True
            else:
                report = restore_backup(env, args.backup.resolve(), args.database, args.target_dir,
                                        latest_ledger=args.ledger)
                report["switched"] = False
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError, LookupError, TypeError, psycopg.Error) as exc:
        # Preserve tool exit codes without exposing connection credentials.
        message = str(exc) if not isinstance(exc, LookupError) else f"missing setting: {exc}"
        for key in ("EVOWIKI_DATABASE_URL", "EVOWIKI_ADMIN_DATABASE_URL"):
            if env.get(key):
                message = backup.scrub(message, env[key])
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False), file=sys.stderr)
        return exc.returncode if isinstance(exc, backup.BackupFailed) else 1
    finally:
        backup.cleanup_stale_pg_temp()


if __name__ == "__main__":
    raise SystemExit(main())
