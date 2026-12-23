from enum import StrEnum

from evowiki.timeutil import days_between

__all__ = ["Lang", "days_between"]


class Lang(StrEnum):
    EN = "en"
    ZH = "zh"
