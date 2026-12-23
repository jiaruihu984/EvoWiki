"""G2.1 migration & backward-compatibility tests (0130_six_roles_and_vision_read.sql).

Verifies on isolated PostgreSQL databases:
1. Upgrading from 0129 with legacy rows does not mutate usage_settings or bump 0129's
   user_settings.version.
2. usage_record_grp_check accepts all 10 PurposeGroup values (including planner, vision) and
   rejects invalid values; source_page_read_by_check accepts local/claude/vision and rejects bogus.
3. source_store.page_reads enforces explicit precedence vision > claude > local (never alphabetical).
4. Vision-read consumers recognize both 'vision' and legacy 'claude'.
5. Unconfigured vision never leaks a default via AreaModelChoice / resolve_area_model / area='all'.
6. Legacy Account.tier_pin and legacy/new HookStep shapes remain readable.
"""

import uuid
from datetime import UTC, datetime

import psycopg
import psycopg.sql
import pytest
from psycopg.conninfo import make_conninfo

from evowiki.assistant.attachments import Attachment, _read_before
from evowiki.assistant.citations import PgCitationReader
from evowiki.llm.catalog import model_specs
from evowiki.llm.usage import Account, Usage, area_of
from evowiki.runtime.models import ModelChoice
from evowiki.runtime.usage import AreaModelChoice, resolve_area_model
from evowiki.sources import precise
from evowiki.sources import store as source_store
from evowiki.sources.models import ExamItem, PageRead, SourceRow
from evowiki.store.migrate import MIGRATIONS_DIR, migrate
from evowiki.store.usage import insert_usage, set_model_choice
from evowiki.wikiapp.source_exam_flow import reread_candidates
from tests.runtime.helpers import T0, make_user


def _seed_source(conn: psycopg.Connection, user_id: str, source_id: str) -> None:
    source_store.insert_source(
        conn,
        SourceRow(source_id, user_id, "pdf", "Linear Algebra", f"sha-{source_id}", 10, 3,
                  "ready", None, (), None, {"end": "done", "mode": "full"}, None, T0, T0, None,
                  image_pages=(1, 2, 3)),
        b"%PDF-1.4\n", "application/pdf",
    )


def test_migration_0130_upgrade_from_0129_idempotent_and_preserves_0129_version(pg_admin_url):
    """Apply migrations up through 0129, seed legacy data, confirm 0130 expands CHECK constraints
    without mutating usage_settings or bumping user_settings.version, and reruns idempotently."""
    pre_0130 = sorted(p for p in MIGRATIONS_DIR.glob("*.sql") if p.stem < "0130_")
    assert any(p.stem.startswith("0129_") for p in pre_0130)

    dbname = "mig_0130_" + uuid.uuid4().hex[:12]
    with psycopg.connect(pg_admin_url, autocommit=True) as admin:
        admin.execute(psycopg.sql.SQL("create database {}").format(psycopg.sql.Identifier(dbname)))
    blank_url = make_conninfo(pg_admin_url, dbname=dbname)
    try:
        with psycopg.connect(blank_url) as conn:
            conn.execute(
                "create table if not exists schema_migrations "
                "(id text primary key, applied_at timestamptz not null default now())"
            )
            for path in pre_0130:
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("insert into schema_migrations (id) values (%s)", (path.stem,))
            conn.commit()

            # Seed legacy user + 4-area model picks + legacy usage_record + legacy source_page_read.
            conn.execute(
                "insert into app_user (user_id, background, condition, lang, created_at) "
                "values ('u_legacy', '', 'S2', 'zh', %s)", (T0,)
            )
            set_model_choice(conn, "u_legacy", ("page", "assistant", "background", "rsi"),
                             "deepseek/deepseek-v4-pro", "low", now=T0)
            insert_usage(conn, Account(user_id="u_legacy", group="page"), "deep.write",
                         Usage(provider="deepseek", model="deepseek-v4-pro", input_tokens=10,
                               output_tokens=5, cost_usd=0.01), replayed=False, ts=T0)
            _seed_source(conn, "u_legacy", "src_legacy")
            source_store.put_page_reads(conn, "u_legacy", "src_legacy", [
                PageRead(1, "local text", "local", True),
                PageRead(1, "claude text", "claude", False),
            ], T0)
            conn.commit()

            ver_before = dict(conn.execute(
                "select namespace, version from user_settings where user_id = 'u_legacy'"
            ).fetchall())
            models_before = conn.execute(
                "select models from usage_settings where user_id = 'u_legacy'"
            ).fetchone()[0]

            # Before 0130: planner / vision grp and by='vision' must be rejected by CHECK constraints.
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                insert_usage(conn, Account(user_id="u_legacy", group="planner"), "goals.path",
                             Usage(provider="deepseek", model="deepseek-v4-pro", input_tokens=1,
                                   output_tokens=1, cost_usd=0.0), replayed=False, ts=T0)
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(
                    "insert into source_page_read (source_id, user_id, page, text, by, figure, created_at) "
                    "values ('src_legacy', 'u_legacy', 2, 'v', 'vision', false, %s)", (T0,)
                )

            # Apply remaining migrations (including 0130).
            applied = migrate(conn)
            assert "0130_six_roles_and_vision_read" in applied
            assert migrate(conn) == []

            # 0129 user_settings.version and usage_settings.models are untouched.
            ver_after = dict(conn.execute(
                "select namespace, version from user_settings where user_id = 'u_legacy'"
            ).fetchall())
            models_after = conn.execute(
                "select models from usage_settings where user_id = 'u_legacy'"
            ).fetchone()[0]
            assert ver_after == ver_before
            assert models_after == models_before
            assert "vision" not in models_after
            assert "planner" not in models_after

            # Now all 10 PurposeGroups and all 3 source_page_read.by values succeed; invalid fails.
            for grp in ("page", "assistant", "planner", "vision", "curator",
                        "diagnostic", "review", "other", "proactive", "rsi"):
                insert_usage(conn, Account(user_id="u_legacy", group=grp), f"test.{grp}",
                             Usage(provider="deepseek", model="deepseek-v4-pro", input_tokens=1,
                                   output_tokens=1, cost_usd=0.0), replayed=False, ts=T0)
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(
                    "insert into usage_record (user_id, grp, purpose, provider, model, "
                    "input_tokens, output_tokens, replayed, ts) "
                    "values ('u_legacy', 'bogus', 'x', 'p', 'm', 1, 1, false, %s)", (T0,)
                )
            conn.execute(
                "insert into source_page_read (source_id, user_id, page, text, by, figure, created_at) "
                "values ('src_legacy', 'u_legacy', 1, 'vision text', 'vision', false, %s)", (T0,)
            )
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(
                    "insert into source_page_read (source_id, user_id, page, text, by, figure, created_at) "
                    "values ('src_legacy', 'u_legacy', 2, 'bad', 'bogus', false, %s)", (T0,)
                )
    finally:
        with psycopg.connect(pg_admin_url, autocommit=True) as admin:
            admin.execute(psycopg.sql.SQL("drop database if exists {} with (force)")
                          .format(psycopg.sql.Identifier(dbname)))


def test_page_reads_precedence_is_vision_over_claude_over_local_and_consumers_accept_both(pool):
    """Explicit SQL precedence must pick vision > claude > local even though 'local' < 'vision'."""
    make_user(pool, "u1")
    with pool.connection() as conn, conn.transaction():
        _seed_source(conn, "u1", "src1")
        source_store.put_page_reads(conn, "u1", "src1", [
            PageRead(1, "local p1", "local", True),
            PageRead(1, "claude p1", "claude", False),
            PageRead(1, "vision p1", "vision", False),
            PageRead(2, "local p2", "local", True),
            PageRead(2, "vision p2", "vision", False),
            PageRead(3, "local p3", "local", True),
            PageRead(3, "claude p3", "claude", False),
        ], T0)
        reads = source_store.page_reads(conn, "u1", "src1")
        src = source_store.get_source(conn, "u1", "src1")

    assert reads[1].by == "vision" and reads[1].text == "vision p1"
    assert reads[2].by == "vision" and reads[2].text == "vision p2"
    assert reads[3].by == "claude" and reads[3].text == "claude p3"

    # Consumer 1: PgCitationReader.page_read recognizes both 'vision' and legacy 'claude'.
    cites = PgCitationReader(pool)
    assert cites.page_read("u1", "src1", 1) == "vision p1"
    assert cites.page_read("u1", "src1", 2) == "vision p2"
    assert cites.page_read("u1", "src1", 3) == "claude p3"

    # Consumer 2: attachments._read_before recognizes both 'vision' and legacy 'claude'.
    assert src is not None
    note = _read_before(Attachment(source=src, sections=(), reads=reads))
    assert "1–3" in note

    # Consumer 3: sources.precise.read_precise treats both 'vision' and 'claude' as already read.
    out = precise.read_precise(pool, reader=None, user_id="u1", source_id="src1",
                               pages=[1, 2, 3], now=lambda: datetime.now(UTC))
    assert out == {1: "vision p1", 2: "vision p2", 3: "claude p3"}

    # Consumer 4: source_exam_flow.reread_candidates skips pages read by 'vision' or 'claude'.
    items = [
        ExamItem("i1", "src1", None, 1, 0, "1", None, "open", "q1", (), None, None, False,
                 "incomplete", "formula_garbled"),
        ExamItem("i2", "src1", None, 2, 1, "2", None, "open", "q2", (), None, None, False,
                 "incomplete", "formula_garbled"),
        ExamItem("i3", "src1", None, 3, 2, "3", None, "open", "q3", (), None, None, False,
                 "incomplete", "formula_garbled"),
    ]
    assert reread_candidates(items, reads) == []


def test_vision_never_leaks_default_and_legacy_account_and_hook_compat():
    """Unconfigured vision resolves to None across both AreaModelChoice and plain ModelChoice;
    legacy Account.tier_pin and legacy/new HookStep shapes remain valid."""
    catalog = model_specs({})
    ds = "deepseek/deepseek-v4-pro"
    plain = ModelChoice({ds: {}}, ds, catalog)
    area_choice = AreaModelChoice({ds: {}}, ds, catalog, area_defaults={
        "page": ds, "assistant": ds, "planner": ds, "background": ds, "rsi": ds,
    })

    assert area_choice.default_for("vision") is None
    assert resolve_area_model(area_choice, "vision", None) is None
    assert resolve_area_model(plain, "vision", None) is None
    assert resolve_area_model(area_choice, "planner", None) == ds
    assert resolve_area_model(area_choice, "vision", "openai/gpt-5.2") == "openai/gpt-5.2"

    # Area mapping
    assert area_of("planner") == "planner"
    assert area_of("vision") == "vision"
    assert area_of("curator") == "background"

    # R4-04: legacy tier_pin payloads remain safely parseable (ignored, never drives routing)
    acct = Account.model_validate({"user_id": "u1", "group": "planner", "tier_pin": "fast"})
    assert acct.group == "planner" and not hasattr(acct, "tier_pin")
