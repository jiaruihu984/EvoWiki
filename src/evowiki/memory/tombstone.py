"""Transactional forget ledger, legacy JSONL import and startup reconciliation.

`reconcile` runs before the service answers the assistant: every ledger request is brought back
into the database and run, committed ones are checked again (a restored backup brings deleted
rows back; a clean database makes that a no-op). A request that fails stays open in the
database, where `forget.hidden_of` hides what it reaches, and is retried in the background. A
request that cannot be put back, or a committed one whose rows are still stored, is listed in
`ReconcileReport.left` and tried again every hour: what is left of one deletion never closes the
Wiki or the assistant (user). They stay closed (503) only while the records themselves
cannot be read (the database or the ledger fails). File-mode reads tolerate torn lines.
PG import is strict and leaves the original file intact on failure."""

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from evowiki.file_lock import file_lock
from evowiki.memory.forget import ForgetService, forget_materials, residue
from evowiki.store.db import fetch_all, fetch_one

FORGET_LEDGER_ENV = "EVOWIKI_FORGET_LEDGER"
INSTANCE_ROOT_ENV = "EVOWIKI_INSTANCE_ROOT"
DEFAULT_LEDGER = Path(__file__).resolve().parents[3] / ".evowiki-run" / "forget-ledger.jsonl"
RETRY_SECONDS = 60.0
LEFT_RETRY_SECONDS = 3600.0      # each try may make a new request: not every minute
CLOSED_DETAIL = "正在核对删除记录"

log = logging.getLogger(__name__)


class LedgerError(RuntimeError):
    """The ledger file cannot be written, or (strict read) a line of it cannot be read."""


class ReconcileError(RuntimeError):
    pass


@dataclass(frozen=True)
class LedgerRow:
    request_id: str
    user_id: str
    session_id: str | None
    item_id: str | None
    state: str                                   # requested | committed | superseded
    at: str
    revoke_rule_ids: tuple[str, ...] = ()
    revoke_fact_keys: tuple[str, ...] = ()
    delete_source_ids: tuple[str, ...] = ()
    replaces: str | None = None
    chosen: bool = False                         # the choices are complete: they replace earlier ones


def ledger_path(env: Any = os.environ) -> Path:
    configured = env.get(FORGET_LEDGER_ENV)
    root = env.get(INSTANCE_ROOT_ENV)
    if configured:
        path = Path(configured)
        if not path.is_absolute() and root:
            return Path(root) / path
        return path
    if root:
        return Path(root) / ".evowiki-run" / "forget-ledger.jsonl"
    return DEFAULT_LEDGER


def ledger_meta_path(path: Path) -> Path:
    return path.with_name(path.name + ".meta.json")


def _canonical_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and keep only forget metadata (never forgotten raw body text)."""
    decoded = Ledger._decode(row)
    out: dict[str, Any] = {
        "request_id": decoded.request_id,
        "user_id": decoded.user_id,
        "session_id": decoded.session_id,
        "item_id": decoded.item_id,
        "state": decoded.state,
        "at": decoded.at,
    }
    if decoded.revoke_rule_ids:
        out["revoke_rule_ids"] = list(decoded.revoke_rule_ids)
    if decoded.revoke_fact_keys:
        out["revoke_fact_keys"] = list(decoded.revoke_fact_keys)
    if decoded.delete_source_ids:
        out["delete_source_ids"] = list(decoded.delete_source_ids)
    if decoded.replaces is not None:
        out["replaces"] = decoded.replaces
    if decoded.chosen:
        out["chosen"] = True
    return out


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".part")
    part = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)


def write_external_ledger_atomic(
    path: Path,
    payloads: Sequence[Mapping[str, Any]],
    *,
    authority: str = "postgres",
) -> dict[str, Any]:
    """Atomically write an externally durable JSONL copy plus continuity metadata."""
    canonical_rows = [_canonical_payload(p) for p in payloads]
    text = "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in canonical_rows)
    raw = text.encode("utf-8")
    _atomic_write_bytes(path, raw)
    digest = hashlib.sha256(raw).hexdigest()
    last = canonical_rows[-1] if canonical_rows else None
    meta = {
        "format": 1,
        "authority": authority,
        "exported_at": datetime.now(UTC).isoformat(),
        "row_count": len(canonical_rows),
        "last_row_id": (hashlib.sha256(json.dumps(last, sort_keys=True).encode()).hexdigest()
                        if last is not None else None),
        "last_row_at": last["at"] if last is not None else None,
        "ledger_sha256": digest,
        "complete": True,
    }
    meta_bytes = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(ledger_meta_path(path), meta_bytes)
    return meta


def validate_external_ledger(path: Path) -> tuple[list[LedgerRow], dict[str, Any] | None]:
    """Strictly validate an external ledger file and its companion continuity metadata (if present)."""
    if not path.is_file():
        raise LedgerError(f"forget ledger {path} is missing")
    rows = Ledger(path).rows(strict=True)
    meta_path = ledger_meta_path(path)
    if not meta_path.is_file():
        return rows, None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LedgerError(f"forget ledger metadata {meta_path} unreadable: {exc}") from exc
    if not isinstance(meta, dict) or meta.get("format") != 1:
        raise LedgerError(f"forget ledger metadata {meta_path} has unsupported format")
    if meta.get("complete") is not True or meta.get("pending_error"):
        raise LedgerError(f"forget ledger {path} external export is incomplete")
    with path.open("rb") as f:
        actual_sha = hashlib.file_digest(f, "sha256").hexdigest()
    if meta.get("ledger_sha256") != actual_sha:
        raise LedgerError(f"forget ledger {path} checksum does not match its metadata")
    if isinstance(meta.get("row_count"), int) and meta["row_count"] != len(rows):
        raise LedgerError(f"forget ledger {path} row count does not match its metadata")
    return rows, meta


class Ledger:
    def __init__(self, path: Path, pool=None):
        self.pool = pool
        self.transactional = pool is not None
        self._path = path
        self._meta_path = ledger_meta_path(path)
        self._lock = threading.Lock()
        self._lock_path = path.with_name(path.name + ".lock")
        self._export_pending = False
        self._export_error: str | None = None

        if self.transactional:
            migrated = path.with_name(path.name + ".migrated")
            import_source = (path if path.is_file() and path.stat().st_size
                             else migrated if not path.exists() and migrated.is_file() and migrated.stat().st_size
                             else None)
            if import_source is not None:
                with file_lock(self._lock_path, wait=True):
                    if import_source.is_file() and import_source.stat().st_size:
                        with (pool.connection() as conn, conn.transaction(),
                              import_source.open(encoding="utf-8") as stream):
                            existing = {
                                json.dumps(_canonical_payload(r["payload"]), sort_keys=True)
                                for r in fetch_all(conn, "select payload from forget_tombstone")
                            }
                            for n, line in enumerate(stream, 1):
                                if not line.strip():
                                    continue
                                try:
                                    canonical = _canonical_payload(json.loads(line))
                                except (ValueError, KeyError, TypeError) as exc:
                                    raise LedgerError(
                                        f"forget ledger {import_source} line {n} unreadable"
                                    ) from exc
                                sig = json.dumps(canonical, sort_keys=True)
                                if sig not in existing:
                                    self._insert(conn, canonical)
                                    existing.add(sig)
            # Keep the external durable copy in place (never rename it away) and export if DB has rows
            # or an external file already exists.
            with pool.connection() as conn:
                has_rows = fetch_one(conn, "select 1 as x from forget_tombstone limit 1") is not None
            if has_rows or path.is_file():
                self._try_export_external()

    @staticmethod
    def _insert(conn, row, prefix=""):
        # One id per transition; canonical payload keeps imports/re-exports idempotent.
        canonical = _canonical_payload(row)
        key = hashlib.sha256((prefix + json.dumps(canonical, sort_keys=True)).encode()).hexdigest()
        session = canonical.get("session_id")
        conn.execute("""
            insert into forget_tombstone
                (id,user_id,kind,target_id,status,payload,created_at,completed_at)
            values (%s,%s,%s,%s,%s,%s,%s,%s) on conflict (id) do nothing
        """, (key, canonical["user_id"], "session" if session is not None else "item",
              session if session is not None else canonical.get("item_id"), canonical["state"],
              Jsonb(canonical), canonical["at"],
              None if canonical["state"] == "requested" else canonical["at"]))

    @property
    def path(self) -> Path:
        return self._path

    @property
    def export_pending(self) -> bool:
        return self._export_pending

    @property
    def export_error(self) -> str | None:
        return self._export_error

    def _db_payloads(self, *, conn=None) -> list[dict[str, Any]]:
        with (nullcontext(conn) if conn is not None else self.pool.connection()) as db:
            rows = fetch_all(db, "select payload from forget_tombstone order by created_at, "
                                 "case status when 'requested' then 0 when 'committed' then 1 "
                                 "else 2 end, id")
            return [_canonical_payload(row["payload"]) for row in rows]

    def export_external(self, *, conn=None) -> dict[str, Any]:
        """Derive/refresh the external durable JSONL copy from the authoritative DB ledger.
        Idempotent; tracks export gaps via `export_pending` / `export_error` on failure."""
        if not self.transactional:
            return {"authority": "file", "complete": True}
        payloads = self._db_payloads(conn=conn)
        try:
            with self._lock, file_lock(self._lock_path, wait=True):
                meta = write_external_ledger_atomic(self._path, payloads, authority="postgres")
        except OSError as exc:
            self._export_pending = True
            self._export_error = str(exc)
            raise LedgerError(f"forget ledger {self._path} export failed: {exc}") from exc
        self._export_pending = False
        self._export_error = None
        return meta

    def _try_export_external(self, *, conn=None) -> bool:
        if not self.transactional:
            return True
        try:
            self.export_external(conn=conn)
            return True
        except (LedgerError, OSError):
            log.warning("forget ledger external export to %s failed; export remains pending",
                        self._path, exc_info=True)
            return False

    def append(self, request_id: str, user_id: str, session_id: str | None,
               item_id: str | None, state: str, *, revoke_rule_ids: Sequence[str] = (),
               revoke_fact_keys: Sequence[str] = (), delete_source_ids: Sequence[str] = (),
               replaces: str | None = None, chosen: bool = False, conn=None) -> None:
        row = {"request_id": request_id, "user_id": user_id, "session_id": session_id,
               "item_id": item_id, "state": state, "at": datetime.now(UTC).isoformat()}
        if revoke_rule_ids:
            row["revoke_rule_ids"] = list(revoke_rule_ids)
        if revoke_fact_keys:
            row["revoke_fact_keys"] = list(revoke_fact_keys)
        if delete_source_ids:
            row["delete_source_ids"] = list(delete_source_ids)
        if replaces is not None:
            row["replaces"] = replaces
        if chosen:
            row["chosen"] = True
        if self.transactional:
            if conn is not None:
                self._insert(conn, row)
                self._export_pending = True
                return
            with self.pool.connection() as db, db.transaction():
                self._insert(db, row)
                self._export_pending = True
            self._try_export_external()
            return
        line = json.dumps(row, ensure_ascii=False) + "\n"
        try:
            with (self._lock, file_lock(self._lock_path, wait=True),
                  self._path.open("a", encoding="utf-8") as f):
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            raise LedgerError(f"forget ledger {self._path} not written: {exc}") from exc

    def rows(self, *, strict: bool = False, conn=None) -> list[LedgerRow]:
        """The readable rows; an unreadable line is logged with its number and skipped, or with
        `strict` (a backup's copy) raises LedgerError."""
        if self.transactional:
            return [self._decode(p) for p in self._db_payloads(conn=conn)]
        if not self._path.exists():
            return []
        out = []
        with self._lock, file_lock(self._lock_path, wait=True), open(self._path, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    out.append(self._decode(json.loads(line)))
                except (ValueError, KeyError, TypeError) as exc:
                    if strict:
                        raise LedgerError(f"forget ledger {self._path} line {n} unreadable; "
                                          "delete or repair that line") from exc
                    log.warning("forget ledger %s line %d unreadable; skipped", self._path, n)
        return out

    @staticmethod
    def _decode(d):
        return LedgerRow(d["request_id"], d["user_id"], d.get("session_id"), d.get("item_id"),
                         d["state"], d["at"], tuple(d.get("revoke_rule_ids") or ()),
                         tuple(d.get("revoke_fact_keys") or ()),
                         tuple(d.get("delete_source_ids") or ()), d.get("replaces"),
                         bool(d.get("chosen")))

    def requests(self, *, conn=None) -> dict[str, LedgerRow]:
        """Each request's latest state; the choices (rules / facts to revoke, materials to
        delete) are the ones its rows first carried, or of the last row that chose again."""
        out: dict[str, LedgerRow] = {}
        for r in self.rows(conn=conn):
            prev = out.get(r.request_id)
            if prev is not None and not r.chosen:
                r = LedgerRow(**{**r.__dict__,
                                 "revoke_rule_ids": r.revoke_rule_ids or prev.revoke_rule_ids,
                                 "revoke_fact_keys": r.revoke_fact_keys or prev.revoke_fact_keys,
                                 "delete_source_ids": (r.delete_source_ids
                                                       or prev.delete_source_ids),
                                 "replaces": r.replaces or prev.replaces})
            out[r.request_id] = r
        return out

    def revoke_of(self, request_id: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        r = self.requests().get(request_id)
        return ((), ()) if r is None else (r.revoke_rule_ids, r.revoke_fact_keys)

    def sources_of(self, request_id: str) -> tuple[str, ...]:
        r = self.requests().get(request_id)
        return () if r is None else r.delete_source_ids


@dataclass
class ReconcileReport:
    recreated: list[str] = field(default_factory=list)      # new request ids
    run: list[str] = field(default_factory=list)            # request ids run (all committed)
    verified: int = 0
    left: list[str] = field(default_factory=list)           # request ids with rows still stored


def _exists(conn, row: LedgerRow) -> bool:
    if row.session_id is not None:
        return fetch_one(conn, "select 1 from assistant_session where session_id = %s "
                               "and user_id = %s", (row.session_id, row.user_id)) is not None
    return fetch_one(conn, "select 1 from memory_item where item_id = %s and user_id = %s",
                     (row.item_id, row.user_id)) is not None


def _item_left(conn, row: LedgerRow) -> list[str]:
    return ["memory_item"] if _exists(conn, row) else []


_SOURCE_ONLY_RESIDUE = frozenset({"source:unredacted", "source_use:deleted_source", "source:content"})
_LATE_CLEANUP_RESIDUE = _SOURCE_ONLY_RESIDUE | frozenset({"rsi_weak_signal"})


def _remake(pool, ledger: Ledger, row: LedgerRow, report: ReconcileReport) -> str | None:
    """A new request for the same session / item when something of it is stored; None when the
    database holds nothing of it. Raises ReconcileError when rows remain but the session row
    itself is gone (the channel cannot name it)."""
    with pool.connection() as conn:
        left = (residue(conn, row.user_id, row.session_id, delete_source_ids=row.delete_source_ids)
                if row.session_id is not None else _item_left(conn, row))
        if not left:
            return None
        if not _exists(conn, row):
            if row.session_id is not None and set(left) <= _LATE_CLEANUP_RESIDUE:
                from evowiki.store.harness_rsi_ledger import scrub_for_forget_in

                handled_sources = not (set(left) & _SOURCE_ONLY_RESIDUE) or bool(row.delete_source_ids)
                if handled_sources:
                    with conn.transaction():
                        if row.delete_source_ids and (set(left) & _SOURCE_ONLY_RESIDUE):
                            forget_materials(conn, row.user_id, row.session_id,
                                             row.delete_source_ids, datetime.now(UTC))
                        if "rsi_weak_signal" in left:
                            scrub_for_forget_in(conn, row.user_id, session_id=row.session_id)
                    return None
            raise ReconcileError(f"forget request {row.request_id}: rows left ({left}) "
                                 f"but its session is gone")
    with pool.connection() as conn, conn.transaction():
        rid = conn.execute("select evowiki_forget_request(%s, %s, %s, 'reconcile') as rid",
                           (row.user_id, row.session_id,
                            row.item_id if row.session_id is None else None)
                           ).fetchone()["rid"]
        ledger.append(rid, row.user_id, row.session_id, row.item_id, "requested",
                      revoke_rule_ids=row.revoke_rule_ids,
                      revoke_fact_keys=row.revoke_fact_keys,
                      delete_source_ids=row.delete_source_ids, replaces=row.request_id, conn=conn)
        ledger.append(row.request_id, row.user_id, row.session_id, row.item_id, "superseded",
                      replaces=None, conn=conn)
    ledger._try_export_external()
    report.recreated.append(rid)
    return rid


def reconcile(pool, ledger: Ledger, service: ForgetService) -> ReconcileReport:
    """Bring the database in line with the ledger (module doc)."""
    report = ReconcileReport()
    rows = ledger.requests()
    with pool.connection() as conn:
        db = {r["request_id"]: r for r in fetch_all(
            conn, "select request_id, user_id, session_id, item_id, state from forget_request")}
    todo: list[str] = []
    for row in rows.values():
        if row.state == "superseded":
            continue
        got = db.get(row.request_id)
        if got is None or got["state"] == "committed":
            # lost (a backup from before it) or committed: anything stored again is redone
            try:
                rid = _remake(pool, ledger, row, report)
            except ReconcileError as exc:
                log.warning("%s; tried again later", exc)
                report.left.append(row.request_id)
                continue
            if rid is not None:
                todo.append(rid)
            elif got is not None and row.state != "committed":
                ledger.append(row.request_id, row.user_id, row.session_id, row.item_id,
                              "committed")
        else:
            todo.append(row.request_id)
    # a request the ledger does not know (its committed row was not written, or the ledger
    # was lost): run it too, and record it
    for rid, r in db.items():
        if r["state"] != "committed" and rid not in rows and rid not in todo:
            ledger.append(rid, r["user_id"], r["session_id"], r["item_id"], "requested")
            todo.append(rid)
    for rid in dict.fromkeys(todo):
        out = service.run(rid)
        if out.state != "committed":     # stays open: hidden while start_background retries it
            log.warning("forget request %s did not commit: %s", rid, out.error)
            continue
        report.run.append(rid)
    with pool.connection() as conn:
        still_open = {r["request_id"] for r in fetch_all(
            conn, "select request_id from forget_request where state <> 'committed'")}
        for row in ledger.requests(conn=conn).values():
            if (row.state == "superseded" or row.request_id in still_open
                    or row.request_id in report.left):
                continue
            left = (residue(conn, row.user_id, row.session_id, delete_source_ids=row.delete_source_ids)
                    if row.session_id is not None else _item_left(conn, row))
            if left:
                log.warning("forget request %s: still stored %s; tried again later",
                            row.request_id, left)
                report.left.append(row.request_id)
                continue
            report.verified += 1
    if ledger.transactional and (ledger.export_pending or ledger.rows()):
        ledger._try_export_external()
    return report


def start_background(state: Any, pool, ledger: Ledger, service: ForgetService,
                     *, every: float = RETRY_SECONDS,
                     on_ready: Callable[[], object] | None = None) -> tuple[threading.Thread, threading.Event]:
    """Until `reconcile` runs through, try it every `every` seconds (`state.memory_ready` stays
    False); after that, retry the requests that have not committed (a DELETE answered 202), and
    once an hour those with rows left (`state.forget_left`)."""
    stop = threading.Event()
    next_left = time.monotonic() + LEFT_RETRY_SECONDS

    def loop() -> None:
        nonlocal next_left
        while not stop.is_set():
            try:
                if not state.memory_ready:
                    state.forget_left = reconcile(pool, ledger, service).left
                    if stop.is_set():
                        break
                    if on_ready is not None and on_ready() is False:
                        break
                    if not stop.is_set():
                        state.memory_ready = True
                        log.info("forget reconcile ran; the assistant is open")
                elif state.forget_left and time.monotonic() >= next_left:
                    next_left = time.monotonic() + LEFT_RETRY_SECONDS
                    state.forget_left = reconcile(pool, ledger, service).left
                else:
                    for out in service.retry_open():
                        if out.state != "committed":
                            log.warning("forget request %s still failing: %s", out.request_id,
                                        out.error)
                    if ledger.transactional and ledger.export_pending:
                        ledger._try_export_external()
            except Exception:
                log.exception("forget reconcile failed (Wiki and assistant open: %s)", state.memory_ready)
            stop.wait(every)

    t = threading.Thread(target=loop, name="forget-reconcile", daemon=True)
    t.start()
    return t, stop
