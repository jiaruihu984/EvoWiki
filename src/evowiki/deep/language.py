"""The frozen page language at each writer/visual model boundary."""
from collections.abc import Sequence

from evowiki.goals.language import Language, language_rule
from evowiki.llm.chat import ChatMessage


def output_rule(language: Language) -> str:
    return (language_rule(language)
            + " This applies to every learner-visible field: headings, body text, lecture narration, "
              "simplification notes, review cues and answers, quiz items and explanations, and all "
              "visual/HTML/EvoUI labels, captions, instructions, feedback, fallback and accessibility text. "
              "Developer instructions and reference examples may use another language; follow their "
              "structure, not their example wording. Preserve machine IDs, placeholders, enum values, "
              "code syntax, formulas and original source quotations.")


def messages_in_language(messages: Sequence[ChatMessage], language: Language) -> tuple[ChatMessage, ...]:
    """The request's messages with the output rule as a trailing per-call footer: the stored
    conversation stays byte-identical across a repair's calls, so its prefix stays cached."""
    return (*messages, ChatMessage(role="user", text=output_rule(language), transient=True))
