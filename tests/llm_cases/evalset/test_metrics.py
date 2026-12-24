"""metrics.py, relay.py and the driver's timing, offline."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from tests.llm_cases.evalset import driver, metrics, relay

TS = "2026-12-23T10:00:10+00:00"


def bundle(ok=True, **turn):
    return {"record": {"turns": [{"errors": [], "seconds": 9.0, "timing": {"first_event": 0.1, "first_text": 4.0},
                                  "tools": [{"name": "read_page", "ok": True}, {"name": "propose_page_edit", "ok": False}], **turn}]},
            "checks": [{"grader": "tool_efficiency", "ok": False, "diagnostic": True}, {"grader": "section_meets", "ok": ok}],
            "trail": {"llm_calls": [{"purpose": "assistant.turn", "latency": 5.0, "ts": TS}],
                      "llm_attempts": [{"status": "accepted", "error_type": None, "latency": 5.0, "ts": TS},
                                       {"status": "provider_error", "error_type": "RateLimit", "latency": 1.0, "ts": TS}],
                      "usage": [{"purpose": "assistant.turn", "input_tokens": 100, "cache_read_tokens": 300, "cache_write_tokens": None,
                                 "output_tokens": 50, "cost_usd": 0.01, "replayed": False}]}}


def test_a_run_is_summed_up():
    m = metrics.measure([bundle(), bundle(ok=False)])
    assert m["tokens"]["cache_hit"] == 0.75 and m["tokens"]["input"] == 800
    assert m["tokens"]["cost_per_done_task_usd"] == 0.02
    assert m["speed"]["turn_first_text_s"] == {"n": 2, "p50": 4.0, "p95": 4.0, "max": 4.0}
    assert m["stability"]["failed_attempt_types"] == {"RateLimit": 2}
    assert m["path"]["tool_failed"] == 0.5 and m["path"]["over_budget_trials"] == 2
    assert m["outcome"]["done_rate"] == 0.5 and m["outcome"]["failed_checks"] == {"section_meets": 1}


def test_what_was_not_recorded_is_none_and_not_zero():
    b = bundle(timing=None)
    b["trail"]["usage"][0].update(cache_read_tokens=None, cost_usd=None)
    m = metrics.measure([b])
    assert m["speed"]["turn_first_text_s"] is None
    assert m["tokens"]["cache_hit"] is None and m["tokens"]["cost_usd"] is None


def test_the_platforms_queue_is_apart_and_other_runs_are_left_out():
    at = metrics._when(TS)
    row = {"method": "POST", "status": 200, "sends": 3, "queue_s": 20.0, "first_token_s": 1.0, "model_s": 6.0, "completion_tokens": 50}
    m = metrics.measure([bundle()], [{**row, "at": at - 4}, {**row, "at": at - 900}])["platform"]
    assert m["requests"] == 1 and m["refused_429"] == 2
    assert m["queue_s"]["max"] == 20.0 and m["output_tokens_per_s"]["p50"] == 10.0


def test_the_driver_times_the_first_event_and_the_first_text():
    body = 'event: status\ndata: {}\n\nevent: text_delta\ndata: {"text": "好"}\n\n'
    timing = {}
    frames = driver._sse(httpx.Response(200, text=body), timing)
    assert [e for e, _ in frames] == ["status", "text_delta"] and set(timing) == {"first_event", "first_text"}


def test_the_relay_waits_out_a_full_platform_and_logs_no_key_or_text(tmp_path):
    replies = [429, 429, 200]

    class Up(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            code = replies.pop(0)
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"hi"}}],"usage":{"prompt_tokens":7,"completion_tokens":2}}' if code == 200 else b"{}")

    log, waits = tmp_path / "r.jsonl", []
    up = ThreadingHTTPServer(("127.0.0.1", 0), Up)
    mid = ThreadingHTTPServer(("127.0.0.1", 0), relay.handler(f"http://127.0.0.1:{up.server_port}", log, sleep=waits.append))
    for s in (up, mid):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        r = httpx.post(f"http://127.0.0.1:{mid.server_port}/v4/chat", headers={"authorization": "Bearer sk-secret"}, json={"q": "private words"})
    finally:
        mid.shutdown()
        up.shutdown()
        mid.server_close()
        up.server_close()
    text = log.read_text(encoding="utf-8")
    row = json.loads(text)
    assert r.status_code == 200 and "hi" in r.text and len(waits) == 2
    assert row["sends"] == 3 and row["status"] == 200 and row["completion_tokens"] == 2 and "first_token_s" in row
    assert "secret" not in text and "private" not in text


def test_a_waiting_stream_hears_from_the_queue_and_a_final_refusal_cuts_it(tmp_path):
    sent = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
    replies = [429, 200, 429]

    class Up(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            code = replies.pop(0)
            self.send_response(code)
            self.end_headers()
            self.wfile.write(sent if code == 200 else b"{}")

    up = ThreadingHTTPServer(("127.0.0.1", 0), Up)

    def ask(**kw):
        mid = ThreadingHTTPServer(("127.0.0.1", 0), relay.handler(
            f"http://127.0.0.1:{up.server_port}", tmp_path / "r.jsonl", beat_s=0.15, sleep=lambda _s: time.sleep(0.5), **kw))
        threading.Thread(target=mid.serve_forever, daemon=True).start()
        try:
            return httpx.post(f"http://127.0.0.1:{mid.server_port}/v4/chat", json={"stream": True})
        finally:
            mid.shutdown()
            mid.server_close()

    threading.Thread(target=up.serve_forever, daemon=True).start()
    try:
        waited = ask()
        refused = ask(wait_s=0)
    finally:
        up.shutdown()
        up.server_close()
    assert waited.status_code == 200 and waited.content.startswith(relay.BEAT) and waited.content.endswith(sent)
    assert waited.content.count(b"[DONE]") == 1
    assert refused.status_code == 429      # nothing had gone out yet: the product sees the real refusal


def test_the_judge_is_from_another_vendor_than_the_model_under_test():
    from tests.llm_cases.evalset.run import writer_of

    env = {"EVOWIKI_RUNTIME_PROVIDER": "deepseek", "DEEPSEEK_API_KEY": "x", "ZAI_API_KEY": "x"}
    assert writer_of(env) == "deepseek"
    assert writer_of(env, "glm/glm-4.7-flash") == "glm"


def test_the_relay_keeps_to_a_rate_and_passes_on_a_used_up_day(tmp_path):
    replies = [(200, b"{}"), (503, b"{}"), (429, b'{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}')]

    class Up(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            code, body = replies.pop(0)
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body)

    log, waits = tmp_path / "r.jsonl", []
    up = ThreadingHTTPServer(("127.0.0.1", 0), Up)
    mid = ThreadingHTTPServer(("127.0.0.1", 0), relay.handler(f"http://127.0.0.1:{up.server_port}", log, every_s=60, sleep=waits.append))
    for s in (up, mid):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        codes = [httpx.post(f"http://127.0.0.1:{mid.server_port}/v4/chat", json={}).status_code for _ in range(2)]
    finally:
        for s in (mid, up):
            s.shutdown()
            s.server_close()
    assert codes == [200, 429] and replies == []
    assert len(waits) == 3 and waits[1] == 4.0 and all(55 < w <= 60 for w in (waits[0], waits[2]))
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[1])["day_quota"] is True
