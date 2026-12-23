"""The learner profile 「我」: his edits win, the server's lines follow its sources, every model call
of a listed purpose gets the right sections through the gateway, and a want never becomes an
experience."""

from datetime import UTC, datetime

from pydantic import BaseModel

from evowiki.goals.path import LearningPath, PathPage
from evowiki.goals.profile_note import WANT, parse
from evowiki.llm.models import ProviderResponse
from evowiki.wikiapp.events import PathRecord, PathSaved, WikiEvent
from evowiki.wikiapp.repo import Commit, MemoryRepo

T = datetime(2026, 10, 27, 9, 0, tzinfo=UTC)


# ---- the note: his edits win ----









def test_parse_skips_frontmatter_and_bullets():
    assert parse("---\na: 1\n---\n## 想学什么\n- [ ] PCA\n") == {WANT: ("PCA",)}








# ---- the service over the wiki, and the gateway ----

def _path_repo() -> MemoryRepo:
    repo = MemoryRepo(["u1"])
    pages = tuple(PathPage(page_id=f"pp{i}", targets=(f"c{i}",), concepts=(f"c{i}",),
                           objective=f"学完这页你能用 c{i}", new_cells=4) for i in (1, 2))
    path = LearningPath(path_id="path-k", goal="学 PCA", goal_key="k", split=True, source="llm",
                        capacity=12, new_cells=8, concepts=(), pages=pages)
    rec = PathRecord(path=path, page_ids=(None, None), created_at=T)
    repo.commit(repo.load("u1"), Commit(wiki=[WikiEvent(event_id="wev_p", ts=T, body=PathSaved(
        record=rec, action="planned"))]))
    return repo


class _Ids:
    n = 0

    def __call__(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}_{self.n}"










class _Answer(BaseModel):
    ok: bool


class _Recorder:
    def __init__(self):
        self.systems: list[str] = []

    def complete(self, model, request, json_schema):
        self.systems.append(request.system)
        return ProviderResponse(raw_output='{"ok": true}', model_version=model, cost=None)


class _Meter:
    def check(self, account):
        pass

    def record(self, account, purpose, usage, *, replayed):
        pass
