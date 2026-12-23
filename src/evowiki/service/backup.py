"""Daily custom-format PostgreSQL backup plus external forget ledger and snapshot manifest.

Completed files remain authoritative; instance-local control state records destination failures
without making the service unavailable. An OS lock fences automatic/manual backups. Production restore is
implemented in scripts/evowiki_backup.py and always uses a new database.
"""

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

import psycopg
from dotenv import dotenv_values
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from evowiki.file_lock import file_lock

log = logging.getLogger(__name__)

DEFAULT_DIR = ".evowiki-run/backups"
KEEP = 14
EVERY_S = 24 * 3600
FRESH_S = 20 * 3600
LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1"}


@dataclass(frozen=True)
class BackupConfig:
    url: str                        # a role that may read every table (EVOWIKI_ADMIN_DATABASE_URL, else the service's)
    dbname: str
    folder: Path
    state_file: Path                # instance-local control state, independent of the backup destination
    keep: int = KEEP
    every_s: float = EVERY_S
    ledger: Path | None = None
    snapshot: str | None = None
    pg_dump: str | None = None
    instance_id: str | None = None

    @property
    def target_id(self) -> str:
        return _target_identity(self.url)

    @property
    def owner_tag(self) -> str:
        return (self.instance_id or self.target_id)[:8]

    @staticmethod
    def from_env(env: Mapping[str, str], env_file: Path | None = None, *,
                 strict_targets: bool = False) -> "BackupConfig | None":
        """None: off (EVOWIKI_BACKUP_DIR=off), no database url, or not the real database (`real_database`)."""
        resolved_env_file = env_file if env_file is not None else repo_env_file(env)
        if resolved_env_file is not None:
            root = resolved_env_file.resolve().parent
        elif env.get("EVOWIKI_INSTANCE_ROOT"):
            root = Path(env["EVOWIKI_INSTANCE_ROOT"]).resolve()
        else:
            root = Path(__file__).resolve().parents[3]
        where = env.get("EVOWIKI_BACKUP_DIR", str(root / DEFAULT_DIR))
        service_url = env.get("EVOWIKI_DATABASE_URL", "")
        admin = env.get("EVOWIKI_ADMIN_DATABASE_URL")
        if admin and service_url and not same_database_target(admin, service_url):
            if strict_targets:
                raise BackupFailed(
                    "EVOWIKI_ADMIN_DATABASE_URL and EVOWIKI_DATABASE_URL point to different databases "
                    "(host, port, and dbname must match)"
                )
            return None
        url = admin if admin and same_database_target(admin, service_url) else service_url
        if where.lower() == "off" or not url or not real_database(service_url, resolved_env_file, env):
            return None
        from evowiki.memory.tombstone import ledger_path
        ledger = ledger_path(env)
        if not ledger.is_absolute():
            ledger = root / ledger
        folder = Path(where)
        if not folder.is_absolute():
            folder = root / folder
        identity = _target_identity(url)
        keep = int(env.get("EVOWIKI_BACKUP_KEEP", str(KEEP)))
        if not 1 <= keep <= 365:
            raise ValueError("EVOWIKI_BACKUP_KEEP must be between 1 and 365")
        state_file = root / ".evowiki-run" / "backup-state" / f"{identity}.json"
        inst_id = _read_instance_id(root)
        return BackupConfig(url, conninfo_to_dict(url).get("dbname") or "", folder, state_file,
                            keep=keep, ledger=ledger, pg_dump=env.get("EVOWIKI_PG_DUMP"),
                            instance_id=inst_id)


def _where(url: str) -> tuple[str, str, str]:
    d = conninfo_to_dict(url)
    host = d.get("host") or ""
    return "local" if host in LOCAL_HOSTS else host, str(d.get("port") or "5432"), d.get("dbname") or ""


def _target_identity(url: str) -> str:
    return hashlib.sha256(json.dumps(_where(url)).encode()).hexdigest()[:16]


def _read_instance_id(root: Path) -> str | None:
    try:
        text = (root / ".evowiki-run" / "instance-id").read_text(encoding="utf-8").strip()
        return text or None
    except OSError:
        return None


def same_database_target(url_a: str, url_b: str) -> bool:
    """Whether two connection strings target the exact same database (host, port, dbname).
    Different roles/passwords are allowed."""
    if not url_a or not url_b:
        return False
    where_a, where_b = _where(url_a), _where(url_b)
    return where_a == where_b and where_a[2] != ""


def validate_database_targets(service_url: str, admin_url: str | None) -> None:
    if admin_url and service_url and not same_database_target(service_url, admin_url):
        raise BackupFailed(
            "EVOWIKI_ADMIN_DATABASE_URL and EVOWIKI_DATABASE_URL point to different databases "
            "(host, port, and dbname must match)"
        )


def repo_env_file(env: Mapping[str, str] | None = None) -> Path | None:
    """The `.env` of the repository this code runs from (respects EVOWIKI_INSTANCE_ROOT for sibling live worktrees)."""
    source = os.environ if env is None else env
    if instance_root := source.get("EVOWIKI_INSTANCE_ROOT"):
        candidate = Path(instance_root) / ".env"
        return candidate if candidate.is_file() else None
    for d in Path(__file__).resolve().parents:
        if (d / ".env").is_file():
            return d / ".env"
    return None


def real_database(url: str, env_file: Path | None = None, env: Mapping[str, str] | None = None) -> bool:
    """Whether `url` is the database the repository's `.env` names in EVOWIKI_DATABASE_URL (same kind of host, port and
    name). The one rule for which database is worth a backup."""
    env_file = env_file if env_file is not None else repo_env_file(env)
    if not url or env_file is None or not env_file.is_file():
        return False
    real = dotenv_values(env_file, interpolate=False, encoding="utf-8-sig").get("EVOWIKI_DATABASE_URL")
    return bool(real) and same_database_target(real, url)


def scrub(text: str, url: str) -> str:
    """`text` without the password of `url` (a message is logged and shown)."""
    options = conninfo_to_dict(url)
    for key in ("password", "sslpassword", "oauth_client_secret", "scram_client_key", "scram_server_key"):
        if value := options.get(key):
            text = text.replace(value, "***")
    return text


def pg_dump_path(env: Mapping[str, str] | None = None, env_file: Path | None = None) -> str:
    """pg_dump, found without importing anything from the test-only Postgres package: EVOWIKI_PG_DUMP (a path), else the one
    on PATH, else the stable copy of the Postgres binaries next to the repository's `.env` (<main checkout>/.pg18/bin, where
    scripts/install_pg_service.ps1 puts them). BackupFailed when there is none."""
    env = os.environ if env is None else env
    exe = "pg_dump.exe" if sys.platform == "win32" else "pg_dump"
    if env.get("EVOWIKI_PG_DUMP"):
        return env["EVOWIKI_PG_DUMP"]
    if found := shutil.which("pg_dump"):
        return found
    env_file = env_file if env_file is not None else repo_env_file(env)
    stable = None if env_file is None else env_file.parent / ".pg18" / "bin" / exe
    if stable is not None and stable.is_file():
        return str(stable)
    raise BackupFailed("pg_dump not found: put it on PATH, or set EVOWIKI_PG_DUMP to its full path")


class BackupFailed(RuntimeError):
    def __init__(self, message: str = "", *, returncode: int = 1):
        super().__init__(message)
        self.returncode = returncode


class BackupBusy(BackupFailed):
    """Another process owns the backup lock; no backup attempt has failed."""


_VERIFY_CACHE: dict[tuple[str, int, int, int, int, int | None, int | None], tuple[bool, str | None]] = {}
_VERIFY_CACHE_MAX = 512


@dataclass(frozen=True)
class _BackupScan:
    valid: list[Path]
    corrupted: list[tuple[Path, str]]
    legacy: list[Path]
    foreign: list[Path]


def _manifest_owner_kind(cfg: BackupConfig, manifest: dict) -> str:
    """'mine' | 'foreign' | 'legacy'."""
    target = manifest.get("target")
    if not isinstance(target, dict) or not target.get("target_id"):
        return "legacy"
    if target.get("target_id") != cfg.target_id:
        return "foreign"
    if cfg.instance_id and target.get("instance_id") and target.get("instance_id") != cfg.instance_id:
        return "foreign"
    return "mine"


def _verify_owned_backup(
    path: Path,
    manifest: dict,
    manifest_stat: os.stat_result,
    saved_verified: Mapping[str, dict] | None,
) -> tuple[bool, str | None]:
    """Verify an owned backup bundle without re-hashing intact dumps on every UI refresh."""
    try:
        st = path.stat()
        with path.open("rb") as f:
            header = f.read(5)
    except OSError as exc:
        return False, f"cannot read backup {path.name}: {exc}"
    if header != b"PGDMP":
        return False, f"backup {path.name} is corrupted (invalid PGDMP header)"
    files = manifest.get("files")
    if not isinstance(files, dict) or not isinstance(files.get(path.name), str):
        return False, f"backup {path.name} manifest is missing dump checksum"
    expected_hash = files[path.name]
    sizes = manifest.get("file_sizes")
    if isinstance(sizes, dict) and path.name in sizes and st.st_size != sizes[path.name]:
        return False, f"backup {path.name} is corrupted (size mismatch: expected {sizes[path.name]}, got {st.st_size})"

    ledger_path_sidecar = path.with_suffix(".ledger.jsonl")
    ledger_name = ledger_path_sidecar.name
    has_ledger_entry = ledger_name in files
    ledger_stat: os.stat_result | None = None
    if has_ledger_entry:
        if not ledger_path_sidecar.is_file():
            return False, f"backup {path.name} is missing its forget ledger"
        try:
            ledger_stat = ledger_path_sidecar.stat()
        except OSError as exc:
            return False, f"cannot read backup ledger {ledger_name}: {exc}"
        if isinstance(sizes, dict) and ledger_name in sizes and ledger_stat.st_size != sizes[ledger_name]:
            return False, f"backup {path.name} forget ledger is corrupted (size mismatch)"

    # Fast path 1: persisted verification state written at backup completion (O(1) stat match).
    if isinstance(saved_verified, Mapping):
        rec = saved_verified.get(path.name)
        if (isinstance(rec, Mapping)
                and rec.get("size") == st.st_size
                and rec.get("mtime_ns") == st.st_mtime_ns
                and rec.get("sha256") == expected_hash):
            ledger_ok = True
            if has_ledger_entry:
                lrec = rec.get("ledger")
                ledger_ok = (isinstance(lrec, Mapping)
                             and ledger_stat is not None
                             and lrec.get("size") == ledger_stat.st_size
                             and lrec.get("mtime_ns") == ledger_stat.st_mtime_ns
                             and lrec.get("sha256") == files[ledger_name])
            if ledger_ok:
                return bool(rec.get("ok", True)), rec.get("reason")

    # Fast path 2: in-process verification cache keyed by (path, size, mtime_ns).
    cache_key = (
        str(path.resolve()),
        st.st_size,
        st.st_mtime_ns,
        manifest_stat.st_size,
        manifest_stat.st_mtime_ns,
        ledger_stat.st_size if ledger_stat is not None else None,
        ledger_stat.st_mtime_ns if ledger_stat is not None else None,
    )
    cached = _VERIFY_CACHE.get(cache_key)
    if cached is not None:
        return cached

    # Slow path: hash ONCE when stat changed or no cached verification exists.
    try:
        if file_hash(path) != expected_hash:
            result: tuple[bool, str | None] = (False, f"backup {path.name} is corrupted (checksum mismatch)")
        elif has_ledger_entry and file_hash(ledger_path_sidecar) != files[ledger_name]:
            result = (False, f"backup {path.name} forget ledger is corrupted (checksum mismatch)")
        else:
            result = (True, None)
    except OSError as exc:
        result = (False, f"cannot verify backup {path.name}: {exc}")
    if len(_VERIFY_CACHE) >= _VERIFY_CACHE_MAX:
        _VERIFY_CACHE.clear()
    _VERIFY_CACHE[cache_key] = result
    return result


def _scan_backups(cfg: BackupConfig, saved_verified: Mapping[str, dict] | None = None) -> _BackupScan:
    valid: list[Path] = []
    corrupted: list[tuple[Path, str]] = []
    legacy: list[Path] = []
    foreign: list[Path] = []
    now = datetime.now(UTC)
    candidates: list[tuple[datetime, Path]] = []
    for p in cfg.folder.glob(f"{cfg.dbname}-*.dump"):
        try:
            taken = _taken(p, now)
        except (ValueError, OSError):
            continue
        candidates.append((taken, p))
    candidates.sort(key=lambda item: (item[0], item[1].name))
    for _, p in candidates:
        manifest_path = p.with_suffix(".manifest.json")
        if not manifest_path.is_file():
            legacy.append(p)
            continue
        try:
            manifest_stat = manifest_path.stat()
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            legacy.append(p)
            continue
        if not isinstance(manifest, dict):
            legacy.append(p)
            continue
        kind = _manifest_owner_kind(cfg, manifest)
        if kind == "foreign":
            foreign.append(p)
        elif kind == "legacy":
            legacy.append(p)
        else:
            ok, reason = _verify_owned_backup(p, manifest, manifest_stat, saved_verified)
            if ok:
                valid.append(p)
            else:
                corrupted.append((p, reason or f"backup {p.name} is corrupted"))
    return _BackupScan(valid=valid, corrupted=corrupted, legacy=legacy, foreign=foreign)


def _mine(cfg: BackupConfig, saved_verified: Mapping[str, dict] | None = None) -> list[Path]:
    return _scan_backups(cfg, saved_verified).valid


def _in_written_order(files: list[Path], saved_verified: Mapping[str, dict], like: datetime) -> list[Path]:
    """`files` as they were written: the status file lists them in that order (`verified_files`), which a
    clock set back cannot change. One it does not know goes after the last file its name dates before it."""
    rank = {name: n for n, name in enumerate(saved_verified)}
    out = sorted((p for p in files if p.name in rank), key=lambda p: rank[p.name])
    for p in sorted((p for p in files if p.name not in rank), key=lambda p: (_taken(p, like), p.name)):
        at = max((n for n, q in enumerate(out, 1) if _taken(q, like) <= _taken(p, like)), default=0)
        out.insert(at, p)
    return out


def _latest_corrupted(scan: _BackupScan, saved_verified: Mapping[str, dict], like: datetime) -> tuple[Path, str] | None:
    """The damaged file when it is the newest one, else None."""
    newest = _in_written_order([*scan.valid, *(p for p, _ in scan.corrupted)], saved_verified, like)[-1:]
    return next(((p, why) for p, why in scan.corrupted if [p] == newest), None)


def atomic_json(path: Path, value: dict) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".part")
    part = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)


def _load_saved_verified(cfg: BackupConfig) -> dict[str, dict]:
    try:
        saved = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        verified = saved.get("verified_files")
        return dict(verified) if isinstance(verified, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _save_status(cfg: BackupConfig, state: dict) -> None:
    cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: state[k] for k in (
        "last_success_at", "last_success_file", "last_failure_at", "last_failure_reason")}
    if isinstance(state.get("verified_files"), dict):
        payload["verified_files"] = state["verified_files"]
    atomic_json(cfg.state_file, payload)


def _record_failure(cfg: BackupConfig, now: datetime, exc: Exception) -> None:
    state = status(cfg)
    reason = scrub(str(exc), cfg.url)
    state.update(last_failure_at=now.isoformat(), last_failure_reason=reason,
                 verified_files=_load_saved_verified(cfg))
    try:
        _save_status(cfg, state)
    except OSError as save_error:
        raise BackupFailed(f"{reason}; cannot save backup status: {scrub(str(save_error), cfg.url)}") from save_error


@contextmanager
def _backup_lock(cfg: BackupConfig):
    with file_lock(cfg.folder / f"{cfg.dbname}.lock", busy_error=BackupBusy):
        yield


def status(cfg: BackupConfig | None) -> dict:
    out = {"disabled": cfg is None, "running": False, "last_success_at": None,
           "last_success_file": None, "last_failure_at": None, "last_failure_reason": None,
           "warning": None, "files": [], "corrupted_files": [], "legacy_files": [],
           "legacy_notice": None}
    if cfg is None:
        out["warning"] = "backups are disabled for this database"
        return out
    state_error = None
    saved_verified: dict[str, dict] = {}
    try:
        saved = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        for kind, detail in (("success", "file"), ("failure", "reason")):
            at, text = f"last_{kind}_at", f"last_{kind}_{detail}"
            if isinstance(saved.get(at), str) and isinstance(saved.get(text), str):
                when = datetime.fromisoformat(saved[at])
                if when.tzinfo is None:            # written before the times carried a zone
                    when = when.replace(tzinfo=UTC)
                out.update({at: when.isoformat(), text: saved[text]})
        if isinstance(saved.get("verified_files"), dict):
            saved_verified = saved["verified_files"]
    except FileNotFoundError as exc:
        if cfg.state_file.parent.exists() and not cfg.state_file.parent.is_dir():
            state_error = f"cannot read backup status: {scrub(str(exc), cfg.url)}"
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        state_error = f"cannot read backup status: {scrub(str(exc), cfg.url)}"
    target_error = None
    scan = _BackupScan([], [], [], [])
    try:
        if not cfg.folder.is_dir():
            target_error = f"backup destination is not a directory: {cfg.folder}"
        else:
            scan = _scan_backups(cfg, saved_verified)
    except OSError as exc:
        target_error = scrub(str(exc), cfg.url)
    now = datetime.now(UTC)
    files = _in_written_order(scan.valid, saved_verified, now)
    corrupted_paths = {str(p) for p, _ in scan.corrupted}
    out["files"] = [str(p) for p in files]
    out["corrupted_files"] = [str(p) for p, _ in scan.corrupted]
    out["legacy_files"] = [str(p) for p in scan.legacy]
    if scan.legacy:
        out["legacy_notice"] = (
            f"{len(scan.legacy)} legacy backup(s) with unknown instance ownership preserved read-only"
        )
    if out["last_success_file"] in corrupted_paths or (
            target_error is None and out["last_success_file"] and not Path(out["last_success_file"]).is_file()):
        out.update(last_success_at=None, last_success_file=None)
    if files and out["last_success_file"] != str(files[-1]):
        out.update(last_success_at=_taken(files[-1], now).isoformat(), last_success_file=str(files[-1]))
    latest_corrupted = _latest_corrupted(scan, saved_verified, now)
    if latest_corrupted is not None:
        out["warning"] = f"latest backup is corrupted: {latest_corrupted[1]}; run backup again"
    elif files:
        if cfg.ledger is not None and not _bundle_present(files[-1]):
            out["warning"] = "latest dump is missing its forget ledger or manifest; run backup again"
        elif cfg.ledger is not None and not _current_schema_bundle(files[-1]):
            out["warning"] = "latest backup predates the current schema; run backup again"
    try:
        with file_lock(cfg.state_file.with_suffix(".lock"), busy_error=BackupBusy):
            pass
    except BackupBusy:
        out["running"] = True
    except OSError as exc:
        state_error = f"cannot access backup status lock: {scrub(str(exc), cfg.url)}"
    if cfg.folder.exists():
        try:
            with _backup_lock(cfg):
                pass
        except BackupBusy:
            out["running"] = True
        except OSError as exc:
            target_error = scrub(str(exc), cfg.url)
    if out["last_failure_at"]:
        out["warning"] = out["last_failure_reason"]
    if state_error or target_error:
        out["warning"] = state_error or target_error
    elif not files and out["warning"] is None:
        if out["legacy_notice"]:
            out["warning"] = f"no completed backup exists ({out['legacy_notice']})"
        else:
            out["warning"] = "no completed backup exists"
    return out


def file_hash(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _bundle_present(path: Path) -> bool:
    return path.with_suffix(".ledger.jsonl").is_file() and path.with_suffix(".manifest.json").is_file()


def _current_schema_bundle(path: Path) -> bool:
    from evowiki.store.migrate import MIGRATIONS_DIR
    if not _bundle_present(path):
        return False
    try:
        manifest = json.loads(path.with_suffix(".manifest.json").read_text(encoding="utf-8"))
        applied = manifest.get("migrations")
        return bool(applied) and applied == sorted(p.stem for p in MIGRATIONS_DIR.glob("*.sql"))
    except (OSError, ValueError, AttributeError):
        return False


def inventory(conn) -> dict:
    """Per table: its row count and an order-independent content fingerprint (the sum of each
    row's 64-bit hash), computed in the server without sorting or sending the rows. A restore
    compares it with the manifest's."""
    conn.execute("set local timezone to 'UTC'")
    conn.execute("set local datestyle to 'ISO, YMD'")
    conn.execute("set local intervalstyle to 'postgres'")
    conn.execute("set local bytea_output to 'hex'")
    conn.execute("set local extra_float_digits to 3")
    tables = [r[0] for r in conn.execute(
        "select tablename from pg_tables where schemaname='public' order by 1")]
    out = {}
    for table in tables:
        count, total = conn.execute(psycopg.sql.SQL(
            "select count(*), coalesce(sum(('x' || left(md5(row_to_json(t)::text), 16))::bit(64)::bigint::numeric), 0)::text "
            "from public.{} t").format(psycopg.sql.Identifier(table))).fetchone()
        out[table] = {"rows": count, "fingerprint": total}
    return out


def backup_before_migration(env: Mapping[str, str], env_file: Path, folder: Path) -> Path:
    validate_database_targets(env.get("EVOWIKI_DATABASE_URL", ""), env.get("EVOWIKI_ADMIN_DATABASE_URL"))
    cfg = BackupConfig.from_env({**env, "EVOWIKI_BACKUP_DIR": str(folder)}, env_file, strict_targets=True)
    if cfg is None:
        raise BackupFailed("migration backup requires the database configured in .env")
    made = run_once(cfg, datetime.now(UTC), force=True)
    assert made is not None
    return made


def _taken(p: Path, like: datetime) -> datetime:
    """When a dump was taken: the time in its name, read in `like`'s time zone."""
    stamp = p.stem.rsplit("-", 2)[-2:]
    return datetime.strptime("-".join(stamp), "%Y%m%d-%H%M%S").replace(tzinfo=like.tzinfo)


def run_once(cfg: BackupConfig, now: datetime,
             dump: Callable[[BackupConfig, Path], None] | None = None, *, force: bool = False) -> Path | None:
    """One round: a dump unless the latest is younger than FRESH_S, then the oldest beyond `cfg.keep` removed.
    Returns the new file (None: not needed). Raises BackupFailed."""
    now = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    try:
        # Serialize the entire attempt and its result, including destination setup failures.
        # Keep the destination lock too: another instance can share that destination.
        with file_lock(cfg.state_file.with_suffix(".lock"), busy_error=BackupBusy):
            try:
                with _backup_lock(cfg):
                    return _run_once(cfg, now, dump, force=force)
            except BackupBusy:
                raise
            except Exception as exc:
                _record_failure(cfg, now, exc)
                raise BackupFailed(scrub(str(exc), cfg.url), returncode=getattr(exc, "returncode", 1)) from exc
    except BackupBusy:
        raise
    except OSError as exc:
        raise BackupFailed(f"cannot lock backup status: {scrub(str(exc), cfg.url)}") from exc


def _run_once(cfg, now, dump, *, force):
    saved_verified = _load_saved_verified(cfg)
    scan = _scan_backups(cfg, saved_verified)
    have = _in_written_order(scan.valid, saved_verified, now)
    latest_corrupted = _latest_corrupted(scan, saved_verified, now) is not None
    # a file dated after now (the clock was set back) is no reason to skip: only past ones are fresh
    past = [p for p in have if _taken(p, now) <= now]
    if (not force and not latest_corrupted and past and (cfg.ledger is None or _current_schema_bundle(past[-1]))
            and (now - _taken(past[-1], now)).total_seconds() < FRESH_S):
        cur = status(cfg)
        cur["verified_files"] = saved_verified
        _save_status(cfg, cur)
        return None
    target = cfg.folder / f"{cfg.dbname}-{now:%Y%m%d-%H%M%S}.dump"
    if target.exists():
        # If another instance owns that timestamp in a shared folder, disambiguate with owner_tag.
        manifest_path = target.with_suffix(".manifest.json")
        same_owner = True
        if manifest_path.is_file():
            try:
                existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                same_owner = isinstance(existing_manifest, dict) and _manifest_owner_kind(cfg, existing_manifest) == "mine"
            except (OSError, ValueError):
                same_owner = False
        else:
            same_owner = False
        if same_owner:
            raise BackupFailed("a backup with this timestamp already exists; retry in one second")
        target = cfg.folder / f"{cfg.dbname}-{cfg.owner_tag}-{now:%Y%m%d-%H%M%S}.dump"
        if target.exists():
            raise BackupFailed("a backup with this timestamp already exists; retry in one second")
    part = target.with_suffix(".part")
    state = status(cfg)
    sidecars = []
    db_tombstone_payloads: list[dict] = []
    try:
        host, port, _ = _where(cfg.url)
        target_meta = {"target_id": cfg.target_id, "host": host, "port": port, "database": cfg.dbname}
        if cfg.instance_id:
            target_meta["instance_id"] = cfg.instance_id
        manifest = {"format": 1, "created_at": now.isoformat(), "database": cfg.dbname,
                    "target": target_meta,
                    "application_version": version("evowiki"), "commit": os.environ.get("EVOWIKI_COMMIT", ""),
                    "files": {}, "file_sizes": {}, "migrations": [], "inventory": {}}
        if dump is None:
            with psycopg.connect(cfg.url, connect_timeout=10) as conn:
                conn.execute("set transaction isolation level repeatable read read only")
                snapshot = conn.execute("select pg_export_snapshot()").fetchone()[0]
                _pg_dump(replace(cfg, snapshot=snapshot), part)
                manifest["inventory"] = inventory(conn)
                if conn.execute("select to_regclass('public.schema_migrations')").fetchone()[0] is not None:
                    manifest["migrations"] = [r[0] for r in conn.execute("select id from schema_migrations order by id")]
                manifest["owner"] = conn.info.user
                manifest["postgres_version"] = conn.info.server_version
                if conn.execute("select to_regclass('public.forget_tombstone')").fetchone()[0] is not None:
                    db_tombstone_payloads = [
                        r[0] for r in conn.execute(
                            "select payload from forget_tombstone order by created_at, "
                            "case status when 'requested' then 0 when 'committed' then 1 else 2 end, id"
                        ).fetchall()
                    ]
                if cfg.ledger is not None:
                    if db_tombstone_payloads:
                        from evowiki.memory.tombstone import write_external_ledger_atomic
                        with file_lock(cfg.ledger.with_name(cfg.ledger.name + ".lock"), wait=True):
                            write_external_ledger_atomic(cfg.ledger, db_tombstone_payloads, authority="postgres")
                    elif not cfg.ledger.exists():
                        if manifest["inventory"].get("forget_request", {}).get("rows", 0):
                            raise BackupFailed("forget ledger is missing despite existing forget requests")
                        cfg.ledger.parent.mkdir(parents=True, exist_ok=True)
                        with cfg.ledger.open("x", encoding="utf-8"):
                            pass
        else:
            dump(cfg, part)
        with part.open("rb") as f:
            if f.read(5) != b"PGDMP":
                raise BackupFailed("pg_dump did not produce a custom-format backup")
        ledger_bundle_path: Path | None = None
        if cfg.ledger is not None:
            from evowiki.memory.tombstone import Ledger
            if not cfg.ledger.exists():
                raise BackupFailed("forget ledger is missing; cannot guarantee forgotten content stays deleted")
            ledger = target.with_suffix(".ledger.jsonl")
            # Parse a stable copy: a concurrent append cannot leave a half JSON line unnoticed.
            ledger_part = ledger.with_suffix(".part")
            if db_tombstone_payloads:
                from evowiki.memory.tombstone import _canonical_payload
                lines = "".join(
                    json.dumps(_canonical_payload(p), sort_keys=True, ensure_ascii=False) + "\n"
                    for p in db_tombstone_payloads
                )
                ledger_part.write_text(lines, encoding="utf-8")
            else:
                shutil.copyfile(cfg.ledger, ledger_part)
            bundled_rows = Ledger(ledger_part).rows(strict=True)
            ledger_part.replace(ledger)
            sidecars.append(ledger)
            ledger_bundle_path = ledger
            manifest["files"][ledger.name] = file_hash(ledger)
            manifest["file_sizes"][ledger.name] = ledger.stat().st_size
            manifest["forget_ledger"] = {
                "row_count": len(bundled_rows),
                "authority": "postgres" if db_tombstone_payloads else "file",
            }
        dump_hash = file_hash(part)
        dump_size = part.stat().st_size
        manifest["files"][target.name] = dump_hash
        manifest["file_sizes"][target.name] = dump_size
        manifest_path = target.with_suffix(".manifest.json")
        atomic_json(manifest_path, manifest)
        sidecars.append(manifest_path)
        part.replace(target)
        target_stat = target.stat()
        verified_entry: dict = {
            "size": target_stat.st_size,
            "mtime_ns": target_stat.st_mtime_ns,
            "sha256": dump_hash,
            "ok": True,
        }
        if ledger_bundle_path is not None:
            lstat = ledger_bundle_path.stat()
            verified_entry["ledger"] = {
                "size": lstat.st_size,
                "mtime_ns": lstat.st_mtime_ns,
                "sha256": manifest["files"][ledger_bundle_path.name],
            }
        verified_files = dict(saved_verified)
        verified_files[target.name] = verified_entry
        valid_after = _in_written_order(_scan_backups(cfg, verified_files).valid, verified_files, now)
        others = [p for p in valid_after if p != target]
        for old in others[:max(0, len(valid_after) - cfg.keep)]:
            try:
                for p in (old, old.with_suffix(".ledger.jsonl"), old.with_suffix(".manifest.json")):
                    p.unlink(missing_ok=True)
            except OSError as exc:            # held by another program: the new backup is good, the next round tries again
                log.warning("cannot remove the old backup %s: %s", old.name, exc)
        verified_files = {p.name: verified_files.get(p.name, {}) for p in valid_after if p.exists()}
        state.update(last_success_at=now.isoformat(), last_success_file=str(target),
                     last_failure_at=None, last_failure_reason=None,
                     verified_files=verified_files)
        _save_status(cfg, state)
    except Exception as exc:
        part.unlink(missing_ok=True)
        target.with_suffix(".ledger.part").unlink(missing_ok=True)
        if not target.exists():
            for p in sidecars:
                p.unlink(missing_ok=True)
        raise BackupFailed(scrub(str(exc), cfg.url), returncode=getattr(exc, "returncode", 1)) from exc
    return target


PG_TEMP_PREFIX = "evowiki-pg-"
PG_TEMP_STALE_S = 3600      # older than any tool run; younger ones may belong to a running backup


def cleanup_stale_pg_temp(root: Path | None = None, *, min_age_s: float = PG_TEMP_STALE_S) -> list[Path]:
    """Remove lingering `<tempdir>/evowiki-pg-*` folders (a crashed tool run can leave its service file
    behind). Only folders older than `min_age_s` go: a younger one may belong to a running backup.
    Returns what was removed; never raises."""
    root = Path(root or tempfile.gettempdir())
    removed = []
    now = time.time()
    try:
        candidates = list(root.glob(PG_TEMP_PREFIX + "*"))
    except OSError:
        return removed
    for folder in candidates:
        try:
            if folder.is_symlink() or folder.is_junction() or not folder.is_dir() or now - folder.stat().st_mtime < min_age_s:
                continue
        except OSError:
            continue
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            removed.append(folder)
    return removed


def tool_dbname(connection: str) -> str:
    """Only non-secret libpq parameters may appear in process arguments."""
    options = conninfo_to_dict(connection)
    options.pop("password", None)
    if any(key in options for key in ("sslpassword", "oauth_client_secret", "scram_client_key", "scram_server_key")):
        raise BackupFailed("libpq secret has no safe command-line environment binding")
    return make_conninfo(**options)


@contextmanager
def pg_tool_connection(url: str):
    """Resolve named services and pass the password only to the child."""
    options = conninfo_to_dict(url)
    if "service" in options:
        # libpq owns service lookup and precedence (user/system files, environment, LDAP).
        # Resolve through the same live connection the operation already requires.
        with psycopg.connect(url) as conn:
            options = {option.keyword.decode(): option.val.decode()
                       for option in conn.pgconn.info if option.val is not None and option.keyword != b"service"}
    if any("\n" in v or "\r" in v for v in options.values()):
        raise BackupFailed("connection parameters cannot contain newlines")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    if "password" in options:
        env["PGPASSWORD"] = options["password"]
    cleanup_stale_pg_temp()
    try:
        yield env, make_conninfo(**options)
    finally:
        cleanup_stale_pg_temp()


def _pg_dump(cfg: BackupConfig, out: Path) -> None:
    """pg_dump -Fc, preserving libpq settings without secrets in argv."""
    connection = cfg.url
    try:
        with pg_tool_connection(cfg.url) as (env, connection):
            r = subprocess.run([cfg.pg_dump or pg_dump_path(), "-Fc", *(["--snapshot", cfg.snapshot] if cfg.snapshot else []),
                                "--dbname", tool_dbname(connection), "-f", str(out)], env=env,
                               capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    except OSError as e:
        raise BackupFailed(scrub(str(e), connection)) from e
    if r.returncode != 0:
        raise BackupFailed(scrub(r.stderr.strip() or f"pg_dump exited with {r.returncode}", connection),
                           returncode=r.returncode)


def start_background(cfg: BackupConfig, clock: Callable[[], datetime]) -> tuple[threading.Thread, threading.Event]:
    """The first round now, then one every `cfg.every_s`; set the event to stop."""
    cleanup_stale_pg_temp()
    stop = threading.Event()

    def loop() -> None:
        while True:
            try:
                made = run_once(cfg, clock())
                if made is not None:
                    log.info("database backup written: %s (%.1f MB)", made, made.stat().st_size / 1e6)
            except BackupBusy:
                log.info("database backup is already running")
            except (BackupFailed, OSError) as e:
                log.error("database backup FAILED, the service goes on without it: %s", e)
            if stop.wait(cfg.every_s):
                return

    t = threading.Thread(target=loop, name="db-backup", daemon=True)
    t.start()
    return t, stop
