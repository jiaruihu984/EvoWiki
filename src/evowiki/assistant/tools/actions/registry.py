"""The action tools of one turn."""

from typing import Any

from pydantic import BaseModel

from evowiki.actions.ledger import SPLIT_FRESH
from evowiki.assistant.contracts import PRACTICE_ROUTE
from evowiki.assistant.tools.actions.card_tools import AddSourceTool, CancelCardTool, UndoTool
from evowiki.assistant.tools.actions.common import ActionDeps, _ActionTool
from evowiki.assistant.tools.actions.goal_tools import (
    EditReadingArgs,
    MarkSourceUseArgs,
    NewGoalArgs,
    _edit_reading,
    _mark_source_use,
    _new_goal,
)
from evowiki.assistant.tools.actions.memory_tools import (
    ForgetMemoryArgs,
    ReportProblemTool,
    _forget_memory,
)
from evowiki.assistant.tools.actions.page_tools import (
    CheatSheetArgs,
    EditRelationArgs,
    IllustrateSectionArgs,
    MarkKnownArgs,
    MergePagesArgs,
    MoveNodeArgs,
    SplitNodeArgs,
    SplitPageArgs,
    WritePageArgs,
    _cheat_sheet,
    _edit_relation,
    _illustrate_section,
    _mark_known,
    _merge_pages,
    _move_node,
    _split_node,
    _split_page,
    _write_page,
)
from evowiki.assistant.tools.actions.practice_tools import (
    AddPracticeArgs,
    DeadlineArgs,
    EditGoalBlocksArgs,
    EditPathBlocksArgs,
    GoalLimitsArgs,
    PauseGoalArgs,
    PostponeArgs,
    ReorderArgs,
    _add_practice,
    _deadline,
    _edit_goal_blocks,
    _edit_path_blocks,
    _goal_limits,
    _pause_goal,
    _postpone,
    _reorder,
)
from evowiki.assistant.tools.actions.pref_tools import (
    BotSettingsArgs,
    RestyleArgs,
    SetExemplarArgs,
    _bot_settings,
    _restyle,
    _set_exemplar,
)
from evowiki.assistant.tools.actions.review_tools import (
    DropCardArgs,
    FixCardArgs,
    MakeCardsArgs,
    PostponeReviewsArgs,
    _drop_card,
    _fix_card,
    _make_cards,
    _postpone_reviews,
)
from evowiki.assistant.tools.grounding import Grounded
from evowiki.assistant.tools.revise import RevisePageTool


def build_action_tools(deps: ActionDeps) -> list[Any]:
    """Every action tool of one turn. The ones that take effect at once
    are `Grounded`, except report_problem, whose `quote` is the same check."""
    def draft(name: str, desc: str, args: type[BaseModel], build, mode="draft"):
        tool = _ActionTool(deps, name, desc, args, build, mode=mode)
        return tool if mode == "draft" else Grounded(tool)
    return [
        draft("split_page", "一页太笼统时拆成几页更细的，在路径里替换原页（原页留在 Wiki）。用户明说要"
              "拆（或说太笼统、帮我拆解）时用。拆分只需页面大纲和路径，不必读各段全文；"
              "读全文是为了引用或讲解内容。返回草稿，用户可调整页面再确认。" + SPLIT_FRESH + "。",
              SplitPageArgs, _split_page),
        draft("merge_pages", "几页合成一页：新页写完后原页进回收站。返回草稿，用户确认后才做。",
              MergePagesArgs, _merge_pages),
        draft("add_practice", "给已写好的一页加练习题 / 记忆卡 / 动手交互（写进页面的草稿。"
              + PRACTICE_ROUTE +
              "给某节配示意图用 illustrate_section）：现在就生成并检查，草稿直接显示在页面里可试做，用户确认后才加进页面。",
              AddPracticeArgs, _add_practice),
        draft("illustrate_section", "给页面指定这一节配图、画示意图或把图画进页面。先 read_page 确认 "
              "section_id；生成只改这一节的配图修订草稿，用户确认后才应用，可撤销。"
              "不要在聊天或 propose_page_edit 里拼字符图。",
              IllustrateSectionArgs, _illustrate_section),
        draft("write_page", "写一页新页面（可以围绕图谱里或只在笔记里出现的点）；给 path_id 就放进那条路径。",
              WritePageArgs, _write_page),
        draft("cheat_sheet", "把几页或一条路径总结成一页速查：每个点一两行、公式、一个例子。",
              CheatSheetArgs, _cheat_sheet),
        draft("reorder_path", "用户要调整学习顺序时：把给出的页放到最前面（按给的顺序），其余保持原顺序。",
              ReorderArgs, _reorder),
        draft("postpone", "把路径上某几页往后放。", PostponeArgs, _postpone),
        draft("set_deadline", "给目标设考试 / 截止日期：复习间隔压到考前；路径顺序不变。",
              DeadlineArgs, _deadline),
        draft("new_goal", "开一个新学习目标：用户说想学一个新东西或读懂一份资料时用。先根据目标拆解学习路径，"
              "返回分块草稿（卡片上每行一块，用户可以拖动、去掉、加一块再确认；确认后按需要做摸底或直接开始）。"
              "goal 写用户的原话（附了资料时可以空），他为这个目标说过的其他原话（条件、基础）逐句放进 words；"
              "附了资料时把资料 id 放进 source_ids，他说了怎么用才填 use；先用 web_search 查过这个领域时把要点放进 notes。"
              "结果里有分块和写回复用的几句（开头、提醒、主线、从哪里开始、问题）。", NewGoalArgs, _new_goal),
        draft("edit_goal_blocks", "改这次会话里还没确认的分块草稿（已确认的目标用 edit_path_blocks）："
              "用户说哪几块合并、哪块不学、改名、加一块、调顺序、改分级、把某个小主题挪到另一块时用，"
              "他回答了分块时问的问题、要换排法时也用；他改了这个目标的条件（时间、形式）时给 limits。"
              "合并用 merge（保留两块内容，不要用改名加删除代替）。按顺序给出改动，块用草稿里的名字指；"
              "返回一张新的分块草稿（旧的那张作废）和改了什么。",
              EditGoalBlocksArgs, _edit_goal_blocks),
        draft("edit_reading", "改这次会话里还没确认的带读草稿的分段：相邻几段合成一段、某一段不读、"
              "恢复一段不读的；段用草稿里的编号指。要先补的东西用 edit_goal_blocks 改。",
              EditReadingArgs, _edit_reading),
        draft("set_goal_limits", "改一个已经开始的大目标的条件：他说时间、形式变了（例如「不急了」「只用 Windows」）"
              "时用；给出改完以后的全部条件。条件只是一段文字，以后拆块时参考，不限制每天学或写几页。"
              "还没确认的分块草稿用 edit_goal_blocks 的 limits。直接生效，可撤销。",
              GoalLimitsArgs, _goal_limits, "settings"),
        draft("edit_path_blocks", "改已经确认的目标的学习路径：合并、删一块、改名、加一块、调顺序（从某块开始即移到第 1 位）。"
              "合并用 merge，保留原来的内容；不能用改名加删除代替合并。马上生效，可撤销。"
              "还没确认的分块草稿用 edit_goal_blocks。", EditPathBlocksArgs, _edit_path_blocks, "settings"),
        draft("pause_goal", "暂停（paused=true）或继续（false）一个目标：暂停后不再空闲写它的页、"
              "不提「目标搁置」，复习照常。", PauseGoalArgs, _pause_goal),
        draft("split_node", "他要求把图谱里的一个点拆细时用。他说了拆成什么就写 parts；没说就不写，确认后由模型决定怎么拆，可能判断它不用再拆。", SplitNodeArgs, _split_node),
        draft("edit_relation", "去掉 / 加上 / 改一条图谱关系（如用户说「A 不需要 B」）。加的关系是"
              "用户的、未核实的软顺序。", EditRelationArgs, _edit_relation),
        draft("mark_known", "用户说「这个我早会了」：出一张草稿，他确认后才记成他说会了（路径上会显示可以跳过，路径本身不改），"
              "随后出一道确认题，答错就撤回。", MarkKnownArgs, _mark_known),
        draft("move_node", "把一个点挪到另一个上级下面（可以同时属于两个）。", MoveNodeArgs, _move_node),
        draft("make_cards", PRACTICE_ROUTE + "给一页的几段做复习卡（回想提示 cue 和答案 answer，和 / 或你写好的确认题 check）。",
              MakeCardsArgs, _make_cards, "auto"),
        draft("fix_card", "按用户的意见改一张有问题的复习卡：新的提示和答案，或新的题，由你写在参数里。",
              FixCardArgs, _fix_card, "auto"),
        draft("drop_card", "不再出某张复习卡。", DropCardArgs, _drop_card, "auto"),
        draft("postpone_reviews", "把到期的复习往后推几天（只改到期日，不改遗忘模型）。",
              PostponeReviewsArgs, _postpone_reviews, "auto"),
        draft("restyle_pages", "他要已经写好的页面也照一条讲解规则改（如「把以前的数学页都改成这样」）时用："
              "列出按旧规则写的、这条规则适用的页面，出一张草稿，他确认后这些页下次打开时"
              "重写。新记下的规则本身不会改旧页面。他没点名哪一条（「按我现在的规则改一遍」）就用他自己定的最新一条，这一轮就出草稿，不反问。",
              RestyleArgs, _restyle),
        draft("forget_memory", "他要忘掉一件事（「忘掉我家猫叫年糕」「别再提蓝鲸计划」）时用：按 keywords 找出记忆里提到它的"
              "内容和等确认的卡片，出一张草稿列出来，他确认后不再被想起、也不再整理进记忆，可撤销。keywords 写能认出这件事的"
              "词（「年糕」）。本页改约定保留历史。用户确认这张卡后才生效。", ForgetMemoryArgs, _forget_memory),
        CancelCardTool(deps),
        draft("bot_settings", "改 Bot 设置：「今天别提醒了」「卡少一点」「新建页面先问我」。审批级别"
              "只能改得更严。直接生效，可撤销。", BotSettingsArgs, _bot_settings, "settings"),
        draft("mark_source_use", "记下一份附件 / 资料的用处：用户说这是往年题、真题 → exam；只想收进资料、"
              "先存着以后学 → learn。要按它学或读懂它是开目标，用 new_goal。直接记下，不用确认。",
              MarkSourceUseArgs, _mark_source_use, "auto"),
        draft("set_exemplar", "把一页设为样板页：以后写新页面照着它的写法。用户说「把这页设为样板页」"
              "「以后都照这页的样子写」时用；省略参数=他现在打开的这一页，他自己的笔记要先发到聊天里再给"
              " source_id。最多 3 个样板页。直接生效，可撤销。", SetExemplarArgs, _set_exemplar,
              "settings"),
        ReportProblemTool(deps),
        Grounded(UndoTool(deps)),
        Grounded(AddSourceTool(deps)),
        RevisePageTool(deps),
    ]
