"""Persistent usage meter: per-user spend by purpose group and spending
limits. PgUsageMeter is the UsageMeter and ModelSource Gateway uses."""

import math
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from evowiki.llm.usage import Account, Area, BudgetExceededError, PurposeGroup, Usage, area_of
from evowiki.llm.usage_control import GROUPS, ModelPick
from evowiki.store.db import fetch_all, fetch_one
from evowiki.store.users import UnknownUser

TZ_ENV = "EVOWIKI_USAGE_TZ"
UNSET: Any = object()
MAX_LIMIT_USD = 10000.0


def usage_tz(env: Mapping[str, str] = os.environ) -> tzinfo:
    """Where "today" and "this month" start: EVOWIKI_USAGE_TZ (IANA name), else the server's
    local zone."""
    name = env.get(TZ_ENV)
    if name:
        return ZoneInfo(name)
    local = datetime.now().astimezone().tzinfo
    assert local is not None
    return local


def day_start(now: datetime, tz: tzinfo) -> datetime:
    return now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)


def month_start(now: datetime, tz: tzinfo) -> datetime:
    return day_start(now, tz).replace(day=1)


def reset_text(period: str, now: datetime, tz: tzinfo) -> str:
    """When a day / month limit lifts, in the local time of this machine (the learner's own, also
    when EVOWIKI_USAGE_TZ draws the day somewhere else): 「明日 0 点恢复」."""
    today = day_start(now, tz)
    start = today + timedelta(days=1) if period == "day" else (
        today.replace(day=1) + timedelta(days=32)).replace(day=1)
    at, here = start.astimezone(), now.astimezone()
    clock = f"{at.hour} 点" if at.minute == 0 else f"{at.hour}:{at.minute:02d}"
    day = {0: "今日", 1: "明日"}.get((at.date() - here.date()).days, f"{at.month} 月 {at.day} 日")
    return f"{day} {clock}恢复"


@dataclass(frozen=True)
class UsageSettings:
    daily_limit_usd: float | None
    monthly_limit_usd: float | None
    budget_confirmed: bool = True


class BudgetNotConfirmed(BudgetExceededError):
    error_code = "budget_confirmation_required"
    public_message = "Confirm model costs and the usage budget before you start learning."

    def __init__(self, account: Account | None = None):
        super().__init__(account or Account(user_id="unknown", group="other"), "day", 0)
        self.error_code = type(self).error_code
        self.public_message = type(self).public_message
        self.params = {}

    def line(self, outcome: str) -> str:
        return "请先确认模型费用和使用预算，再开始学习"


@dataclass(frozen=True)
class GroupSpend:
    cost_usd: float
    input_tokens: int
    output_tokens: int
    calls: int           # paid provider responses (priced or not)
    replayed_calls: int  # cache replays: recorded, never billed
    unpriced_calls: int  # paid responses whose model has no price (cost unknown)
    cache_read_tokens: int = 0    # prompt-cache tokens read (not in input_tokens)
    cache_write_tokens: int = 0   # prompt-cache tokens written (not in input_tokens)


_ZERO = GroupSpend(0.0, 0, 0, 0, 0, 0)


def insert_usage(conn: psycopg.Connection, account: Account, purpose: str, usage: Usage, *,
                 replayed: bool, ts: datetime) -> None:
    conn.execute(
        "insert into usage_record (user_id, grp, purpose, provider, model, input_tokens, "
        "output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, replayed, ts, call_id) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (account.user_id, account.group, purpose, usage.provider, usage.model,
         usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
         usage.cache_write_tokens, usage.cost_usd, replayed, ts, usage.call_id))


def spend_by_group(conn: psycopg.Connection, user_id: str,
                   since: datetime) -> dict[PurposeGroup, GroupSpend]:
    rows = fetch_all(conn, """
        select grp,
               coalesce(sum(cost_usd) filter (where not replayed), 0) as cost_usd,
               coalesce(sum(input_tokens) filter (where not replayed), 0) as input_tokens,
               coalesce(sum(output_tokens) filter (where not replayed), 0) as output_tokens,
               coalesce(sum(cache_read_tokens) filter (where not replayed), 0)
                 as cache_read_tokens,
               coalesce(sum(cache_write_tokens) filter (where not replayed), 0)
                 as cache_write_tokens,
               count(*) filter (where not replayed) as calls,
               count(*) filter (where replayed) as replayed_calls,
               count(*) filter (where not replayed and cost_usd is null
                                and (input_tokens > 0 or output_tokens > 0
                                     or cache_read_tokens > 0 or cache_write_tokens > 0))
                 as unpriced_calls
          from usage_record where user_id = %s and ts >= %s group by grp""", (user_id, since))
    out: dict[PurposeGroup, GroupSpend] = dict.fromkeys(GROUPS, _ZERO)
    for r in rows:
        out[r["grp"]] = GroupSpend(float(r["cost_usd"]), int(r["input_tokens"]),
                                   int(r["output_tokens"]), r["calls"], r["replayed_calls"],
                                   r["unpriced_calls"], int(r["cache_read_tokens"]),
                                   int(r["cache_write_tokens"]))
    return out


def total_cost(conn: psycopg.Connection, user_id: str, since: datetime) -> float:
    r = fetch_one(conn, "select coalesce(sum(cost_usd), 0) as c from usage_record "
                        "where user_id = %s and ts >= %s and not replayed", (user_id, since))
    assert r is not None
    return float(r["c"])


def _settings(row: dict | None) -> UsageSettings:
    if row is None:
        return UsageSettings(None, None)
    # Tolerate existing Postgres `usage_settings.tiers` column on SELECT without reading tier semantics.
    return UsageSettings(row["daily_limit_usd"], row["monthly_limit_usd"], row["budget_confirmed"])


def get_settings(conn: psycopg.Connection, user_id: str) -> UsageSettings:
    return _settings(fetch_one(conn, "select * from usage_settings where user_id = %s",
                               (user_id,)))


def lock_settings(conn: psycopg.Connection, user_id: str) -> None:
    conn.execute("select 1 from usage_settings where user_id=%s for update", (user_id,))


def _limit(name: str, v: object) -> float | None:
    if v is None:
        return None
    if (isinstance(v, bool) or not isinstance(v, int | float)
            or not math.isfinite(v) or v < 0 or v > MAX_LIMIT_USD):
        raise ValueError(
            f"{name} limit must be a finite number in [0, {MAX_LIMIT_USD:g}] or None, got {v!r}"
        )
    return float(v)


def update_settings(conn: psycopg.Connection, user_id: str, *, now: datetime,
                    daily_limit_usd: Any = UNSET, monthly_limit_usd: Any = UNSET) -> UsageSettings:
    """Partial update: UNSET keeps a limit, None clears it."""
    with conn.transaction():
        conn.execute("insert into usage_settings (user_id, updated_at) values (%s, %s) "
                     "on conflict (user_id) do nothing", (user_id, now))
        row = fetch_one(conn, "select * from usage_settings where user_id = %s for update",
                        (user_id,))
        assert row is not None
        daily = row["daily_limit_usd"] if daily_limit_usd is UNSET else _limit(
            "daily", daily_limit_usd)
        monthly = row["monthly_limit_usd"] if monthly_limit_usd is UNSET else _limit(
            "monthly", monthly_limit_usd)
        conn.execute("update usage_settings set daily_limit_usd = %s, monthly_limit_usd = %s, "
                     "updated_at = %s where user_id = %s",
                     (daily, monthly, now, user_id))
    return get_settings(conn, user_id)


class PgUsageMeter:
    """UsageMeter + ModelSource on Postgres. Limits apply per user across all groups and are
    checked before a provider call; a call already started always finishes and is recorded,
    so concurrent calls can overshoot a limit by at most the calls in flight."""

    def __init__(self, pool: ConnectionPool, *, clock: Callable[[], datetime], tz: tzinfo):
        self._pool = pool
        self._clock = clock
        self._tz = tz

    def check(self, account: Account) -> None:
        now = self._clock()
        with self._pool.connection() as conn:
            if fetch_one(conn, "select 1 from app_user where user_id=%s", (account.user_id,)) is None:
                raise UnknownUser(account.user_id)
            s = get_settings(conn, account.user_id)
            if not s.budget_confirmed:
                raise BudgetNotConfirmed(account)
            for period, limit, since in (("day", s.daily_limit_usd, day_start(now, self._tz)),
                                         ("month", s.monthly_limit_usd,
                                          month_start(now, self._tz))):
                if limit is not None and total_cost(conn, account.user_id, since) >= limit:
                    raise BudgetExceededError(account, period, limit,
                                              reset_text(period, now, self._tz))

    def record(self, account: Account, purpose: str, usage: Usage, *, replayed: bool) -> None:
        with self._pool.connection() as conn:
            insert_usage(conn, account, purpose, usage, replayed=replayed, ts=self._clock())

    def model_pick(self, account: Account) -> ModelPick:
        with self._pool.connection() as conn:
            return area_model_pick(conn, account.user_id, area_of(account.group))


def reasoning_key(area: Area) -> str:
    return f"{area}.reasoning"


def chosen_models(conn: psycopg.Connection, user_id: str) -> dict[str, str]:
    """The user's picks: {area: model id, "<area>.reasoning": level} (absent area = the server's
    default model)."""
    row = fetch_one(conn, "select models from usage_settings where user_id = %s", (user_id,))
    return {} if row is None else dict(row["models"])


def area_model_pick(conn: psycopg.Connection, user_id: str, area: Area) -> ModelPick:
    """Read both settings from the same revision, even if the user switches models mid-call."""
    picks = chosen_models(conn, user_id)
    return picks.get(area), picks.get(reasoning_key(area))


def set_model_choice(conn: psycopg.Connection, user_id: str, areas: Sequence[Area], model: str,
                     reasoning: str, *, now: datetime) -> None:
    """Persist the validated concrete model and reasoning of `areas` in one JSON update."""
    if not model or not reasoning or not areas:
        raise ValueError("areas, model and reasoning must be non-empty")
    picks: dict[str, str] = {}
    for area in areas:
        picks[area] = model
        picks[reasoning_key(area)] = reasoning
    with conn.transaction():
        conn.execute("insert into usage_settings (user_id, updated_at) values (%s, %s) "
                     "on conflict (user_id) do nothing", (user_id, now))
        conn.execute("update usage_settings set models = models || %s, updated_at = %s "
                     "where user_id = %s", (Jsonb(picks), now, user_id))


def clear_model_choice(conn: psycopg.Connection, user_id: str, areas: Sequence[Area], *,
                       now: datetime) -> None:
    """Remove explicit model and reasoning picks for `areas` (e.g. resetting `vision` to unconfigured)."""
    if not areas:
        raise ValueError("areas must be non-empty")
    keys = [k for area in areas for k in (area, reasoning_key(area))]
    with conn.transaction():
        conn.execute("insert into usage_settings (user_id, updated_at) values (%s, %s) "
                     "on conflict (user_id) do nothing", (user_id, now))
        conn.execute("update usage_settings set models = models - %s::text[], updated_at = %s "
                     "where user_id = %s", (keys, now, user_id))


def latest_attempt(conn: psycopg.Connection, providers: Sequence[str],
                   model: str | None = None, *, since: datetime | None = None) -> dict | None:
    """Latest attempt for exact providers/model within the active configuration epoch."""
    return fetch_one(conn, "select status, error_type, error_message from llm_attempt "
                           "where provider = any(%s) and (%s::text is null or model = %s) "
                           "and (%s::timestamptz is null or ts >= %s) "
                           "order by ts desc, id desc limit 1", (list(providers), model, model, since, since))
