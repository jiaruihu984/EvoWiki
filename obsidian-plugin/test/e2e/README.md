# Real-Chromium e2e acceptance suite (M-13)

Zero LLM / network cost. The plugin's own modules (html-frame.ts for the 18 library components, the reading
post-processor with the lecture player and 要点, the settings tab, 个性化 · 活动记录) are bundled by esbuild into
`harness/entry.ts` with `obsidian` = `test/obsidian-mock.ts` (and `vitest`, `node:crypto`, `node:fs` shimmed), mounted under
the assembled `styles.css` plus an approximation of Obsidian's default light/dark variables (`harness/obsidian-theme.css`),
built into a temp folder, opened from `file://` and driven by Python Playwright. Every non-file request is aborted and fails the test. The components
are placed by the backend's own `instantiate()` (read only, example config 1).

Run (from the repo root; the build step runs itself once per session):

    uv run python -m pytest obsidian-plugin/test/e2e -q

Environment: Windows 11, Python Playwright 1.63.0 from the shared venv, its bundled Chromium 1243, Node 24 with
`obsidian-plugin/node_modules` (esbuild). Not picked up by `npx vitest run` (no `*.test.ts` here).

Not covered: Obsidian's own chrome CSS (the settings modal, workspace panes) and its Markdown renderer / MathJax are
imitated, not real; real-Obsidian checks stay in `scripts/real-obsidian/`.
