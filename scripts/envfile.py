"""The one reader of a .env file for the scripts, standard library only, so the launcher needs no
package to read its configuration. The grammar is python-dotenv's (the backend reads .env with
python-dotenv): `export KEY=v`, inline `# comments`, single and double quotes (and their escapes)
mean the same everywhere. Values are literal: no `${VAR}` interpolation. Scripts import it as a
sibling (`from envfile import read_env_file`); scripts in a subdirectory put scripts/ on sys.path.

`parse_stream` follows python-dotenv 1.2.4's `dotenv/parser.py`:
Copyright (c) 2014, Saurabh Kumar (python-dotenv), 2013, Ted Tieken (django-dotenv-rw),
2013, Jacob Kaplan-Moss (django-dotenv). BSD-3-Clause: redistribution and use in source and binary
forms, with or without modification, are permitted provided that redistributions retain this
copyright notice, this list of conditions and the disclaimer; neither the names of the copyright
holders nor contributors may be used to endorse derived products without permission. THIS SOFTWARE
IS PROVIDED "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES ARE DISCLAIMED."""

import codecs
import os
import re
import urllib.request
from collections.abc import Iterator, Mapping, MutableMapping
from io import StringIO
from pathlib import Path
from typing import IO, NamedTuple
from urllib.parse import urlsplit

_newline = re.compile(r"(\r\n|\n|\r)")
_multiline_whitespace = re.compile(r"\s*", re.MULTILINE)
_whitespace = re.compile(r"[^\S\r\n]*")
_export = re.compile(r"(?:export[^\S\r\n]+)?")
_single_quoted_key = re.compile(r"'([^']+)'")
_unquoted_key = re.compile(r"([^=\#\s]+)")
_equal_sign = re.compile(r"(=[^\S\r\n]*)")
_single_quoted_value = re.compile(r"'((?:\\.|[^'\\])*)'", re.DOTALL)
_double_quoted_value = re.compile(r'"((?:\\.|[^"\\])*)"', re.DOTALL)
_unquoted_value = re.compile(r"([^\r\n]*)")
_comment = re.compile(r"(?:[^\S\r\n]*#[^\r\n]*)?")
_end_of_line = re.compile(r"[^\S\r\n]*(?:\r\n|\n|\r|$)")
_rest_of_line = re.compile(r"[^\r\n]*(?:\r|\n|\r\n)?")
_double_quote_escapes = re.compile(r"\\[\\'\"abfnrtv]")
_single_quote_escapes = re.compile(r"\\[\\']")


class Original(NamedTuple):
    string: str
    line: int


class Binding(NamedTuple):
    key: str | None
    value: str | None
    original: Original
    error: bool


class _Error(Exception):
    pass


class _Reader:
    def __init__(self, stream: IO[str]) -> None:
        self.string = stream.read().removeprefix("﻿")
        self.chars, self.line = 0, 1
        self.mark_chars, self.mark_line = 0, 1

    def has_next(self) -> bool:
        return self.chars < len(self.string)

    def set_mark(self) -> None:
        self.mark_chars, self.mark_line = self.chars, self.line

    def get_marked(self) -> Original:
        return Original(self.string[self.mark_chars:self.chars], self.mark_line)

    def peek(self, count: int) -> str:
        return self.string[self.chars:self.chars + count]

    def read_regex(self, regex: re.Pattern[str]) -> tuple[str, ...]:
        match = regex.match(self.string, self.chars)
        if match is None:
            raise _Error("pattern not found")
        text = self.string[match.start():match.end()]
        self.chars += len(text)
        self.line += len(_newline.findall(text))
        return match.groups()


def _decode_escapes(regex: re.Pattern[str], string: str) -> str:
    return regex.sub(lambda m: codecs.decode(m.group(0), "unicode-escape"), string)


def _parse_key(reader: _Reader) -> str | None:
    char = reader.peek(1)
    if char == "#":
        return None
    (key,) = reader.read_regex(_single_quoted_key if char == "'" else _unquoted_key)
    return key


def _parse_value(reader: _Reader) -> str:
    char = reader.peek(1)
    if char == "'":
        (value,) = reader.read_regex(_single_quoted_value)
        return _decode_escapes(_single_quote_escapes, value)
    if char == '"':
        (value,) = reader.read_regex(_double_quoted_value)
        return _decode_escapes(_double_quote_escapes, value)
    if char in ("", "\n", "\r"):
        return ""
    (part,) = reader.read_regex(_unquoted_value)
    return re.sub(r"\s+#.*", "", part).rstrip()


def _parse_binding(reader: _Reader) -> Binding:
    reader.set_mark()
    try:
        reader.read_regex(_multiline_whitespace)
        if not reader.has_next():
            return Binding(None, None, reader.get_marked(), False)
        reader.read_regex(_export)
        key = _parse_key(reader)
        reader.read_regex(_whitespace)
        value: str | None = None
        if reader.peek(1) == "=":
            (equal_sign,) = reader.read_regex(_equal_sign)
            # `KEY= # comment` is empty; `KEY=#value` keeps the `#`
            value = "" if len(equal_sign) > 1 and reader.peek(1) == "#" else _parse_value(reader)
        reader.read_regex(_comment)
        reader.read_regex(_end_of_line)
        return Binding(key, value, reader.get_marked(), False)
    except _Error:
        reader.read_regex(_rest_of_line)
        return Binding(None, None, reader.get_marked(), True)


def parse_stream(stream: IO[str]) -> Iterator[Binding]:
    reader = _Reader(stream)
    while reader.has_next():
        yield _parse_binding(reader)


def read_env_file(path: Path, *, missing_ok: bool = False) -> dict[str, str]:
    """KEY -> value of the file at `path` (a repeated key: the last one wins). A key written without
    `=` is skipped. A missing or unreadable file raises OSError, or gives {} with missing_ok=True."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        if missing_ok:
            return {}
        raise
    return {b.key: b.value for b in parse_stream(StringIO(text)) if b.key and b.value is not None}


def config_problem(raw: bytes) -> tuple[str, dict[str, object]] | None:
    """Where a .env file breaks the strict setup grammar (not UTF-8, an unreadable line, a key
    without `=`, a repeated key) as (message template, values) naming the line and key; None when
    it is clean."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        return "文件不是 UTF-8 编码", {}
    seen: dict[str, int] = {}
    for b in parse_stream(StringIO(text)):
        lead = len(b.original.string) - len(b.original.string.lstrip())
        line = b.original.line + len(_newline.findall(b.original.string[:lead]))
        if b.error:
            return "第 {line} 行无法解析", {"line": line}
        if b.key and b.value is None:
            return "第 {line} 行 {key} 缺少 =", {"line": line, "key": b.key}
        if b.key and b.key in seen:
            return ("{key} 重复出现（第 {first} 行和第 {line} 行）；删除其中一行",
                    {"key": b.key, "first": seen[b.key], "line": line})
        if b.key:
            seen[b.key] = line
    return None


DATABASE_KEYS = ("EVOWIKI_DATABASE_URL", "EVOWIKI_ADMIN_DATABASE_URL")


def launcher_env(file_env: Mapping[str, str], inherited: Mapping[str, str]) -> dict[str, str]:
    """Keep desktop DB selection aligned with migration and backup even under WMI."""
    return {**file_env, **{k: v for k, v in inherited.items() if k.upper() not in DATABASE_KEYS}}


def database_summary(env: Mapping[str, str]) -> str:
    """Only allow literal loopback addresses and numeric ports into logs."""
    target = "unverified"
    try:
        url = urlsplit(env.get("EVOWIKI_DATABASE_URL", ""))
        if (url.scheme in ("postgres", "postgresql") and url.hostname in ("localhost", "127.0.0.1")
                and url.port and url.path.strip("/") and not url.query and not url.fragment):
            target = f"{url.hostname}:{url.port}"
    except ValueError:
        pass
    return f"PostgreSQL: env file (.env), ignoring shell DB URLs | target: {target}"


# Network settings a detached (WMI-started) process does not inherit from this shell.
PROXY_ENV = tuple(name for base in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
                  for name in (base, base.lower()))
NETWORK_ENV = (*PROXY_ENV, "NO_PROXY", "no_proxy", "HF_ENDPOINT", "PLAYWRIGHT_DOWNLOAD_HOST",
               "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def apply_system_proxy(environ: MutableMapping[str, str] = os.environ,
                       system: Mapping[str, str] | None = None) -> None:
    """Fill HTTP(S)_PROXY from the system proxy (Windows Internet settings) when unset, so uv,
    npm, the Playwright downloader and the backend use it; when any proxy is set, NO_PROXY always
    covers the loopback addresses (the launcher and the plugin talk to 127.0.0.1)."""
    system = urllib.request.getproxies() if system is None else system
    for scheme in ("http", "https"):
        name = f"{scheme.upper()}_PROXY"
        if not environ.get(name) and not environ.get(name.lower()) and system.get(scheme):
            environ[name] = system[scheme]
    if not any(environ.get(n) for n in PROXY_ENV):
        return
    have = environ.get("NO_PROXY") or environ.get("no_proxy") or ""
    hosts = [h.strip() for h in have.split(",") if h.strip()]
    value = ",".join([*hosts, *(h for h in LOOPBACK if h not in hosts)])
    environ["NO_PROXY"] = value
    if "no_proxy" in environ:
        environ["no_proxy"] = value
