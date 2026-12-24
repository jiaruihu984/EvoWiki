"""goals.rough_typed: what he typed over the 摸底 grid becomes the grid's marks. Scripted model; a number the reply makes up is
no mark, a model failure is no marks. live/test_live_rough_typed.py is the live side.
goals.check_typed: a typed answer to a question becomes the option it names."""

from evowiki.assistant.tools.rough import CHOICE_PURPOSE, TYPED_PURPOSE, read_choice, read_typed
from evowiki.runtime.llm_calls import CountingGateway
from tests.wikiapp.script import Script

BLOCKS = [("c1", "习性"), ("c2", "鱼缸与水质"), ("c3", "日常照顾")]


def _gw(*outputs):
    s = Script()
    s.push(TYPED_PURPOSE, *outputs)
    return CountingGateway(s.gateway())


def test_goals_rough_typed_marks_by_number():
    marks = read_typed(_gw({"marks": [{"n": 2, "mark": "forgot"}, {"n": 1, "mark": "dont"}]}), "u", "水质忘了，习性没碰过", BLOCKS)[0]
    assert marks == {"c2": "forgot", "c1": "dont"}


def test_a_made_up_number_is_no_mark():
    assert read_typed(_gw({"marks": [{"n": 9, "mark": "know"}]}), "u", "都会", BLOCKS)[0] == {}


def test_an_unusable_reply_is_no_marks():
    assert read_typed(_gw("不是 JSON"), "u", "都会", BLOCKS)[0] == {}


def test_goals_check_typed_names_the_option_or_none():
    def read(reply):
        s = Script()
        s.push(CHOICE_PURPOSE, reply)
        return read_choice(CountingGateway(s.gateway()), "u", "题", ("对", "错", "不知道"), "对吧")
    assert [read(r) for r in ({"n": 1}, {"n": 3}, {"n": 0}, {"n": 9}, "不是 JSON")] == [0, 2, None, None, None]


def test_the_block_he_starts_from_is_read_with_the_stop():
    """「不摸底了，直接从「计算推断」开始」 ended the diagnosis and began at the first block."""
    def read(**reply):
        return read_typed(_gw({"marks": [], **reply}), "u", "x", BLOCKS)[1:]
    assert read(stop=True, start=2) == (True, BLOCKS[1][1]) and read(stop=True) == (True, "")
    assert read(stop=True, start=9) == (False, "") and read(stop=True, start_elsewhere=True) == (False, "")
