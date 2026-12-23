"""What one 「忘掉…」 takes and gives back: only what its card listed, not the hidden session tag, the
automatic region too, and never what another forget still covers. Real ledger, store and files."""

from types import SimpleNamespace as NS

import pytest

from evowiki.actions.ledger import NotDecidable
from evowiki.assistant.tools.actions.memory_tools import _forget_memory
from evowiki.memory.files_store import PgMemoryFileStore, auto_lines, named_lines
from evowiki.memory.forget_fact import KIND
from evowiki.memory.markdown import AUTO_END, AUTO_START, PINNED_END, PINNED_START
from tests.assistant.fakes import T0
from tests.assistant.test_forget_fact_prompt import World


@pytest.fixture
def world(pool, tmp_path):
    return World(pool, tmp_path)


@pytest.fixture
def files(pool, world):
    return PgMemoryFileStore(pool)


def write(files, pinned="", auto=""):
    cur = files.get("u1", "MEMORY")
    files.put("u1", "MEMORY", f"# 记忆\n{PINNED_START}\n{pinned}\n{PINNED_END}\n{AUTO_START}\n{auto}\n{AUTO_END}\n",
              kind="index", title="全局记忆", actor="user", expected_version=cur.version if cur else 0, now=T0)


def text(files):
    return files.get("u1", "MEMORY").content


def card(world, files, *words):
    quote = f"忘掉{words[0]}"
    ctx = NS(user_id="u1", session_id="old", message_id="now", current_words=(quote,))
    plan = _forget_memory(NS(keywords=list(words), quote=quote), None, ctx,
                          NS(memory_store=world.mem, ledger=world.ledger, memory_files=files))
    return world.ledger.propose("u1", kind=KIND, scope="suggestion", source="assistant", summary=plan.title,
                                why="", content=plan.content, key=quote, level="ask").action_id


@pytest.mark.parametrize("first", [0, 1])
def test_a_line_two_forgets_cover_comes_back_with_the_last_undo(world, files, first):
    line = "- 我家猫叫年糕，今年三岁"
    write(files, pinned=line)
    acts = [card(world, files, "年糕"), card(world, files, "家猫")]
    for a in acts:
        world.ledger.approve("u1", a)
    assert "年糕" not in text(files)
    world.ledger.undo("u1", acts[first])
    assert "年糕" not in text(files)
    world.ledger.undo("u1", acts[1 - first])
    assert text(files).count(line) == 1


def test_only_what_the_card_listed_goes(world, files):
    write(files, pinned="- 年糕是猫")
    act = card(world, files, "年糕")
    write(files, pinned="- 年糕是猫\n- 新春食谱要做年糕")
    world.ledger.approve("u1", act)
    assert "年糕是猫" not in text(files) and "新春食谱要做年糕" in text(files)


def test_the_session_tag_is_not_his_text():
    doc = "- 先讲直觉 <!-- sid:sid_ab12 -->\n- 学号 ID 是 7 <!-- sid:s2 -->\n"
    assert named_lines(doc, ["ID"])[0] == ["- 学号 ID 是 7 <!-- sid:s2 -->"]
    assert named_lines(doc, ["ab12"])[0] == []


def test_an_automatic_entry_alone_can_be_forgotten_and_comes_back(world, files):
    write(files, pinned="- 例题先给提示", auto="- 喜欢蓝莓蛋糕")
    assert auto_lines(text(files), ["蓝莓"]) == ["- 喜欢蓝莓蛋糕"]
    act = card(world, files, "蓝莓")
    assert "1 处记忆" in world.ledger.get("u1", act).summary
    world.ledger.approve("u1", act)
    assert "蓝莓" not in text(files) and "例题先给提示" in text(files)
    world.ledger.undo("u1", act)
    after = text(files)
    assert after.index(AUTO_START) < after.index("蓝莓") < after.index(AUTO_END)


def test_an_undo_without_room_says_so_and_can_be_done_later(world, files):
    rows = [f"- 固定的第 {i} 条" for i in range(29)]
    write(files, pinned="\n".join([*rows, "- 年糕是猫"]))
    act = card(world, files, "年糕")
    world.ledger.approve("u1", act)
    write(files, pinned="\n".join([*rows, "- 新的一条"]))
    with pytest.raises(NotDecidable) as e:
        world.ledger.undo("u1", act)
    assert e.value.error_code == "memory_full" and world.ledger.get("u1", act).status == "executed"
    write(files, pinned="\n".join(rows))
    world.ledger.undo("u1", act)
    assert "年糕是猫" in text(files)
