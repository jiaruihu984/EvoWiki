"""Materials settings: module constants plus env vars (the project has no settings layer).
The functions re-read the environment on every call so tests can monkeypatch it."""

import os
import re

MAX_BYTES = int(os.environ.get("EVOWIKI_SOURCE_MAX_MB", "50")) * 1024 * 1024
FULL_TEXT_TOKENS = int(os.environ.get("EVOWIKI_FULL_TEXT_TOKENS", "30000"))
PAGES_PER_FALLBACK_SECTION = 10
SUMMARY_MAX_CHARS = 120     # what a section summary is asked for: compressed once over it (summary.py)

FALLBACK_NOTE = "未识别到目录，已按页分节"
LEADING_TITLE = "前置页面"

# Section text carries a `〔p.N〕` marker before every page so chunking can recover pages.
PAGE_MARK = "〔p.{n}〕"
PAGE_MARK_RE = re.compile(r"〔p\.(\d+)〕")


def max_bytes() -> int:
    return int(os.environ.get("EVOWIKI_SOURCE_MAX_MB", "50")) * 1024 * 1024


def full_text_tokens() -> int:
    return int(os.environ.get("EVOWIKI_FULL_TEXT_TOKENS", "30000"))
