import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "envfile.py"
_spec = importlib.util.spec_from_file_location("envfile_under_test", _PATH)
envfile = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(envfile)


def test_reads_comments_export_quotes_and_literals(tmp_path):
    p = tmp_path / ".env"
    p.write_text(
        "# a comment\n"
        "PLAIN=abc\n"
        "export EXPORTED=1\n"
        "INLINE=value # trailing comment\n"
        'DQ="double quoted"\n'
        "SQ='single quoted'\n"
        'HASH="keeps # inside"\n'
        "EMPTY=\n"
        "NOVALUE\n"
        "URL=postgresql://u:p@localhost:5433/db\n"
        "REF=${PLAIN}x\n"
        "  SPACED = padded  \n", encoding="utf-8")
    got = envfile.read_env_file(p)
    assert got["PLAIN"] == "abc" and got["EXPORTED"] == "1"
    assert got["INLINE"] == "value"
    assert got["DQ"] == "double quoted" and got["SQ"] == "single quoted"
    assert got["HASH"] == "keeps # inside"
    assert got["EMPTY"] == ""
    assert "NOVALUE" not in got
    assert got["URL"] == "postgresql://u:p@localhost:5433/db"
    assert got["REF"] == "${PLAIN}x"          # literal: no interpolation
    assert got["SPACED"] == "padded"


def test_missing_file_raises_unless_allowed(tmp_path):
    with pytest.raises(OSError):
        envfile.read_env_file(tmp_path / "nope.env")
    assert envfile.read_env_file(tmp_path / "nope.env", missing_ok=True) == {}


def test_config_problem_names_the_repeated_key_and_its_lines():
    raw = b"# models\nOPENAI_API_KEY=\nEVOWIKI_VAULT=v\n\nOPENAI_API_KEY=sk-x\n"
    template, values = envfile.config_problem(raw)
    problem = template.format(**values)
    assert "OPENAI_API_KEY" in problem and "第 2 行" in problem and "第 5 行" in problem
    assert "sk-x" not in problem
    assert envfile.config_problem(b"A=1\nB='2'\n") is None


def test_system_proxy_fills_unset_proxy_and_keeps_loopback_direct():
    env = {"NO_PROXY": "corp.local"}
    envfile.apply_system_proxy(env, {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"})
    assert env["HTTP_PROXY"] == env["HTTPS_PROXY"] == "http://127.0.0.1:7897"
    assert env["NO_PROXY"] == "corp.local,127.0.0.1,localhost,::1"
    own = {"HTTPS_PROXY": "http://mine:1"}
    envfile.apply_system_proxy(own, {"https": "http://system:2"})
    assert own["HTTPS_PROXY"] == "http://mine:1"
    none = {}
    envfile.apply_system_proxy(none, {})
    assert none == {}
