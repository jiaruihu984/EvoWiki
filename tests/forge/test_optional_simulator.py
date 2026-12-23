"""optional L2 patch simulator dependency handling & core learning isolation.

Standard distribution excludes the research-side `simulator/` package (`[lab]` is optional and
gated behind `EVOWIKI_ENABLE_LAB=1`). When simulator directories are absent:
- Patch preparation (`propose("patch",...)`) fails cleanly with `ForgeMisconfigured` and a
  user-readable unavailability message before writing DB rows, creating branches/worktrees, or
  calling any model.
- Live patch landing (`live.step`) fails closed without modifying `HEAD` or restarting.
- Core learning workflows (page organize/read/write, review, default app) are completely
  unaffected.
"""

import subprocess
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from evowiki.forge import limits, switch
from evowiki.forge.api import PatchDeps, propose
from evowiki.forge.models import Evidence, ForgeMisconfigured, PatchRequest
from evowiki.forge.patch import live as live_mod
from evowiki.forge.patch.git import Git
from evowiki.forge.patch.importgraph import GraphError
from evowiki.forge.patch.paths import (
    SIMULATOR_UNAVAILABLE,
    has_simulator_files,
    simulator_files,
)
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.schema import Lang
from evowiki.service.app import create_app
from evowiki.service.deps import Services, lab_enabled
from evowiki.store import forge as fstore
from evowiki.store import forge_patch as pstore
from evowiki.store.users import UserRow, create_user
from evowiki.wikiapp.organize import organize_stream
from evowiki.wikiapp.page import open_page_flow
from evowiki.wikiapp.page_runs import InlinePageRuns
from evowiki.wikiapp.repo import MemoryRepo
from evowiki.wikiapp.review import grade_review, review_today
from evowiki.wikiapp.wiki_schemas import ReviewGradeIn
from tests.forge.fakes import ScriptedConverse, accounted_fake
from tests.forge.patch.fakes import FakeBackend, FakeRunner
from tests.wikiapp.fake_writer import writing
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_organize import page1, script_page
from tests.wikiapp.test_review_flow import LATER, organized_learned_page

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 10, 22, 1, 0, tzinfo=UTC)
REQ = PatchRequest(goal="add 结果不对", title="修好加法", failing_case="add(1,2) 返回 -1")
EVI = Evidence(citations=("signal:1",))


class _Trace:
    def start(self, *a, **kw): ...
    def model(self, *a, **kw): ...
    def tool(self, *a, **kw): ...
    def finish(self, *a, **kw): ...


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def _repo_without_simulator(tmp_path: Path) -> Path:
    repo = tmp_path / "dist_repo"
    files = {
        "pyproject.toml": "[project]\nname = 'evowiki'\ndependencies = ['pydantic>=2']\n",
        "src/evowiki/__init__.py": "",
        "src/evowiki/deep/__init__.py": "",
        "src/evowiki/deep/mathx.py": "def add(a: int, b: int) -> int:\n    return a - b\n",
        "tests/__init__.py": "",
        "tests/test_old.py": "def test_old():\n    assert 1 == 1\n",
    }
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@local")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "branch", limits.LIVE_BRANCH)
    return repo


def test_product_switch_keeps_lab_optional_and_off_by_default():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    opt = pyproject["project"]["optional-dependencies"]
    assert "lab" in opt
    assert lab_enabled({}) is False
    svc = Services(None, None, None, None)  # type: ignore[arg-type]
    assert svc.enable_lab is False
    paths = create_app(svc).openapi()["paths"]
    assert paths
    assert not any(p.startswith(("/wiki/rsi", "/wiki/harness")) for p in paths)


def test_propose_patch_without_simulator_fails_cleanly_before_side_effects(pool, tmp_path):
    repo = _repo_without_simulator(tmp_path)
    assert not has_simulator_files(Git(repo).ls_files("HEAD"))
    with pytest.raises(GraphError) as gexc:
        simulator_files(repo)
    assert str(gexc.value) == SIMULATOR_UNAVAILABLE

    with pool.connection() as conn:
        create_user(
            conn,
            UserRow(
                user_id="u1",
                background="none",
                condition="S2",
                lang=Lang.ZH,
                created_at=T0,
            ),
        )
        switch.set_enabled(conn, "u1", "patch", True, T0)

    conv = ScriptedConverse()
    forge_root = tmp_path / "forge"
    deps = PatchDeps(
        pool=pool,
        converse=accounted_fake(conv),
        runner=FakeRunner([]),
        trace=_Trace(),
        main_root=repo,
        forge_root=forge_root,
        python="py",
        test_db_url=lambda: "postgresql://forge@127.0.0.1:9811/forge_test",
        env_file=tmp_path / "none.env",
        now=lambda: T0,
        new_id=lambda: "fc_nosim",
    )

    with pytest.raises(ForgeMisconfigured) as exc:
        propose("patch", REQ, EVI, user_id="u1", patch_deps=deps)

    msg = str(exc.value)
    assert msg == SIMULATOR_UNAVAILABLE
    assert "代码补丁功能不可用" in msg
    assert "核心学习功能不受影响" in msg
    # No model calls, no DB rows, no git branches or worktrees created.
    assert conv.requests == []
    with pool.connection() as conn:
        assert fstore.get_candidate(conn, "fc_nosim") is None
        assert pstore.get_patch(conn, "fc_nosim") is None
    assert not (forge_root / "fc_nosim").exists()
    assert len(_git(repo, "worktree", "list").splitlines()) == 1
    branches = _git(repo, "branch", "--list", "forge/*").strip()
    assert branches == ""


def test_live_land_without_simulator_fails_closed_with_clear_event(pool, tmp_path):
    repo = _repo_without_simulator(tmp_path)
    main = Git(repo)
    live = main.worktree_add(tmp_path / "live", branch="rsi/live-test", base="master")
    wt = main.worktree_add(tmp_path / "wt_fc0", branch="forge/fc_0", base="master")
    (wt.root / "src/evowiki/deep/new0.py").write_text("N = 0\n", encoding="utf-8")
    wt.add_all()
    sha = wt.commit(f"修好 fc_0\n\n{live_mod.TRAILER}: fc_0", author=limits.FORGE_AUTHOR)
    main.worktree_remove(wt.root)

    with pool.connection() as conn:
        fstore.insert_candidate(
            conn,
            fstore.CandidateRow(
                id="fc_0",
                user_id=None,
                kind="patch",
                name=None,
                parent_id=None,
                spec={"goal": "g"},
                evidence={},
                files={},
                build=None,
                status="promoted",
                run_id=None,
                cost_usd=0.1,
                created_at=T0,
                updated_at=T0,
                origin="round",
            ),
        )
        pstore.insert_patch(
            conn,
            pstore.PatchRow(
                candidate_id="fc_0",
                user_id=None,
                title="改动 0",
                base_commit=main.head(),
                commit=sha,
                branch="forge/fc_0",
                state="queued",
                live_commit=None,
                revert_commit=None,
                reason="",
                gate_ref=None,
                cost_usd=0.1,
                created_at=T0,
                updated_at=T0,
            ),
        )

    before = live.head()
    backend = FakeBackend(live, in_flight=0, boots=[], smoke_ok=True)
    res = live_mod.step(
        pool,
        live=live,
        main=main,
        backend=backend,
        now=lambda: T0,
        sleep=backend.sleep,
        clock=backend.clock,
    )
    assert res.did == "nothing"
    assert live.head() == before
    assert backend.restarts == 0
    with pool.connection() as conn:
        row = pstore.get_patch(conn, "fc_0")
        assert row is not None and row.state == "queued"
        check_events = [e for e in pstore.events(conn) if e["kind"] == "check_failed"]
    assert len(check_events) == 1
    assert "代码补丁功能不可用" in check_events[0]["detail"]["error"]


def test_core_learning_unaffected_without_simulator_or_lab():
    # Core learning: organize/write page, read page back, and complete a review card with no lab/forge.
    env = (MemoryRepo(["u1"]), Script(), Ids())
    repo, script, ids = env
    pid = page1(env)
    script_page(script)
    runs = InlinePageRuns()
    events = list(
        organize_stream(
            repo,
            CountingGateway(script.gateway()),
            "u1",
            pid,
            now=NOW,
            new_id=ids,
            writing=writing(env),
            runs=runs,
        )
    )
    assert events[-1][0] == "done"
    rec = repo.load("u1").state.pages[pid]
    assert rec.page is not None and set(rec.page.texts) == {"s1", "s2", "s3"}
    opened = open_page_flow(repo, None, "u1", pid, now=NOW + timedelta(minutes=5), new_id=ids)
    assert opened.page_id == pid and opened.sections

    review_env = (MemoryRepo(["u1"]), Script(), Ids())
    review_repo, _, review_ids = review_env
    organized_learned_page(review_env)
    today = review_today(review_repo, "u1", now=LATER)
    assert today.items
    item = today.items[0]
    graded = grade_review(
        review_repo,
        None,
        "u1",
        ReviewGradeIn(
            cell=item.cell,
            grade="recalled",
            page_id=item.page_id,
            section_id=item.section_id,
            artifact_id=item.artifact_id,
        ),
        now=LATER + timedelta(minutes=1),
        new_id=review_ids,
    )
    assert graded.band.cell == item.cell
    assert graded.page_id == item.page_id
