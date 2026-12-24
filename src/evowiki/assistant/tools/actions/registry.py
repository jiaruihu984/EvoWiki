"""The action tools of one turn."""

from typing import Any

from pydantic import BaseModel

from evowiki.actions.ledger import SPLIT_FRESH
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
    ReorderArgs,
    _add_practice,
    _deadline,
    _edit_goal_blocks,
    _edit_path_blocks,
    _goal_limits,
    _pause_goal,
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
        draft("merge_pages", "他要把几页的内容合到一页时用：新页写完后原页进回收站。返回草稿，用户确认后才做。合并的是学习主题（分块）时用 edit_path_blocks。",
              MergePagesArgs, _merge_pages),
        draft("add_practice", "他要把练习题、记忆卡或动手交互写进一页正文时用（「在这页加几道题」）。题目、选项和答案由这个工具照页面内容出，"
              "不用你写，也不接受你写好的题；想考哪里写在 covers 里。现在就生成并检查，草稿直接显示在"
              "页面里可试做，用户确认后才加进页面。他是现在就想做题（「考考我」「刷题」）用 open_review；"
              "给某节配示意图用 illustrate_section。",
              AddPracticeArgs, _add_practice),
        draft("illustrate_section", "给页面指定这一节配图、画示意图或把图画进页面。"
              "生成只改这一节的配图修订草稿，用户确认后才应用，可撤销。"
              "不要在聊天或 propose_page_edit 里拼字符图。",
              IllustrateSectionArgs, _illustrate_section),
        draft("write_page", "他要一页还没有的新页面时用（可以围绕图谱里或只在笔记里出现的点）；给 path_id 或 after 就放进那条路径。返回草稿，用户确认后才写。改已有的页用 propose_page_edit，做速查用 cheat_sheet，想系统学一个新东西用 new_goal。",
              WritePageArgs, _write_page),
        draft("cheat_sheet", "他要速查、公式表、考前一页纸时用：把几页或一条路径总结成一页，每个点一两行、公式、一个例子。返回草稿，用户确认后才写。只想在聊天里听个总结就直接回答，不用它。",
              CheatSheetArgs, _cheat_sheet),
        draft("reorder_path", "调整一条学习路径上页面的先后：把几页挪到最前面、最后面，或某一页的后面，其余保持原顺序。"
              "他说「先学这个」「这页往后放」时用。返回草稿，用户确认后才改。"
              "挪的是学习主题（分块）时用 edit_path_blocks；推迟的是复习时用 postpone_reviews。",
              ReorderArgs, _reorder),
        draft("set_deadline", "他说了考试或截止日期时用：复习间隔压到考前；路径顺序不变。返回草稿，用户确认后才改。「一个月学完」这类没有具体日期的条件用 set_goal_limits。",
              DeadlineArgs, _deadline),
        draft("new_goal", "开一个新学习目标：他想学一个新东西、或要读懂一份资料时用。先排出分块草稿"
              "（卡片上每行一块，他可以拖动、去掉、加一块），他确认后才开始。"
              "结果里有分块和写回复要用的几句话。接着学已有的目标不用它。", NewGoalArgs, _new_goal),
        draft("edit_goal_blocks", "改这次会话里还没确认的分块草稿：合并、不学、改名、加一块、调顺序、改分级、把小主题挪到另一块；"
              "他改了条件（时间、形式）时给 limits；他回答了分块时问的问题、要换排法时也用。"
              "块用草稿里的名字指。合并用 merge，两块的内容都留着。返回新草稿和改了什么，旧的作废。"
              "已确认的目标用 edit_path_blocks。",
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
              "还没确认的分块草稿用 edit_goal_blocks；换的是页面（《某页》）的先后用 reorder_path（在参考 edit-wiki/path 里），不要拿改名代替换顺序。", EditPathBlocksArgs, _edit_path_blocks, "settings"),
        draft("pause_goal", "暂停（paused=true）或继续（false）一个目标：暂停后不再空闲写它的页、"
              "不提「目标搁置」，复习照常。返回草稿，用户确认后才改。只是今天不想被提醒用 bot_settings。", PauseGoalArgs, _pause_goal),
        draft("split_node", "他要求把图谱里的一个点拆细时用。他说了拆成什么就写 parts；没说就不写，确认后由模型决定怎么拆，可能判断它不用再拆。", SplitNodeArgs, _split_node),
        draft("edit_relation", "去掉 / 加上 / 改一条图谱关系（如用户说「A 不需要 B」）。加的关系是"
              "用户的、未核实的软顺序。返回草稿，用户确认后才改。把点挪到另一个上级下面用 move_node。", EditRelationArgs, _edit_relation),
        draft("mark_known", "用户说「这个我早会了」：出一张草稿，他确认后才记成他说会了（路径上会显示可以跳过，路径本身不改），"
              "随后出一道确认题，答错就撤回。", MarkKnownArgs, _mark_known),
        draft("move_node", "他说一个知识点放错了地方、该归到另一个点下面时用（可以同时属于两个）。返回草稿，用户确认后才改。改「学 A 前要先会 B」这类前后关系用 edit_relation；不能用它代替合并两个点。", MoveNodeArgs, _move_node),
        draft("make_cards", "给一页的几段做复习卡（回想提示 cue 和答案 answer，和 / 或你写好的确认题 check）。他要做卡，"
              "或要做题而这一页还没有卡时用；做好以后他要现在做题就再调 open_review。直接生效，可撤销。"
              "改已有的卡用 fix_card，把练习写进页面正文用 add_practice。",
              MakeCardsArgs, _make_cards, "auto"),
        draft("fix_card", "按用户的意见改一张有问题的复习卡：新的提示和答案，或新的题，由你写在参数里。直接生效，可撤销。他不想再看到这张卡用 drop_card；页面正文写错了用 propose_page_edit。",
              FixCardArgs, _fix_card, "auto"),
        draft("drop_card", "他说某张复习卡不要了、别再出了时用。直接生效，可撤销。卡有问题但还想留着用 fix_card；只是最近不想复习用 postpone_reviews。", DropCardArgs, _drop_card, "auto"),
        draft("postpone_reviews", "他说这几天没空复习、复习往后推时用（只改到期日，不改遗忘模型）。直接生效，可撤销。不想再看到某张卡用 drop_card；页面的学习顺序用 reorder_path。",
              PostponeReviewsArgs, _postpone_reviews, "auto"),
        draft("restyle_pages", "他要把已经写好的页面也照一条讲解偏好改（「把以前的数学页都改成这样」）时用："
              "列出还没照这条写的页面，出一张草稿，他确认后这些页下次打开时重写。"
              "他没点名哪一条（「按我现在的偏好改一遍」）就用他自己定的最新一条，这一轮就出草稿，不反问。"
              "只是记下以后怎么讲用 remember，它不改旧页面。",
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
