"""Two updates of one profile line: only the newer one can be undone (活动记录 offers no dead 撤销)."""

from types import SimpleNamespace

from evowiki.bot.executors_profile import ProfileFactExecutor
from evowiki.goals.profile_note import Profile


class _Store:
    def __init__(self, p):
        self.p = p

    def get(self, user_id):
        return self.p

    def update_in(self, conn, user_id, fn):
        self.p = fn(self.p)


def test_an_update_replaced_by_a_later_one_is_not_undoable():
    store = _Store(Profile(owned={"我是谁": ("大三学生",)}))
    ex = ProfileFactExecutor(store)
    first = SimpleNamespace(action_id="a1", content={"section": "我是谁", "text": "大二学生", "old_line": "大三学生"})
    ex.execute("u", first, lambda conn: None)
    second = SimpleNamespace(action_id="a2", content={"section": "我是谁", "text": "大二学生，线代忘了", "old_line": "大二学生"})
    ex.execute("u", second, lambda conn: None)
    assert ex.superseded("u", [first, second]) == {"a1"}
