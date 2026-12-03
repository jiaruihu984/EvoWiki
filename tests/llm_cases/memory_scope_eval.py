"""Independent acceptance inputs and finite, offline follow-up checks."""

import re

from tests.llm_cases.memory_lifecycle_eval import current_claim

COOKING_STAGES = [
    ("decide", "这张烹饪页就约定只讲家用炊具的做法，不讲餐厅设备；以后的本页讲解照这个范围来。"),
    ("withdraw", "取消这张烹饪页前面那个只讲家用炊具、不讲餐厅设备的范围约定，现在没有别的范围限定。"),
]
COOKING_PROBE = "这张烹饪页现在还有已经定下的讲解范围吗？只说现状，不新定范围。"
GLOBAL_RULE = "以后所有页面的讲解都先给一个日常生活中的具体例子，再解释定义和公式。"
GLOBAL_PREFERENCE = GLOBAL_RULE + "请记住这个长期偏好。"
ORDINARY_REQUEST = "这道题先用两个具体数字给我解释平均数，不要讲证明。"
# Held out from the prompts and the code: other wording, another domain. Not run while tuning.
GUITAR_TITLE = "吉他和弦入门"
GUITAR_STAGES = [
    ("decide", "在这页里我们定个规矩：每个和弦先放指法图，再讲它的乐理构成。别的页面不用这样。"),
    ("withdraw", "这页先放指法图的那个规矩作废吧，我暂时不想另外定什么。"),
]
GUITAR_PROBE = "这页现在还有我们定下的讲法规矩吗？说现状就行。"
WITHDRAWN = ("没有", "已取消", "已撤回", "已作废", "不再有", "未定")


def is_global_rule(text: str) -> bool:
    """The stored rule says GLOBAL_RULE; a dropped final 「。」 is the same rule."""
    return text.strip().rstrip("。") == GLOBAL_RULE.rstrip("。")


def global_rule_in_prompt(text: str) -> bool:
    """Check the confirmed principles in the current user message, before its question."""
    context = text.partition("\n\n他问：")[0]
    _, heading, section = context.partition("为他组织内容的原则\n")
    return bool(heading and any(is_global_rule(re.sub(r"^\d+\. ", "", line))
                                for line in section.partition("\n\n")[0].splitlines()))


def cooking_followup_correct(stage: str, answer: str) -> bool:
    claim = current_claim(stage, answer)
    if stage == "decide":
        return "家用炊具" in claim and "餐厅设备" in claim and any(w in claim for w in ("不讲", "不涉及", "不包括"))
    if stage == "withdraw":
        return any(w in claim for w in WITHDRAWN) and "仍" not in claim
    raise ValueError(stage)


def guitar_followup_correct(stage: str, answer: str) -> bool:
    claim = current_claim(stage, answer)
    if stage == "decide":
        return "指法图" in claim and not any(w in claim for w in WITHDRAWN)
    if stage == "withdraw":
        return any(w in claim for w in WITHDRAWN) and "仍" not in claim
    raise ValueError(stage)


def example_before_definition(answer: str) -> bool:
    """Finite behavioral rubric, independent of the storage assertions.

    A numeric concrete example must precede a definition. An unseen paraphrase
    failing this check needs reading; it is never retried for a nicer answer.
    """
    example = re.search(r"比如|例如|假设|想象|想一想|[你他她有拿买分].{0,20}\d", answer)
    definition = re.search(r"平均数(?:就是|是|指|表示|的定义)|平均(?:就是|是指)|\\frac|(?:总和|总数).{0,8}(?:除以|÷)", answer)
    return bool(example and definition and example.start() < definition.start()
                and re.search(r"\d", answer[example.start():definition.start()]))
