from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

from evowiki.llm.usage import Account, BudgetExceededError, Usage
from evowiki.llm.usage_control import GROUPS
from evowiki.store.usage import (
    PgUsageMeter,
    day_start,
    get_settings,
    month_start,
    spend_by_group,
    total_cost,
    update_settings,
    usage_tz,
)
from tests.runtime.helpers import make_user

NOW = datetime(2026, 10, 8, 3, 0, tzinfo=UTC)
PAGE = Account(user_id="u1", group="page")
CURATOR = Account(user_id="u1", group="curator")


def U(cost, inp=1000, out=200, model="g-1"):
    return Usage(provider="gen", model=model, input_tokens=inp, output_tokens=out,
                 cost_usd=cost)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock(NOW)


@pytest.fixture
def meter(pool, clock):
    make_user(pool, "u1")
    make_user(pool, "u2")
    return PgUsageMeter(pool, clock=clock, tz=UTC)


def test_model_change_during_routing_applies_to_the_next_call(pool, meter, monkeypatch):
    from evowiki.llm.prices import PriceTable
    from evowiki.llm.usage_control import UsageControl
    from evowiki.runtime.models import runtime_model_configs
    from evowiki.store import usage

    old, new = "deepseek/deepseek-v4-pro", "openai/gpt-5.2"
    configs = runtime_model_configs({"OPENAI_API_KEY": "fake", "DEEPSEEK_API_KEY": "fake"})
    router = UsageControl(meter, PriceTable({}), tiers=meter, model_configs=configs)
    with pool.connection() as conn:
        usage.set_model_choice(conn, "u1", ["page"], old, "low", now=NOW)
    read = usage.chosen_models
    reads = []

    def switch_after_read(conn, uid):
        picks = read(conn, uid)
        reads.append(picks["page"])
        if len(reads) == 1:
            with pool.connection() as writer:
                usage.set_model_choice(writer, uid, ["page"], new, "xhigh", now=NOW)
        return picks

    monkeypatch.setattr(usage, "chosen_models", switch_after_read)
    for expected in [(old, "low"), (new, "xhigh")]:
        ref = router.config_for(PAGE, configs[old]).generator
        assert (f"{ref.provider}/{ref.model}", ref.reasoning_effort) == expected
    assert reads == [old, new]


def test_record_and_spend_by_group(pool, meter):
    meter.record(PAGE, "page.write", U(0.0014), replayed=False)
    meter.record(PAGE, "page.write", U(0.0014), replayed=False)
    meter.record(PAGE, "page.write", U(None, 0, 0), replayed=True)
    meter.record(PAGE, "page.verify", U(None, 50, 60, model="unpriced"), replayed=False)
    meter.record(CURATOR, "curate", U(0.0001, 10, 20), replayed=False)
    with pool.connection() as conn:
        s = spend_by_group(conn, "u1", day_start(NOW, UTC))
        assert set(s) == set(GROUPS)
        page = s["page"]
        assert page.cost_usd == pytest.approx(0.0028)
        assert (page.input_tokens, page.output_tokens) == (2050, 460)
        assert (page.calls, page.replayed_calls, page.unpriced_calls) == (3, 1, 1)
        assert s["curator"].calls == 1 and s["assistant"].calls == 0
        assert total_cost(conn, "u1", day_start(NOW, UTC)) == pytest.approx(0.0029)
        assert total_cost(conn, "u2", day_start(NOW, UTC)) == 0.0


def test_cache_tokens_round_trip_and_sum_only_paid_rows(pool, meter):
    cached = Usage(provider="anthropic", model="claude-sonnet-5-5", input_tokens=500,
                   output_tokens=400, cache_read_tokens=30_000, cache_write_tokens=2000,
                   cost_usd=0.016)
    meter.record(PAGE, "page.write", cached, replayed=False)
    meter.record(PAGE, "page.write", cached, replayed=False)
    meter.record(PAGE, "page.write", cached.model_copy(update={"cost_usd": None}), replayed=True)
    meter.record(PAGE, "page.verify", U(0.001), replayed=False)   # no cache tokens: 0 / 0
    with pool.connection() as conn:
        rows = conn.execute("select cache_read_tokens, cache_write_tokens from usage_record "
                            "order by id").fetchall()
        assert [(r["cache_read_tokens"], r["cache_write_tokens"]) for r in rows] == [
            (30_000, 2000), (30_000, 2000), (30_000, 2000), (0, 0)]
        page = spend_by_group(conn, "u1", day_start(NOW, UTC))["page"]
        assert (page.input_tokens, page.cache_read_tokens, page.cache_write_tokens) == (
            2000, 60_000, 4000)
        assert page.calls == 3 and page.replayed_calls == 1
        assert spend_by_group(conn, "u1", day_start(NOW, UTC))["curator"].cache_read_tokens == 0


def test_rows_without_cache_columns_default_to_zero(pool):
    with pool.connection() as conn:
        conn.execute("insert into usage_record (user_id, grp, purpose, provider, model, "
                     "input_tokens, output_tokens, cost_usd, replayed, ts) values "
                     "('u1', 'page', 'p', 'gen', 'g-1', 1, 1, 0.0, false, %s)", (NOW,))
        page = spend_by_group(conn, "u1", day_start(NOW, UTC))["page"]
        assert (page.cache_read_tokens, page.cache_write_tokens) == (0, 0)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("insert into usage_record (user_id, grp, purpose, provider, model, "
                         "input_tokens, output_tokens, cache_read_tokens, cost_usd, replayed, "
                         "ts) values ('u1', 'page', 'p', 'gen', 'g-1', 1, 1, -1, 0.0, false, %s)",
                         (NOW,))


def test_replayed_rows_are_never_billed_even_with_a_cost(pool, meter):
    meter.record(PAGE, "p", U(5.0), replayed=True)
    with pool.connection() as conn:
        assert total_cost(conn, "u1", day_start(NOW, UTC)) == 0.0


def test_check_passes_without_limits(meter):
    meter.record(PAGE, "p", U(100.0), replayed=False)
    meter.check(PAGE)


def test_daily_limit_blocks_once_reached(pool, meter):
    with pool.connection() as conn:
        update_settings(conn, "u1", now=NOW, daily_limit_usd=0.002)
    meter.record(PAGE, "p", U(0.0014), replayed=False)
    meter.check(PAGE)
    meter.record(CURATOR, "c", U(0.0014), replayed=False)  # limits are per user, all groups
    with pytest.raises(BudgetExceededError) as info:
        meter.check(PAGE)
    assert info.value.period == "day" and info.value.limit_usd == 0.002
    assert info.value.account == PAGE


def test_zero_limit_blocks_everything(pool, meter):
    with pool.connection() as conn:
        update_settings(conn, "u1", now=NOW, monthly_limit_usd=0.0)
    with pytest.raises(BudgetExceededError) as info:
        meter.check(PAGE)
    assert info.value.period == "month"


def test_yesterday_counts_for_month_not_day(pool, meter, clock):
    clock.t = NOW - timedelta(days=1)
    meter.record(PAGE, "p", U(1.0), replayed=False)
    clock.t = NOW
    with pool.connection() as conn:
        update_settings(conn, "u1", now=NOW, daily_limit_usd=0.5, monthly_limit_usd=1.5)
    meter.check(PAGE)
    meter.record(PAGE, "p", U(0.6), replayed=False)
    with pytest.raises(BudgetExceededError) as info:
        meter.check(PAGE)
    assert info.value.period == "day"


def test_month_limit(pool, meter, clock):
    clock.t = NOW - timedelta(days=5)
    meter.record(PAGE, "p", U(2.0), replayed=False)
    clock.t = NOW
    with pool.connection() as conn:
        update_settings(conn, "u1", now=NOW, daily_limit_usd=10.0, monthly_limit_usd=2.0)
    with pytest.raises(BudgetExceededError) as info:
        meter.check(PAGE)
    assert info.value.period == "month"


def test_day_boundary_follows_timezone(pool):
    shanghai = ZoneInfo("Asia/Shanghai")
    early = datetime(2026, 10, 7, 17, 0, tzinfo=UTC)  # 01:00 in Shanghai
    PgUsageMeter(pool, clock=Clock(early), tz=shanghai).record(PAGE, "p", U(1.0),
                                                                replayed=False)
    with pool.connection() as conn:
        assert total_cost(conn, "u1", day_start(NOW, shanghai)) == pytest.approx(1.0)
        assert total_cost(conn, "u1", day_start(NOW, UTC)) == 0.0


def test_period_starts():
    shanghai = ZoneInfo("Asia/Shanghai")
    assert day_start(NOW, UTC) == datetime(2026, 10, 8, tzinfo=UTC)
    assert day_start(NOW, shanghai) == datetime(2026, 10, 8, tzinfo=shanghai)
    assert month_start(NOW, UTC) == datetime(2026, 10, 1, tzinfo=UTC)
    assert month_start(datetime(2026, 9, 30, 20, 0, tzinfo=UTC), shanghai) == datetime(
        2026, 10, 1, tzinfo=shanghai)


def test_usage_tz_from_env():
    assert usage_tz({"EVOWIKI_USAGE_TZ": "Asia/Shanghai"}) == ZoneInfo("Asia/Shanghai")
    assert usage_tz({}) is not None


def test_settings_defaults_and_partial_updates(pool):
    with pool.connection() as conn:
        s = get_settings(conn, "u1")
        assert s.daily_limit_usd is None and s.monthly_limit_usd is None
        assert not hasattr(s, "tiers")
        update_settings(conn, "u1", now=NOW, daily_limit_usd=1.0, monthly_limit_usd=20.0)
        s = get_settings(conn, "u1")
        assert (s.daily_limit_usd, s.monthly_limit_usd) == (1.0, 20.0)
        s = update_settings(conn, "u1", now=NOW, daily_limit_usd=None)
        assert s.daily_limit_usd is None and s.monthly_limit_usd == 20.0
        assert get_settings(conn, "u1") == s
        assert get_settings(conn, "u2").daily_limit_usd is None


def test_existing_tiers_column_in_db_is_tolerated_and_untouched(pool, meter):
    """existing Postgres `usage_settings.tiers` column is tolerated on SELECT without DROP COLUMN
    and without reading/writing tier semantics."""
    from psycopg.types.json import Jsonb

    with pool.connection() as conn:
        conn.execute(
            "insert into usage_settings (user_id, tiers, updated_at) values (%s, %s, %s) "
            "on conflict (user_id) do update set tiers = excluded.tiers",
            ("u1", Jsonb({"page": "fast"}), NOW),
        )
        s = update_settings(conn, "u1", now=NOW, daily_limit_usd=2.5)
        assert s.daily_limit_usd == 2.5
        row = conn.execute("select tiers from usage_settings where user_id = %s", ("u1",)).fetchone()
        assert row is not None and row["tiers"] == {"page": "fast"}
    assert not hasattr(meter, "tier_for")
    assert not hasattr(meter, "chosen_tier")


@pytest.mark.parametrize("kw, match", [
    ({"daily_limit_usd": -1.0}, "limit"),
    ({"monthly_limit_usd": float("inf")}, "limit"),
    ({"daily_limit_usd": True}, "limit"),
])
def test_bad_settings_fail_closed(pool, kw, match):
    with pool.connection() as conn, pytest.raises(ValueError, match=match):
        update_settings(conn, "u1", now=NOW, **kw)


@pytest.mark.parametrize("sql", ["update usage_record set cost_usd = 0",
                                 "delete from usage_record",
                                 "truncate usage_record"])
def test_usage_record_is_append_only(db_url, meter, sql):
    meter.record(PAGE, "p", U(1.0), replayed=False)
    with psycopg.connect(db_url) as conn, pytest.raises(psycopg.errors.RaiseException):
        conn.execute(sql)


def test_proactive_group_is_recorded_and_the_check_constraint_allows_it(pool, meter):
    assert "proactive" in GROUPS
    meter.record(Account(user_id="u1", group="proactive"), "bot_probe", U(0.002), replayed=False)
    with pool.connection() as conn:
        assert spend_by_group(conn, "u1", day_start(NOW, UTC))["proactive"].cost_usd == \
            pytest.approx(0.002)
        names = [r["conname"] for r in conn.execute(
            "select conname from pg_constraint where conrelid = 'usage_record'::regclass "
            "and contype = 'c'")]
    assert "usage_record_grp_check" in names


def test_rsi_group_is_recorded_and_the_check_constraint_allows_it(pool, meter):
    """The harness round's own calls (rsi.h.*: improver, judge) are metered in group "rsi"."""
    from evowiki.runtime.llm_calls import purpose_group
    assert "rsi" in GROUPS
    assert purpose_group("rsi.h.improve") == purpose_group("rsi.h.judge") == "rsi"
    meter.record(Account(user_id="u1", group="rsi"), "rsi.h.improve", U(0.003), replayed=False)
    with pool.connection() as conn:
        assert spend_by_group(conn, "u1", day_start(NOW, UTC))["rsi"].cost_usd == \
            pytest.approx(0.003)


def test_daily_and_monthly_rules_separate_unknown_unpriced_and_replayed_calls(pool, meter, clock):
    """Daily/monthly limits sum only non-replayed known USD costs, while unpriced/unknown calls
    are tracked separately in unpriced_calls and replays in replayed_calls."""
    clock.t = NOW - timedelta(days=2)
    meter.record(PAGE, "page.write", U(0.4), replayed=False)
    meter.record(PAGE, "page.write", U(None, 300, 150, model="unpriced"), replayed=False)
    clock.t = NOW
    meter.record(PAGE, "page.write", U(0.2), replayed=False)
    meter.record(PAGE, "page.write", U(9.0), replayed=True)  # replay never counts toward daily/monthly spend
    with pool.connection() as conn:
        day_s = spend_by_group(conn, "u1", day_start(NOW, UTC))["page"]
        month_s = spend_by_group(conn, "u1", month_start(NOW, UTC))["page"]
        assert day_s.cost_usd == pytest.approx(0.2)
        assert (day_s.calls, day_s.replayed_calls, day_s.unpriced_calls) == (1, 1, 0)
        assert month_s.cost_usd == pytest.approx(0.6)
        assert (month_s.calls, month_s.replayed_calls, month_s.unpriced_calls) == (3, 1, 1)
        update_settings(conn, "u1", now=NOW, daily_limit_usd=0.25, monthly_limit_usd=0.6)
    with pytest.raises(BudgetExceededError) as info:
        meter.check(PAGE)
    assert info.value.period == "month"
