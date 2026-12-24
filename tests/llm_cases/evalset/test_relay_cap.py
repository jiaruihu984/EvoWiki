"""The relay's daily token limit: past it nothing is sent, so a free allowance is never billed."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from tests.llm_cases.evalset import relay


def _serve(handler):
    s = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, f"http://127.0.0.1:{s.server_port}"


def test_nothing_is_sent_past_the_days_tokens(tmp_path):
    sent = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_POST(self):
            sent.append(self.rfile.read(int(self.headers["content-length"])))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"usage": {"prompt_tokens": 60, "completion_tokens": 30}}')

    up, url = _serve(Upstream)
    log = tmp_path / "log.jsonl"
    front, base = _serve(relay.handler(url, log, day_tokens=100))
    try:
        got = [httpx.post(base + "/v4/chat", json={"m": "x" * 30}, timeout=10) for _ in range(2)]
    finally:
        up.shutdown()
        front.shutdown()
    assert [g.status_code for g in got] == [200, 429] and len(sent) == 1
    assert "per day" in got[1].text


def test_the_day_is_the_utc_day_and_an_uncounted_answer_still_weighs(tmp_path):
    log, day = tmp_path / "log.jsonl", 86400 * 100
    rows = [{"at": day - 1, "status": 200, "prompt_tokens": 999}, {"at": day, "status": 200, "prompt_tokens": 5, "completion_tokens": 2},
            {"at": day + 1, "status": 200, "body_tokens": 40}, {"at": day + 2, "status": 429, "body_tokens": 40}]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert relay.spent_today(log, day + 50) == 47


def test_openai_gets_the_answer_limit_under_its_own_name():
    said = json.loads(relay.openai_names('{"max_tokens": 5, "messages": [{"content": "max_tokens 是什么"}]}'.encode()))
    assert said == {"max_completion_tokens": 5, "messages": [{"content": "max_tokens 是什么"}]}
