import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from evowiki.service import cli


def browser(monkeypatch, tmp_path, *, installed=False, launches=True):
    executable = tmp_path / "chromium"
    if installed:
        executable.touch()
    calls = []

    def launch(**kw):
        calls.append("launch")
        if not launches:
            raise RuntimeError("missing DLL")
        return SimpleNamespace(close=lambda: calls.append("close"))

    @contextmanager
    def playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(executable_path=str(executable), launch=launch))

    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(sync_playwright=playwright))
    return calls


@pytest.mark.parametrize("executable_exists", [False, True])
def test_official_installer_checks_whole_bundle_before_launch(monkeypatch, tmp_path, executable_exists):
    calls = browser(monkeypatch, tmp_path, installed=executable_exists)
    commands = []
    monkeypatch.setattr(cli.subprocess, "run", lambda args, **kw: commands.append(args) or
                        SimpleNamespace(returncode=0))
    assert cli._ensure_browser() is None
    assert commands == [[sys.executable, "-m", "playwright", "install", "chromium"]]
    assert calls == ["launch", "close"]


def test_failed_download_is_reported_before_browser_work(monkeypatch, tmp_path):
    calls = browser(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1))
    assert "下载失败" in cli._ensure_browser()
    assert calls == []


def test_broken_browser_is_reported(monkeypatch, tmp_path):
    browser(monkeypatch, tmp_path, installed=True, launches=False)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    assert "Chromium 无法启动" in cli._ensure_browser()


def test_prepare_without_browser_skips_components_and_succeeds(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_ensure_browser", lambda: "Chromium 下载失败")
    monkeypatch.setattr(cli, "_initialize_library", lambda pool: pytest.fail("needs the browser"))
    assert cli._run(SimpleNamespace(cmd="prepare"), None, {}, None) == 0
    assert "Chromium 下载失败" in capsys.readouterr().err


def test_interrupted_bundle_with_chromium_present_can_finish_installing(monkeypatch, tmp_path):
    calls = browser(monkeypatch, tmp_path, installed=True)
    ready = False

    def install(*args, **kwargs):
        nonlocal ready
        ready = True
        return SimpleNamespace(returncode=0)

    @contextmanager
    def playwright():
        def launch(**kwargs):
            assert ready, "Chromium exists, but its headless shell has not finished installing"
            calls.append("launch")
            return SimpleNamespace(close=lambda: calls.append("close"))
        yield SimpleNamespace(chromium=SimpleNamespace(launch=launch))

    monkeypatch.setattr(cli.subprocess, "run", install)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(sync_playwright=playwright))
    assert cli._ensure_browser() is None
    assert calls == ["launch", "close"]
