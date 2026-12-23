"""Real-Chromium e2e suite (README.md): builds the harness once per session, then hands each test a Playwright page on it.

Zero network: the harness is opened from file://, and every request that is not a file:// or data: URL is aborted and
recorded (a test fails if one was tried). No LLM, no server, no vault.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

E2E = Path(__file__).resolve().parent
PLUGIN = E2E.parents[1]
REPO = PLUGIN.parent
# outside test/ (eslint would lint the bundle): a fresh temp folder per session
OUT = Path(tempfile.mkdtemp(prefix="evowiki-e2e-"))
HARNESS = E2E / "harness"

# the component library lives in the backend package (read only: instantiate() places a component the way the server does)
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))


def _node(*args: str) -> None:
    subprocess.run(["node", *args], cwd=PLUGIN, check=True, stdin=subprocess.DEVNULL, timeout=180)


def build_harness() -> Path:
    """styles.css assembled from styles/*.css (as the plugin build does), the harness bundled by esbuild, all copied to .out/."""
    _node("styles/assemble.mjs")
    _node("node_modules/esbuild/bin/esbuild", "test/e2e/harness/entry.ts", "--bundle", "--format=iife", "--target=es2021",
          "--charset=utf8", "--define:__EVOWIKI_DEV__=true", "--log-level=warning",
          "--alias:obsidian=./test/obsidian-mock.ts", "--alias:vitest=./test/e2e/harness/vitest-shim.ts",
          "--alias:virtual:evoui-frame=./test/evoui-frame-stub.ts", "--alias:sigma=./src/wiki/graph/fake-sigma.ts",
          "--alias:node:crypto=./test/e2e/harness/node-shim.ts", "--alias:node:fs=./test/e2e/harness/node-shim.ts",
          f"--outfile={OUT / 'harness.js'}")
    for name in ("index.html", "obsidian-theme.css"):
        shutil.copyfile(HARNESS / name, OUT / name)
    shutil.copyfile(PLUGIN / "styles.css", OUT / "styles.css")
    return OUT / "index.html"


def component_pages(language: str) -> list[dict]:
    """The 18 built-in components, each placed as the server places it (example config 1 for a configurable one)."""
    from evowiki.deep.components import instantiate
    from evowiki.deep.contracts import LibraryComponent
    from evowiki.deep.library_seed import REPO_ROOT, load_seed, seed_html

    out = []
    for c in load_seed():
        html = seed_html(c, REPO_ROOT, language=language)
        if c.config_schema is not None:
            shell = LibraryComponent.model_construct(
                component_id=c.component_id, name=c.name, learning_question=c.learning_question, html=html,
                height=c.height, probes=c.probes, config_schema=c.config_schema)
            html = instantiate(shell, c.example_configs[0], language=language)[0]
        out.append({"id": c.component_id, "html": html, "height": c.height})
    return out


@pytest.fixture(scope="session")
def harness_url() -> str:
    return build_harness().as_uri()


@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


class Page:
    """A harness page with its console errors, page errors and blocked requests collected."""

    def __init__(self, browser, url: str, width: int, height: int, dark: bool, lang: str, motion: str = "reduce"):
        self.errors: list[str] = []
        self.blocked: list[str] = []
        self.ctx = browser.new_context(viewport={"width": width, "height": height}, color_scheme="dark" if dark else "light",
                                       reduced_motion=motion)
        self.page = self.ctx.new_page()
        self.page.route("**/*", self._route)
        self.page.on("console", lambda m: self.errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        self.page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        self.page.goto(url)
        self.page.wait_for_function("() => !!window.e2e")
        self.page.evaluate("([dark, lang]) => { e2e.setTheme(dark); e2e.setLang(lang); }", [dark, lang])

    def _route(self, route):
        url = route.request.url
        if url.startswith(("file:", "data:", "blob:", "about:")):
            route.continue_()
        else:
            self.blocked.append(url)
            route.abort()

    def close(self) -> None:
        self.ctx.close()


@pytest.fixture
def open_page(browser, harness_url):
    pages: list[Page] = []

    def make(width: int = 720, height: int = 800, dark: bool = False, lang: str = "zh", motion: str = "reduce") -> Page:
        p = Page(browser, harness_url, width, height, dark, lang, motion)
        pages.append(p)
        return p

    yield make
    for p in pages:
        p.close()
