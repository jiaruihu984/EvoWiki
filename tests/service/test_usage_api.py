"""Usage API contract."""
from datetime import UTC, timedelta

import pytest
from fastapi.testclient import TestClient

from evowiki.llm.usage import Account, Usage
from evowiki.service import routes_usage
from evowiki.service.app import create_app
from evowiki.store.usage import PgUsageMeter
from tests.runtime.helpers import T0, FixedClock, make_user
from tests.service.conftest import H

GROUP_KEYS = {"cost_usd", "input_tokens", "output_tokens", "calls", "replayed_calls",
              "unpriced_calls", "cache_read_tokens", "cache_write_tokens"}
GROUPS = {"page", "assistant", "planner", "vision", "curator", "diagnostic", "review",
          "other", "proactive", "rsi"}


@pytest.fixture
def usage_client(services, monkeypatch) -> TestClient:
    make_user(services.pool, "u1")
    make_user(services.pool, "u2")
    monkeypatch.setenv("EVOWIKI_USAGE_TZ", "UTC")
    app = create_app(services)
    app.include_router(routes_usage.router)
    return TestClient(app, base_url="http://127.0.0.1")


def _u(cost, inp=100, out=10, read=0, write=0):
    return Usage(provider="gen", model="g-1", input_tokens=inp, output_tokens=out,
                 cache_read_tokens=read, cache_write_tokens=write, cost_usd=cost)


def test_usage_empty(usage_client):
    r = usage_client.get("/usage", headers=H("u1"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"today", "month", "daily_limit_usd", "monthly_limit_usd"}
    for period in ("today", "month"):
        assert body[period]["total_usd"] == 0.0
        assert set(body[period]["by_group"]) == GROUPS
        assert set(body[period]["by_group"]["page"]) == GROUP_KEYS
    assert body["today"]["since"].startswith("2026-10-01T00:00:00")
    assert body["month"]["since"].startswith("2026-10-01T00:00:00")
    assert body["daily_limit_usd"] is None and body["monthly_limit_usd"] is None


def test_usage_by_group_today_and_month(usage_client, services):
    now = T0 + timedelta(days=3)  # 09:00 UTC
    services.clock = FixedClock(now)
    page = Account(user_id="u1", group="page")
    PgUsageMeter(services.pool, clock=FixedClock(T0 - timedelta(hours=10)), tz=UTC).record(
        page, "p", _u(4.0), replayed=False)  # previous month, never counted
    PgUsageMeter(services.pool, clock=FixedClock(now - timedelta(days=1)), tz=UTC).record(
        page, "p", _u(1.0), replayed=False)  # this month, not today
    meter = PgUsageMeter(services.pool, clock=FixedClock(now), tz=UTC)
    meter.record(page, "p", _u(0.5, read=3000, write=200), replayed=False)
    meter.record(page, "p", _u(None, 0, 0, read=9999), replayed=True)  # replays never count
    meter.record(Account(user_id="u1", group="assistant"), "a", _u(0.25), replayed=False)
    meter.record(Account(user_id="u2", group="page"), "p", _u(9.0), replayed=False)
    body = usage_client.get("/usage", headers=H("u1")).json()
    assert body["today"]["since"].startswith("2026-10-04T00:00:00")
    assert body["today"]["total_usd"] == pytest.approx(0.75)
    assert body["month"]["total_usd"] == pytest.approx(1.75)
    today_page = body["today"]["by_group"]["page"]
    assert today_page == {"cost_usd": pytest.approx(0.5), "input_tokens": 100,
                          "output_tokens": 10, "calls": 1, "replayed_calls": 1,
                          "unpriced_calls": 0, "cache_read_tokens": 3000,
                          "cache_write_tokens": 200}
    assert body["month"]["by_group"]["page"]["calls"] == 2


def test_settings_roundtrip(usage_client):
    r = usage_client.get("/usage/settings", headers=H("u1"))
    assert r.status_code == 200
    assert r.json() == {"budget_confirmed": True, "daily_limit_usd": None, "monthly_limit_usd": None}
    r = usage_client.patch("/usage/settings", headers=H("u1"),
                           json={"daily_limit_usd": 1.5})
    assert r.status_code == 200, r.text
    assert r.json()["daily_limit_usd"] == 1.5 and "tiers" not in r.json()
    r = usage_client.patch("/usage/settings", headers=H("u1"), json={"monthly_limit_usd": 30})
    assert r.json()["daily_limit_usd"] == 1.5 and r.json()["monthly_limit_usd"] == 30.0
    r = usage_client.patch("/usage/settings", headers=H("u1"), json={"daily_limit_usd": None})
    assert r.json()["daily_limit_usd"] is None and r.json()["monthly_limit_usd"] == 30.0
    assert usage_client.get("/usage", headers=H("u1")).json()["monthly_limit_usd"] == 30.0
    assert usage_client.get("/usage/settings", headers=H("u2")).json()["daily_limit_usd"] is None


@pytest.mark.parametrize("body", [
    {"daily_limit_usd": -1}, {"monthly_limit_usd": "lots"}, {"tiers": {"nope": "fast"}},
    {"tiers": {"page": "cheap"}}, {"tiers": {"page": "fast"}}, {"budget": 3}, {"daily_limit_usd": True},
    {"daily_limit_usd": "1.5"}, {"tiers": None},
])
def test_bad_settings_are_422(usage_client, body):
    r = usage_client.patch("/usage/settings", headers=H("u1"), json=body)
    assert r.status_code == 422, r.text


def test_user_header_required(usage_client):
    assert usage_client.get("/usage").status_code == 422


def test_budget_patch_preserves_existing_db_tiers_column(usage_client, services):
    from psycopg.types.json import Jsonb

    with services.pool.connection() as conn:
        conn.execute(
            "insert into usage_settings (user_id, tiers, updated_at) values (%s, %s, %s) "
            "on conflict (user_id) do update set tiers = excluded.tiers",
            ("u1", Jsonb({"page": "fast"}), T0),
        )
    response = usage_client.patch("/usage/settings", headers=H("u1"), json={"daily_limit_usd": 2})
    assert response.status_code == 200 and "tiers" not in response.json()
    with services.pool.connection() as conn:
        row = conn.execute("select tiers from usage_settings where user_id = %s", ("u1",)).fetchone()
        assert row is not None and row["tiers"] == {"page": "fast"}


@pytest.mark.parametrize("bad", [
    {"daily_limit_usd": "$"},
    {"daily_limit_usd": ""},
    {"daily_limit_usd": "  "},
    {"daily_limit_usd": "0"},
    {"daily_limit_usd": -0.01},
    {"monthly_limit_usd": -5},
    {"daily_limit_usd": 10000.01},
    {"daily_limit_usd": "NaN"},
    {"monthly_limit_usd": "Infinity"},
    {"daily_limit_usd": False},
    {"daily_limit_usd": []},
    {"daily_limit_usd": {}},
    {"confirm_budget": "true"},
    {"confirm_budget": None},
])
def test_malformed_patch_never_drops_existing_limits_or_legacy_tiers(usage_client, services, bad):
    """Audit #37 backend: malformed input returns 422 and leaves existing limits and legacy tiers intact."""
    from psycopg.types.json import Jsonb

    from evowiki.store.usage import update_settings

    with services.pool.connection() as conn:
        update_settings(conn, "u1", now=T0, daily_limit_usd=5.0, monthly_limit_usd=25.0)
        conn.execute("update usage_settings set tiers = %s where user_id = %s",
                     (Jsonb({"page": "fast"}), "u1"))
    r = usage_client.patch("/usage/settings", headers=H("u1"), json=bad)
    assert r.status_code == 422, r.text
    after = usage_client.get("/usage/settings", headers=H("u1")).json()
    assert after["daily_limit_usd"] == 5.0 and after["monthly_limit_usd"] == 25.0
    with services.pool.connection() as conn:
        row = conn.execute("select tiers from usage_settings where user_id = %s", ("u1",)).fetchone()
        assert row is not None and row["tiers"] == {"page": "fast"}


def test_zero_explicit_null_and_empty_patch_semantics(usage_client, services):
    """Audit #37 backend: 0 sets a $0 cap (never clears), explicit null clears only that field,
    empty/confirm-only PATCH preserves limits, and raw NaN/Infinity JSON is rejected."""
    import math

    # Set initial limits
    r = usage_client.patch("/usage/settings", headers=H("u1"),
                           json={"daily_limit_usd": 3.5, "monthly_limit_usd": 40.0})
    assert r.status_code == 200

    # Zero cap (0 and -0.0) sets 0.0, does NOT clear to None
    r = usage_client.patch("/usage/settings", headers=H("u1"), json={"daily_limit_usd": 0})
    assert r.status_code == 200
    assert r.json()["daily_limit_usd"] == 0.0 and r.json()["monthly_limit_usd"] == 40.0

    r = usage_client.patch("/usage/settings",
                           content='{"daily_limit_usd": -0.0}',
                           headers={"Content-Type": "application/json", **H("u1")})
    assert r.status_code == 200
    assert r.json()["daily_limit_usd"] == 0.0 and not math.copysign(1.0, r.json()["daily_limit_usd"]) < 0

    # Empty / confirm_budget-only PATCH preserves limits
    r = usage_client.patch("/usage/settings", headers=H("u1"), json={"confirm_budget": True})
    assert r.status_code == 200
    assert r.json()["daily_limit_usd"] == 0.0 and r.json()["monthly_limit_usd"] == 40.0

    # Explicit null clears only the specified field
    r = usage_client.patch("/usage/settings", headers=H("u1"), json={"daily_limit_usd": None})
    assert r.status_code == 200
    assert r.json()["daily_limit_usd"] is None and r.json()["monthly_limit_usd"] == 40.0

    # Raw JSON NaN / Infinity rejected with 422 without altering monthly_limit_usd
    for raw in ('{"monthly_limit_usd": NaN}', '{"monthly_limit_usd": Infinity}'):
        r = usage_client.patch("/usage/settings", content=raw,
                               headers={"Content-Type": "application/json", **H("u1")})
        assert r.status_code == 422, r.text
    assert usage_client.get("/usage/settings", headers=H("u1")).json()["monthly_limit_usd"] == 40.0
