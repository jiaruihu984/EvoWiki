"""讲课: the page told by a teacher. One model call (purpose LECTURE_PURPOSE) reads the whole written page
and writes the talk: what the teacher says, what is written on the board, and which of the page's own
pictures, tables, formulas or code comes up when. The page never changes. The talk is kept on the page
bound to the text and the prompt it was written from (`text_version`); when either changed, the next click
writes a new one."""

import hashlib
import logging
import re
import threading
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import datetime
from weakref import WeakValueDictionary

from pydantic import BaseModel, Field

from evowiki.goals.contracts import SectionRole
from evowiki.goals.fold import Lecture, LectureBeat, Page
from evowiki.llm.models import LLMRequest
from evowiki.runtime.llm_calls import CountingGateway
from evowiki.wikiapp.events import PageRecord, PageSaved, WikiEvent
from evowiki.wikiapp.kwrite import Ids
from evowiki.wikiapp.llm import require
from evowiki.wikiapp.page import writable_page
from evowiki.wikiapp.repo import Commit, Repo, Snapshot, WikiConflict, WikiInvalid

log = logging.getLogger(__name__)

LECTURE_PURPOSE = "reading.lecture"
LECTURE_PROMPT_VERSION = "lecture@v6"
ACTION = "lecture"
COMMIT_TRIES = 3

SYSTEM = """[讲课定位]
你是一位讲课很好的老师，正在给一个学生一对一讲一页教程的内容。他面前是一块黑板，你边讲边写。

页面是你的备课笔记，不是讲稿，节的顺序也只是参考。动手前先想清楚两件事：这一页到底要让他想通哪一个核心念头，以及他最容易卡在哪里。再决定从哪一节切入、按什么顺序带他走到那里。笔记里开头提前剧透的结论、同类重复的例子、收尾总结，以及不讲也不影响他想通的内容，直接跳过；他真正想通了，课就结束，不再把讲过的重说一遍。用笔记的语言讲。

[怎么讲]
- 像当面说话，不像写文章。一步只做一件事：摆出一个情形，问一个问题，揭开一个答案，写下一个数，带他看一眼图，各是一步。每一步说一两句，留出他点下一步的节奏。
- 从一个具体、能立刻想象出来的情形切入，让他先产生「咦，这怎么办」的感觉。结论是一步步走到的，走到了再落下来，不在开头先报。
- 问了问题就停在那里，这一步不带答案；下一步先接住他多半会怎么想（哪怕是顺理成章的误判），再往下推。
- 讲清为什么得这样，而不只是它是什么。新名词等他已经明白意思了再端出来：「刚才这个，就叫……」。
- 后一步要紧接着前一步的话头。优先用 1–2 个主例子一路讲透，不要频繁换场景；确有必要换例子时，用半句话说清为什么换。
- 只讲笔记里有的知识、数字和结论；可以换说法、打比方，不编造新的事实或数字。

[黑板]
- 写的是老师真的会写在黑板上的东西：一个式子、一组对照数字、一条短句结论。短、留得住，扫一眼就能跟上你嘴上正在说的话，不写整段话或长列表。
- 嘴上说的和黑板上写的互相补充，不把同一句话说两遍。提问、接话、过渡这类步子黑板留空；只在需要对比数字、落定概念、展示互动图或写下最终结论时才上黑板。
- 讲到笔记里能帮他想通当前这一步的图、表、公式或代码时，把它搬上来，告诉他盯哪里、动哪个地方会看到什么。如果笔记里混入了跑题、渲染损坏或明显有数值错误的素材，直接跳过，不硬讲。
- 需要他盯住黑板上某几个字或者重要结论时，指一下。"""


class BeatReply(BaseModel):          # a stray extra field is ignored: it is no reason to lose the talk
    section: str = Field(description="这一步讲的是笔记的哪一节（节 id）")
    say: str = Field(min_length=1, description="这一步你说的话，一两句，不超过 50 个字；说不完就拆成下一步。行内公式写 $…$")
    board: str = Field(default="", description="这一步写到黑板上的内容（Markdown；公式写 $…$ 或 $$…$$）。用 show 搬上来的内容会原样显示，这里不再抄一遍。不写就留空")
    show: str = Field(default="", description="这一步搬上黑板的图、表、公式或代码的编号（笔记里【】中的编号）。同一个只搬一次，后面接着讲它时留空；没有就留空")
    point: str = Field(default="", description="要指的那几个字，从已经写在黑板上的内容里原样抄。一节课最多两三处，其余步骤留空")


class LectureReply(BaseModel):
    aim: str = Field(description="讲完以后他应该想通的那一件事，一句话")
    beats: list[BeatReply] = Field(min_length=1, max_length=60)


_FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*([\w-]*)")
_ASSET = re.compile(r"asset:\s*(\S+)")
_IMAGE = re.compile(r"^\s*(?:!\[[^\]]*\]\([^\n]+\)|!\[\[[^\n]+\]\])\s*$")
KIND_NAMES = {"interactive": "互动图", "image": "图片", "table": "表格", "math": "公式", "code": "代码"}


def page_blocks(body: str) -> list[tuple[str, int, int, str]]:
    """The section's pictures, tables, display formulas and code in reading order: the kind, its lines
    [from, to) and what identifies it (an asset id)."""
    lines = body.split("\n")
    out: list[tuple[str, int, int, str]] = []

    i = 0
    while i < len(lines):
        start, line = i, lines[i]
        i += 1
        if fence := _FENCE.match(line):
            while i < len(lines) and not re.match(rf"^\s*{re.escape(fence[1])}\s*$", lines[i]):
                i += 1
            i += 1
            text = "\n".join(lines[start:i])
            asset = _ASSET.search(text)
            if fence[2] == "evowiki-image":
                out.append(("image", start, i, ""))
            elif asset is not None or fence[2] == "evoui":
                out.append(("interactive", start, i, asset[1] if asset else ""))
            else:
                out.append(("code", start, i, ""))
        elif re.match(r"^\s*\$\$", line):
            if not re.search(r"\$\$.+\$\$", line):
                while i < len(lines) and "$$" not in lines[i]:
                    i += 1
                i += 1
            out.append(("math", start, i, ""))
        elif line.lstrip().startswith("|") and i < len(lines) and re.match(r"^\s*\|?\s*:?-+", lines[i]):
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                i += 1
            out.append(("table", start, i, ""))
        elif _IMAGE.match(line):
            out.append(("image", start, i, ""))
    return out


def taught_sections(page: Page) -> list[tuple[str, str, str]]:
    """What is taught: the written sections in order, without the page's own test."""
    return [(s.id, s.heading, page.texts[s.id].body) for s in page.outline.sections
            if s.role is not SectionRole.CHECK and s.id in page.texts and page.texts[s.id].body.strip()]


def text_version(page: Page) -> str:
    text = "\0".join([LECTURE_PROMPT_VERSION, *(part for section in taught_sections(page) for part in section)])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def current_lecture(page: Page) -> list[LectureBeat] | None:
    """The page's talk, None when it has none for its present text."""
    if page.lecture is None or page.lecture.text_version != text_version(page):
        return None
    return list(page.lecture.beats)


def lecture_request(title: str, goal: str, page: Page, *, user_id: str,
                    screen: Callable[[str], str] = lambda _id: "") -> tuple[LLMRequest, Mapping[str, str]]:
    """The call, and the Markdown of each page block by the number the notes give it. `screen`: what a
    stored interactive shows (its render check's readings)."""
    blocks: dict[str, str] = {}
    count: Counter[str] = Counter()
    notes = []
    for sid, heading, body in taught_sections(page):
        lines, out, at = body.split("\n"), [], 0
        for kind, start, end, ref in page_blocks(body):
            count[kind] += 1
            number = f"{KIND_NAMES[kind]}{count[kind]}"
            blocks[number] = "\n".join(lines[start:end])
            out += lines[at:start]
            if kind == "interactive":
                out.append(f"【{number}】（他能在上面动手。屏幕上：{screen(ref) or '内容见上下文'}）")
            else:
                out += [f"【{number}】", *lines[start:end]]
            at = end
        notes.append(f"<section id=\"{sid}\" heading=\"{heading}\">\n" + "\n".join([*out, *lines[at:]]).strip() + "\n</section>")
    prompt = (f"页面：{title}\n他学这一页是为了：{goal}\n\n备课笔记：\n" + "\n\n".join(notes)
              + "\n\n把这节课讲给他听，按顺序写出每一步。")
    return LLMRequest(purpose=LECTURE_PURPOSE, prompt_version=LECTURE_PROMPT_VERSION,
                      subject=f"user:{user_id}", system=SYSTEM, prompt=prompt), blocks


class _Writing:
    """One talk at a time per page in this process."""

    def __init__(self) -> None:
        self.lock = threading.Lock()


_WRITING: WeakValueDictionary[tuple[str, str], _Writing] = WeakValueDictionary()
_WRITING_GUARD = threading.Lock()


def _on_board(written: str, block: str) -> str:
    """What the step puts on the board: the teacher's writing, then the page's block — once, when the
    writing already copies it."""
    def bare(text: str) -> str:
        return re.sub(r"[\s$]", "", text)
    if block.lstrip().startswith("$$"):      # a whole formula: 「y=2x」 is not on the board with 「y=2x+1」
        spans = [a or b for a, b in re.findall(r"\$\$(.+?)\$\$|\$([^$\n]+)\$", written, re.DOTALL)]
        copied = bare(block) in {bare(x) for x in (*spans, *written.splitlines(), written)}
    else:
        copied = bare(block) in bare(written)
    if block and copied:
        return written
    return "\n\n".join(x for x in (written, block) if x)


def _taught(reply: LectureReply, page: Page, blocks: Mapping[str, str], version: str) -> Lecture:
    known = [sid for sid, _, _ in taught_sections(page)]
    beats: list[LectureBeat] = []
    for b in reply.beats:
        block = blocks.get(b.show.strip().strip("【】"), "")
        if b.show.strip() and not block:
            log.warning("Lecture step %d shows an unknown block; said without it: %r", len(beats) + 1, b.show[:40])
        section = b.section if b.section in known else beats[-1].section if beats else known[0]
        beats.append(LectureBeat(section=section, say=b.say.strip(), point=b.point.strip(),
                                 board=_on_board(b.board.strip(), block)))
    return Lecture(text_version=version, beats=tuple(beats))


def write_lecture(repo: Repo, gateway: CountingGateway | None, user_id: str, page_id: str, *,
                  now: datetime, new_id: Ids, screen: Callable[[str], str] = lambda _id: "",
                  on_written: Callable[[], None] = lambda: None) -> list[LectureBeat]:
    """The page's talk, written now unless it has one for its present text (then `on_written`). A second
    click while it is being written waits for it. Unknown page → LookupError (404); nothing written on it →
    WikiInvalid (422); its text changed during the call → WikiConflict (409)."""
    with _WRITING_GUARD:
        writing = _WRITING.setdefault((user_id, page_id), _Writing())
    with writing.lock:
        return _write_lecture(repo, gateway, user_id, page_id, now=now, new_id=new_id, screen=screen,
                              on_written=on_written)


def _write_lecture(repo: Repo, gateway: CountingGateway | None, user_id: str, page_id: str, *, now: datetime,
                   new_id: Ids, screen: Callable[[str], str], on_written: Callable[[], None]) -> list[LectureBeat]:
    snap = repo.load(user_id)
    rec = writable_page(snap, page_id)
    if rec.page is None or not taught_sections(rec.page):
        raise WikiInvalid("这一页还没有正文")
    if (beats := current_lecture(rec.page)) is not None:
        return beats
    request, blocks = lecture_request(rec.title, rec.goal, rec.page, user_id=user_id, screen=screen)
    reply, _ = require(gateway, user_id).call("generator", request, LectureReply)
    lecture = _taught(reply, rec.page, blocks, text_version(rec.page))
    for attempt in range(1, COMMIT_TRIES + 1):
        try:
            _save(repo, snap, rec, lecture, now, new_id)
            break
        except WikiConflict:          # 「学完」 or a fold meanwhile: the paid talk still fits the same text
            if attempt == COMMIT_TRIES:
                raise
            snap = repo.load(user_id)
            rec = writable_page(snap, page_id)
            if rec.page is None or text_version(rec.page) != lecture.text_version:
                raise
    on_written()
    return list(lecture.beats)


def _save(repo: Repo, snap: Snapshot, rec: PageRecord, lecture: Lecture, now: datetime, new_id: Ids) -> None:
    assert rec.page is not None
    rec = rec.model_copy(update={"page": rec.page.model_copy(update={"lecture": lecture})})
    repo.commit(snap, Commit(wiki=[WikiEvent(event_id=new_id("wev"), ts=now,
                                             body=PageSaved(record=rec, action=ACTION))]))
