"""The default teaching spec (θ_rep,u v1 for a new user): the user's own text, one rule
per point, origin `default`, RSI's to tune (authority `rsi`; the protected ones excepted) — the per-user,
editable layer of the EvoWiki teaching standard. An id keeps its meaning for good (stored specs, logs and
RSI's ledger name it): a rule that took in another one keeps its own id, and the other's is not used again.
Nothing private or tool-specific."""

from evowiki.teach.contracts import PROTECTED_DEFAULTS, SpecItem, SpecScope, TeachingSpec

_DEFAULTS: tuple[tuple[str, SpecScope, str], ...] = (
    # how it is told
    ("d11", "concept", "自然口吻：保持“当面一句一句讲清楚”的节奏，不要把正文压成刻板的定义列表、箭头流程或术语卡。"),
    ("d21", "concept", "去套话与直白标题：小标题自然直白，按内容需要决定是否用问句。出现形式化表达后紧接着用通俗语言解释，但严禁出现“翻译成人话”“说人话就是”“一句话总结”这类套话。"),
    ("d20", "any", "不露系统黑话：正文绝对不出现系统内部词汇（如验收、契约、测试、参数名等）。"),
    ("d13", "any", "衔接先修知识：例子优先复用学习者已掌握的概念和之前学过的页面内容；已确定会的内容一句带过，不确定的先修知识先讲清再用；类比只借用学习者熟悉的事物。"),
    # the opening
    ("d01", "concept", "先给结论，立刻撞墙：开头用一两句自然的话说清核心结论（它是什么、解决什么问题）；紧接着从学习者已经会的普通做法或日常经验讲起，用一个可观察的结果（报错、耗时、输出异常、形状不匹配等）让痛点真实出现，再顺势引出新方法。尽早点出这个知识点最容易让人误解的地方。"),
    # the explanation and its example
    ("d03", "any", "先讲过程，再给术语：新方法、新词或新符号第一次出现时，先顺着上下文说清“它怎么改变了过程、起什么作用”，再给出正式名称。不用陌生术语解释陌生术语；核心术语在行文中自然讲清含义、在例子里的对应位置及易混概念，不要写成刻板的“定义/对应/易混”模板卡。"),
    ("d06", "concept", "最小示例加对照证据：尽早给一个最小但完整的例子，代码必须能独立运行，写明具体输入和预期输出，并顺带点出结果里最值得注意的一处。用一组对照（旧做法和新做法，或对和错）的可观察结果，直接证明新方法到底改变了什么。"),
    ("d08", "concept", "按需拆解与追踪：简单概念直接顺畅讲过，不必强行慢动作拆解。仅当遇到复杂语法、嵌套调用或算法状态变化时，才一次只引入一个新东西（嵌套调用按从里往外的顺序拆），并逐步追踪输入、发生变化的位置、当前状态和输出；涉及核心公式时，把公式、代码变量、数据形状和图示一一对应起来。"),
    ("d12", "any", "合理简化与留钩子：为好懂所做的简化要明确说明“这里是简化理解”，不要强行在当前页塞入超纲的底层细节，而是留一个指向进阶词条或折叠区的提示。"),
    # mistakes, what stays, the test
    ("d17", "concept", "常见错误：讲清初学者最容易踩的坑，说明错在哪里、为什么会这样错。"),
    ("d14", "any", "后置总结：表格、清单和箭头流程只放在具体例子之后，用来对比或复习，不作为主要讲解手段。"),
    ("d10", "concept", "可迁移规则：结尾沉淀一条可迁移的判断规则或思考方式，让学习者能用它去预测新情况。"),
    ("d18", "exercise", "单点确认题：确认题放在页面最后，每题只考本页讲过的一个知识点；本页有几个知识点，就尽量每个都有题考到，已经确定会的除外。每题必须有唯一正确答案，错误选项要对应真实的常见误解。"),
    # pictures and interactives
    ("d15", "concept", "按需可视化：只在空间、顺序、状态变化或数据流需要“看见变化”才能懂时，才使用图示或交互；图注直接点出要观察的变化，表现真实过程，不只靠颜色区分，不加纯装饰元素。"),
    ("d16", "concept", "组件规范：交互只能从已提供的组件库中选择，确保学习者修改一个输入时，结果能跟着变化并说明原因。"),
    # reference cards
    ("d19", "quick", "速查页只给一句直白的结论和直接结果，不展开整条学习路径。"),
)

DEFAULT_ITEMS: tuple[SpecItem, ...] = tuple(
    SpecItem(item_id=item_id, text=text, scope=scope, origin="default", authority="rsi",
             rev_by="system", protected=item_id in PROTECTED_DEFAULTS)
    for item_id, scope, text in _DEFAULTS)


# What a sample page cannot show: what he already knows, only components that exist, how the check
# questions cover the page, no system words, how short a reference card is.
FLOOR_DEFAULTS: frozenset[str] = frozenset({"d13", "d16", "d18", "d19", "d20"})


def untouched(item: SpecItem) -> bool:
    """A default rule neither the user nor RSI has changed."""
    return item.origin == "default" and item.rev == 1 and item.rev_by == "system"


def default_spec() -> TeachingSpec:
    """The default spec alone, as version 1 (default params, no exemplars)."""
    return TeachingSpec(version=1, items=DEFAULT_ITEMS)


def with_current_defaults(spec: TeachingSpec) -> TeachingSpec:
    """A stored spec with the default rules nobody has changed as they are now (their texts are the
    product's, not the user's): in today's order, a retired one gone. A default he removed stays
    removed; one he or RSI changed keeps its text, and it and his own rules follow in their order.
    Who may change a rule (「只由我修改」) is his setting, kept whatever the text is."""
    same = {i.item_id: i for i in spec.items if untouched(i)}
    current = tuple(d.model_copy(update={"helpful": old.helpful, "harmful": old.harmful, "authority": old.authority})
                    for d in DEFAULT_ITEMS if (old := same.get(d.item_id)) is not None)
    return spec.model_copy(update={"items": (
        *current, *(i for i in spec.items if i.item_id not in same))})
