"""Regression coverage for the optional lab and version discovery."""

import os
import subprocess
import sys
import tomllib
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from evowiki import release
from evowiki.forge import switch, undo
from evowiki.forge.models import PatchesOff, PromoteRefused
from evowiki.forge.patch import land
from evowiki.harness import observe
from evowiki.harness import round as rounds
from evowiki.harness.change_source import HarnessChanges
from evowiki.harness.diff import KeyOp
from evowiki.service import cli, routes_setup
from evowiki.service.app import create_app
from evowiki.service.deps import Services, lab_enabled
from evowiki.store import forge_patch, harness_rsi
from evowiki.store.rsi import PgRsiStore
from evowiki.teach.anchors import MIN_EVENTS
from evowiki.teach.contracts import RsiSettings
from tests.forge.patch.test_land import T, promote, seed
from tests.harness.test_change_source import H4, _apply

ROOT = Path(__file__).resolve().parents[1]


def test_lab_flag():
    assert lab_enabled({}) is False
    for value in ("1", " TRUE ", "Yes", "on"):
        assert lab_enabled({"EVOWIKI_ENABLE_LAB": value})
    for value in ("0", "false", "enabled", ""):
        assert not lab_enabled({"EVOWIKI_ENABLE_LAB": value})
    assert cli._parser().parse_args(["serve", "--enable-lab"]).enable_lab
    assert not cli._parser().parse_args(["serve"]).enable_lab


def test_default_app_in_clean_interpreter():
    env = os.environ.copy()
    env.pop("EVOWIKI_ENABLE_LAB", None)
    subprocess.run([sys.executable, "-c", """
import sys
from evowiki.service import app, cli, deps
svc = deps.Services(None, None, None, None)
assert not svc.enable_lab
paths = app.create_app(svc).openapi()["paths"]
assert paths and not any(p.startswith(("/wiki/rsi", "/wiki/harness")) for p in paths)
loaded = [m for m in sys.modules if m.startswith(("wasmtime", "evowiki.forge", "evowiki.harness"))]
assert not loaded, loaded
"""], env=env, check=True)


def test_lab_routes_and_switch(pool, monkeypatch):
    with pool.connection() as conn:
        seed(conn)
    store = PgRsiStore(pool)
    store.put_settings("u1", RsiSettings(harness_month_limit_usd=5))
    monkeypatch.setattr(routes_setup, "rsi_blockers", lambda svc: [])
    app = create_app(Services(pool, None, lambda: T, None, enable_lab=True))
    paths = app.openapi()["paths"]
    assert "/wiki/harness/history" in paths and "/wiki/rsi/switch" in paths
    client = TestClient(app, base_url="http://127.0.0.1")
    for on in (True, False, True):
        response = client.put("/wiki/rsi/switch", json={"on": on}, headers={"X-Evowiki-User": "u1"})
        assert response.status_code == 200, response.text
        assert response.json()["on"] is on
        assert store.settings("u1").harness_month_limit_usd == 5


def test_child_sandbox(tmp_path):
    site = ROOT / "src/evowiki/forge/sandbox/site"
    subprocess.run([sys.executable, "-c", """
import sitecustomize, socket, sys

def denied(fn, *args):
    try:
        fn(*args)
    except PermissionError:
        return
    raise AssertionError(args)

for name in (".env", ".ENV", ".env.", ".env ", ".env.local"):
    denied(open, name)
for host in ("localhost.evil.com", "127.evil.com", "0.0.0.0", "8.8.8.8"):
    denied(socket.getaddrinfo, host, 80)
    denied(sys.audit, "socket.connect", None, (host, 80))
for host in ("127.0.0.1", "127.2.3.4", "::1", "localhost", b" [::1] "):
    assert sitecustomize._is_loopback_host(host)
"""], cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(site)}, check=True)


def test_patch_review(pool, monkeypatch):
    assert land._UNDER_REVIEW == ("awaiting_approval",)
    assert "built" not in undo._PATCH_ROWS
    monkeypatch.delenv("EVOWIKI_FORGE", raising=False)
    with pool.connection() as conn:
        seed(conn)
        switch.set_enabled(conn, None, "patch", True, T)
        with pytest.raises(PromoteRefused):
            land.approve(conn, "fc_p1", by="u2", now=T)
        seed(conn, "missing", state="awaiting_approval", status="promoted")
        with pytest.raises(PromoteRefused):
            land.approve(conn, "missing", by="u2", now=T)
        seed(conn, "unknown")
        promote(conn, "unknown", ref="unknown")
        with pytest.raises(PromoteRefused):
            land.approve(conn, "unknown", by="u2", now=T)
        rid = harness_rsi.start_round(conn, "u1", finding=None, now=T)
        for verdict in ("fail", "pass"):
            cid = "fc_" + verdict
            seed(conn, cid)
            ref = harness_rsi.record_gate(conn, "u1", rid, "patch:" + cid, verdict, [], {}, now=T)
            promote(conn, cid, ref=ref)
        with pytest.raises(PromoteRefused):
            land.approve(conn, "fc_fail", by="u2", now=T)
        switch.set_enabled(conn, "u2", "patch", False, T)
        with pytest.raises(PatchesOff):
            land.approve(conn, "fc_pass", by="u2", now=T)
        switch.set_enabled(conn, "u2", "patch", True, T)
        land.approve(conn, "fc_pass", by="u2", now=T)
        assert forge_patch.get_patch(conn, "fc_pass").state == "queued"


def test_sparse_cost_regression():
    before = {"unclear_rate": [0.] * 50, "page_cost": [1.] * MIN_EVENTS}
    after = {"unclear_rate": [0.] * 50, "page_cost": [10.] * (MIN_EVENTS - 1)}
    sides = observe._Sides(before, after, {})
    last = observe._outcome("c", sides, T)
    assert not sides.due_for_point(last)
    after["page_cost"].append(10.)
    assert sides.due_for_point(last)
    point = observe._outcome("c", sides, T + timedelta(minutes=1))
    assert point.verdict == "harmful"
    assert not sides.due_for_point(point)
    after["page_cost"].extend([10.] * MIN_EVENTS)
    assert sides.due_for_point(point)
    assert observe.confirmed_harmful([point, observe._outcome("c", sides, T + timedelta(minutes=2))])


def test_new_month(monkeypatch):
    ctx = MagicMock(user_id="u1", now=T)
    monkeypatch.setattr(rounds.judge_mod, "judge_for", lambda *args: None)
    monkeypatch.setattr(harness_rsi, "rounds", lambda *args: [SimpleNamespace(status="done", cost=6.)])
    monkeypatch.setattr(harness_rsi, "month_cost", lambda *args: 0.)
    settings = RsiSettings(harness=True, harness_month_limit_usd=5)
    rounds._Round.skip_checks(ctx, settings)
    with pytest.raises(rounds._Skip):
        rounds._Round.skip_checks(ctx, RsiSettings(harness=True, harness_month_limit_usd=0))
    monkeypatch.setattr(harness_rsi, "month_cost", lambda *args: 1.)
    with pytest.raises(rounds._Skip):
        rounds._Round.skip_checks(ctx, settings)


@pytest.mark.parametrize("amount", [float("inf"), float("-inf"), float("nan"), 10001.])
def test_invalid_limit(amount):
    with pytest.raises(ValidationError):
        RsiSettings(harness_month_limit_usd=amount)


def test_undo_outside_list_window(pool):
    with pool.connection() as conn:
        seed(conn)
        rid = harness_rsi.start_round(conn, "u1", finding=None, now=T)
        cid = _apply(conn, rid, [KeyOp(H4, 100)], {H4: 80}, 1)
        for i in range(201):
            _apply(conn, rid, [], {}, i + 2)
    out = HarnessChanges(pool).undo("u1", "h_" + cid, now=T + timedelta(days=1))
    assert out.patch_id == "h_" + cid and out.status == "rolled_back"


def test_version(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert release._version() == release.VERSION
    monkeypatch.setattr(release.metadata, "version", lambda name: "9.8.7")
    assert release._version() == "9.8.7"

    def missing(name):
        raise release.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(release.metadata, "version", missing)
    assert release._version() == tomllib.loads((ROOT / "pyproject.toml").read_text("utf8"))["project"]["version"]
    monkeypatch.setattr(release, "__file__", str(tmp_path / "src/evowiki/release.py"))
    assert release._version() == "0.0.0"
