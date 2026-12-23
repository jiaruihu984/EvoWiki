"""Integration backend for the personal wiki: replayable wiki events, state, and the flows behind
the /wiki API. Event bodies are snapshots: replay never calls an LLM or re-runs guardrails."""
