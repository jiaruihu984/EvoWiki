import pytest

from evowiki.wikiapp.kwrite import page_spec
from evowiki.wikiapp.repo import MemoryRepo
from evowiki.wikiapp.teach import add_item_flow
from evowiki.wikiapp.wiki_schemas import SpecItemIn
from tests.wikiapp.fake_writer import writing
from tests.wikiapp.script import Script
from tests.wikiapp.test_goal import NOW, Ids
from tests.wikiapp.test_organize import page1, run, script_page
from tests.wikiapp.test_teach_generation import first_message


@pytest.fixture
def env():
    return MemoryRepo(["u1"]), Script(), Ids()


def state(env):
    return env[0].load("u1").state


def add(env, text):
    repo, _, ids = env
    add_item_flow(repo, "u1", SpecItemIn(text=text), now=NOW, new_id=ids)


def test_added_rules_reach_the_writer(env):
    repo, s, _ids = env
    pid = page1(env)
    add(env, "先给一个具体例子再讲定义")
    add(env, "多用图")
    lines = page_spec(state(env), repo.load("u1").k, pid).guidelines    # defaults, his items, params
    assert lines[-6:-4] == ("先给一个具体例子再讲定义", "多用图")
    script_page(s)
    kit = writing(env)
    run(env, pid, writing=kit)
    prompt = first_message(kit.writer.inputs[0])
    assert "先给一个具体例子再讲定义" in prompt and "多用图" in prompt
