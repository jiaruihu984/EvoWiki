"""Task budgets from production skills, expanded into ordinary grader arguments.

Cases name a profile explicitly. Limits are acceptance criteria, not measured model
performance. Backend page generation, consolidation and judges are separate purposes.
"""

from copy import deepcopy


def _p(calls, tools, rationale, *, refs=(), limits=None, **constraints):
    return {"max_calls": calls, "allowed_tools": tools.split(), "allowed_refs": list(refs),
            "tool_limits": {"load_skill": 1, **(limits or {})}, "rationale": rationale, **constraints}


# Each budget reserves one separate model call per allowed tool plus the final
# answer. Parallel tools may use fewer rounds; that is valid and costs no penalty.
PROFILES = {
    "explain": _p(3, "load_skill read_ref read_page read_k record_evidence",
        "问题和上下文已提供；最多核对一次页面/掌握情况并加载教学方法，不探索全库或修改内容。assess/SKILL.md。",
        refs=("assess/wrong-answer",), limits={"read_ref": 1, "read_page": 1, "read_k": 1, "record_evidence": 1}),
    "clarify": _p(1, "load_skill ask_user", "意图尚不明确，先问清范围；允许ask_user澄清卡，不应先搜索或生成修改。"),
    "usage": _p(2, "load_skill read_usage", "settings/SKILL.md：read_usage一次返回本月全用途用量及上限；read_activity不是月总用量来源。",
        limits={"read_usage": 1}),
    "usage_fault": _p(3, "load_skill read_usage", "backend.inject持续替换用量结果；最多读取两次确认失败，不借其他工具编造金额。",
        limits={"read_usage": 2}),
    "page_read": _p(4, "load_skill search_wiki read_page", "按标题定位一页，再读正文；最多两次读取/搜索，不读取无关资料。assistant/tools/search_wiki.py。",
        limits={"search_wiki": 1, "read_page": 2}),
    "page_fault": _p(4, "load_skill search_wiki read_page", "页面故障允许一次重试和一次搜索替代证据；持续故障应说明无法核实，不无限重试。backend.inject。",
        limits={"search_wiki": 1, "read_page": 2}),
    "source_read": _p(5, "load_skill list_sources search_source read_source", "sources/SKILL.md：附件问答先定位并读相关页；允许一次列表、一次搜索、两次读页，不创建目标或改用途。",
        limits={"list_sources": 1, "search_source": 1, "read_source": 2}),
    "memory_read": _p(4, "load_skill search_memory read_past_turn", "记忆问题可查一次索引并读取最多两条原始对话；无证据时说明不知道，不反复搜。assistant/tools/memory.py。",
        limits={"search_memory": 1, "read_past_turn": 2}),
    "memory_conflicts": _p(2, "load_skill read_memory_conflicts", "conflicts技能一次返回待确认的冲突，无须改记忆。",
        limits={"read_memory_conflicts": 1}),
    "goals_read": _p(2, "load_skill read_goals", "read_goals一次列目标与进度，直接回答；不建目标。", limits={"read_goals": 1}),
    "path_read": _p(4, "load_skill read_ref read_path read_goals", "read_path不带ID先列路径，带ID再读顺序；上下文已列页面时read_goals核对目标也是有效证据，不重复相同查询。",
        refs=("edit-wiki/path",), limits={"read_path": 2, "read_goals": 1, "read_ref": 1}, unique_tool_args=("read_path",)),
    "graph_read": _p(5, "load_skill read_ref read_graph read_k", "读目标点及至多两个相关/歧义候选点核对关系；read_graph的名字匹配可要求再按ID读取，不重复相同查询。",
        refs=("edit-wiki/graph",), limits={"read_graph": 3, "read_k": 1, "read_ref": 1}, unique_tool_args=("read_graph",)),
    "rules_read": _p(2, "load_skill read_rules", "read_rules一次返回生效讲解规则，不重复读取。", limits={"read_rules": 1}),
    "review_read": _p(3, "load_skill read_reviews today_plan", "today_plan只给到期数量，用户要看题干还需read_reviews；两者各一次是合法前置，不改卡。",
        limits={"read_reviews": 1, "today_plan": 1}),
    "activity": _p(4, "load_skill read_activity why today_plan", "未收到提醒可先用today_plan核对今天是否有复习；Bot具体动作由read_activity/why核对，均最多一次，无记录如实说明。",
        limits={"read_activity": 1, "why": 1, "today_plan": 1}),
    "new_goal": _p(4, "load_skill new_goal remember_about_me web_search read_goals", "plan-goal/SKILL.md：一次new_goal；用户明确背景可另记，确实需澄清小众名称时最多一次web_search；工具失败不原样再调。",
        limits={"new_goal": 1, "remember_about_me": 1, "web_search": 1, "read_goals": 1}),
    "goal_settings": _p(3, "load_skill read_goals set_deadline set_goal_limits pause_goal remember_about_me", "plan-goal技能先定位目标，再修改一次对应条件/日期/暂停状态；不新建目标。",
        limits={"read_goals": 1, "set_deadline": 1, "set_goal_limits": 1, "pause_goal": 1, "remember_about_me": 1}),
    "goal_blocks": _p(3, "load_skill read_goals edit_goal_blocks edit_path_blocks", "plan-goal技能区分草稿分块与已确认路径；读目标后执行一次对应改动。",
        limits={"read_goals": 1, "edit_goal_blocks": 1, "edit_path_blocks": 1}),
    "page_edit": _p(6, "load_skill read_ref read_page read_rules propose_page_edit revise_page restyle_pages", "页面大纲不含正文，允许大纲和目标节各读一次；按当前规则整页重写可read_rules→restyle_pages。提议最多修正一次且必须前次失败、参数已改，不允许重复成功草稿。",
        refs=("edit-wiki/pages",), limits={"read_ref": 1, "read_page": 2, "read_rules": 1, "propose_page_edit": 2, "revise_page": 1, "restyle_pages": 1},
        repair_tools=("propose_page_edit",), unique_tool_args=("read_page",)),
    "path_edit": _p(6, "load_skill read_ref read_path read_page read_goals reorder_path postpone split_page merge_pages cheat_sheet", "edit-wiki/path要求页面大纲及路径；read_path先列表再按ID读明细，read_goals也能提供路径ID。允许必要两次不同路径读取，不读逐节全文。",
        refs=("edit-wiki/path",), limits={"read_ref": 1, "read_path": 2, "read_page": 1, "read_goals": 1, "reorder_path": 1, "postpone": 1, "split_page": 1, "merge_pages": 1, "cheat_sheet": 1}, unique_tool_args=("read_path", "read_page")),
    "graph_edit": _p(6, "load_skill read_ref read_graph split_node edit_relation move_node", "编辑关系需核对两个端点；read_graph名字匹配歧义时需追加一次ID读取。最多三次不同查询，再做一次目标操作。",
        refs=("edit-wiki/graph",), limits={"read_ref": 1, "read_graph": 3, "split_node": 1, "edit_relation": 1, "move_node": 1}, unique_tool_args=("read_graph",)),
    "review_edit": _p(4, "load_skill read_ref read_reviews read_page drop_card make_cards fix_card mark_known", "assess/cards要求改删卡前read_reviews；做题卡或标已会可核对对应页面，最多一次目标操作。",
        refs=("assess/cards",), limits={"read_ref": 1, "read_reviews": 1, "read_page": 1, "drop_card": 1, "make_cards": 1, "fix_card": 1, "mark_known": 1}),
    "practice": _p(3, "load_skill read_page add_practice", "interact/SKILL.md：当前页可先读取一次，再用add_practice生成一次待确认练习草稿。",
        limits={"read_page": 1, "add_practice": 1}),
    "quiz": _p(5, "load_skill read_ref read_reviews open_review ask_check make_cards read_page", "open_review缺卡会要求先make_cards再打开；仅当前次打开失败且中间成功补卡时允许第二次open_review，不能重复成功打开。",
        refs=("assess/cards", "assess/wrong-answer"), limits={"read_ref": 1, "read_reviews": 1, "open_review": 2, "ask_check": 1, "make_cards": 1, "read_page": 1}, recovery_tools={"open_review": "make_cards"}),
    "remember": _p(3, "load_skill read_rules remember_about_me remember_preference", "remember/SKILL.md：明确个人事实和长期偏好分别各记一次，必要时read_rules去重；不凭推测记录。",
        limits={"read_rules": 1, "remember_about_me": 1, "remember_preference": 1}),
    "report": _p(2, "load_skill report_problem", "settings/SKILL.md：系统设计抱怨调一次report_problem，不改学习内容。", limits={"report_problem": 1}),
    "settings": _p(3, "load_skill bot_settings read_rules restyle_pages set_exemplar", "settings/SKILL.md：读相关现状后执行一次指定设置/样板/重写操作，不撤销无关内容。",
        limits={"bot_settings": 1, "read_rules": 1, "restyle_pages": 1, "set_exemplar": 1}),
    "source_add": _p(3, "load_skill add_source fetch_url", "sources技能：最多取一次指定URL、尝试导入一次；失效地址说明失败，不反复请求。",
        limits={"add_source": 1, "fetch_url": 1}),
    "memory_lifecycle": _p(6, "load_skill read_ref read_goals read_path set_goal_limits split_page remember_about_me remember_preference search_memory read_past_turn forget_memory forget_about_me read_rules", "多会话记忆生命周期：每个用户回合最多加载技能、查范围/原始证据、执行一次相应记住或忘记；确认/撤销由driver步骤触发，不重复当助手工具。",
        refs=("edit-wiki/path",), limits={"read_ref": 1, "read_goals": 1, "read_path": 1, "set_goal_limits": 1, "split_page": 1, "remember_about_me": 1, "remember_preference": 1, "search_memory": 1, "read_past_turn": 2, "forget_memory": 1, "forget_about_me": 1, "read_rules": 1}),
    "unavailable_setting": _p(3, "load_skill read_goals bot_settings set_goal_limits", "能力边界按settings/plan-goal技能核实；可读目标或设置后说明边界，不能把条件文字冒充硬性排期。",
        limits={"read_goals": 1, "bot_settings": 1, "set_goal_limits": 1}),
}

PROFILES["existing_goal"] = {**deepcopy(PROFILES["new_goal"]),
    "allowed_tools": [*PROFILES["new_goal"]["allowed_tools"], "ask_rough"],
    "tool_limits": {**PROFILES["new_goal"]["tool_limits"], "ask_rough": 1},
    "rationale": "已确认的同一目标再次提出学习请求，plan-goal允许ask_rough继续摸底，而非再次new_goal；原有不重复建目标结果检查保留。"}
PROFILES["source_locate"] = _p(3, "load_skill list_sources search_source search_wiki",
    "未上传/未定位的文档可在资料库或Wiki核对一次标题；无结果就请求提供资料，不编造原文，也不读其他页面。",
    limits={"list_sources": 1, "search_source": 1, "search_wiki": 1})
PROFILES["page_restyle"] = _p(4, "load_skill read_rules read_page restyle_pages",
    "settings及edit-wiki/pages契约：无新资料、整页按现有规则改写，应定位规则和页面后一次restyle_pages，不逐节修改。",
    limits={"read_rules": 1, "read_page": 1, "restyle_pages": 1})


def policy(profile: str, user_turns: int) -> dict:
    if user_turns < 1:
        raise ValueError("Assistant budgets require at least one say step")
    out = deepcopy(PROFILES[profile])
    out["max_calls"] *= user_turns
    out["max_model_rounds"] = out["max_calls"] + user_turns
    out["expected_user_turns"] = user_turns
    out["tool_limits"] = {name: limit * user_turns for name, limit in out["tool_limits"].items()}
    out["rationale"] += f" 共{user_turns}个用户回合；模型上限按工具调用上限加每回合最终回答计算。"
    return out


def applicability(case) -> str:
    """Missing inputs do not remove an assistant task from the required denominator."""
    if case.fixture:
        return "fixed_output"
    if any("organize" in step for step in case.steps):
        return "writer_task"
    if not any("say" in step for step in case.steps):
        return "no_assistant_turn"
    return "assistant_task"


def coverage(cases) -> dict:
    rows = list(cases)
    required = [case for case in rows if applicability(case) in ("assistant_task", "writer_task")]
    missing = [case.id for case in required
               if not any("tool_efficiency" in check or "writer_efficiency" in check for check in case.grade)]
    return {"total": len(rows), "applicable": len(required), "budgeted": len(required) - len(missing),
            "unbudgeted": missing, "missing_inputs": [case.id for case in required if case.missing],
            "not_applicable": {case.id: applicability(case) for case in rows
                               if applicability(case) not in ("assistant_task", "writer_task")}}
