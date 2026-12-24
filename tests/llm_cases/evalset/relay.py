"""A local queue in front of a free model tier, for evaluation only: requests go out one at a time, and a
429 (the platform is full, or the account's rate) is waited out, so a crowded platform is not graded as a
task the assistant failed. It writes one JSON line per request with the waiting apart from the model's
own time, and never a key or a text.

  python -m tests.llm_cases.evalset.relay --upstream https://open.bigmodel.cn/api/paas/v4 --log relay.jsonl
While a streamed request waits, an empty chunk goes back every 15 s: the product gives up on a stream that says
nothing for 180 s, and the wait is the platform's, not the model's.

  ZAI_BASE_URL=http://127.0.0.1:8327/v4  EVOWIKI_LLM_STREAM_IDLE_SEC=400  (the backend must outwait the queue)
`--every 4.2` keeps that many seconds between two sends (15 a minute). A 503 (the model is overloaded) is waited
out like a 429; a 429 that says the day's quota is used up is passed on at once: no wait of minutes ends it.
`--day-tokens N`: a free allowance that is billed once it is used up. A request that could take the UTC day over N is
answered 429 here and never sent; the log says what the day used so far, so give each allowance its own log."""

import argparse
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

WAIT_S = 900
BEAT_S = 15
BEAT = b'data: {"id":"queue","object":"chat.completion.chunk","created":0,"model":"queue","choices":[]}\n\n'
_TOKEN = re.compile(rb'"(?:content|reasoning_content|arguments)"\s*:\s*"[^"]|"tool_calls"')
_DAY = re.compile(rb'PerDay|per day', re.IGNORECASE)
_FINISH = re.compile(rb'"finish_reason"\s*:\s*"(\w+)"')
_USAGE = re.compile(rb'"(prompt_tokens|completion_tokens|cached_tokens)"\s*:\s*(\d+)')


def spent_today(log: Path, now: float) -> int:
    """The tokens of this UTC day's answered requests in `log`; one without a count weighs what its body could."""
    if not log.exists():
        return 0
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    return sum(tokens_of(r) for r in rows if r["at"] // 86400 == now // 86400)


def tokens_of(row: dict) -> int:
    if "prompt_tokens" in row:
        return row["prompt_tokens"] + row.get("completion_tokens", 0)
    return row.get("body_tokens", 0) if row.get("status") in (200, None) else 0


def openai_names(body: bytes) -> bytes:
    """OpenAI's reasoning models know the answer limit as max_completion_tokens; a custom endpoint is sent max_tokens."""
    d = json.loads(body)
    if "max_tokens" in d:
        d["max_completion_tokens"] = d.pop("max_tokens")
    return json.dumps(d, ensure_ascii=False).encode()


def handler(upstream: str, log: Path, *, wait_s: float = WAIT_S, beat_s: float = BEAT_S, every_s: float = 0,
            sleep=time.sleep, day_tokens: int = 0, openai: bool = False):
    one, write = threading.Lock(), threading.Lock()
    sent_at = [-every_s]           # the last send, under `one`

    def note(row: dict) -> None:
        with write, log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    class Relay(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.pen = threading.Lock()

        def log_message(self, *_args) -> None:
            pass

        def _go(self, method: str) -> None:
            self.close_connection = True
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            if openai and body:
                body = openai_names(body)
            head = {"authorization": self.headers.get("authorization", ""), "content-type": "application/json"}
            url = upstream.rstrip("/") + self.path.removeprefix("/v4")
            row = {"at": time.time(), "method": method, "sends": 0, "status": None, "body_tokens": len(body) // 2}
            arrived = time.monotonic()
            self.beating = threading.Event() if re.search(rb'"stream"\s*:\s*true', body) else None
            self.headed = False
            if self.beating is not None:
                threading.Thread(target=self._beat, args=(self.beating,), daemon=True).start()
            try:
                with one:
                    if day_tokens and spent_today(log, row["at"]) + row["body_tokens"] > day_tokens:
                        row["status"], row["day_quota"] = 429, True
                        self._refuse()
                        return
                    delay = 4.0
                    turn = time.monotonic()
                    while not self._send(method, url, head, body, row, arrived, last=time.monotonic() - turn >= wait_s):
                        sleep(delay)
                        delay = min(delay * 1.5, 15)
            except (httpx.HTTPError, OSError) as exc:
                row["error"] = type(exc).__name__
            finally:
                self._quiet()
                row["total_s"] = round(time.monotonic() - arrived, 2)
                note(row)

        def _refuse(self) -> None:
            self._quiet()
            if not self.headed:
                self._head(429, "application/json")
                self.wfile.write(b'{"error": {"message": "the free tokens per day are used up", "code": "day_tokens"}}')

        def _head(self, status: int, kind: str) -> None:
            if not self.headed:
                self.headed = True
                self.send_response(status)
                self.send_header("content-type", kind)
                self.end_headers()

        def _beat(self, stop: threading.Event) -> None:
            while not stop.wait(beat_s):
                with self.pen:
                    if stop.is_set():
                        return
                    try:
                        self._head(200, "text/event-stream")
                        self.wfile.write(BEAT)
                        self.wfile.flush()
                    except OSError:         # he left; the request loop finds out by itself
                        return

        def _quiet(self) -> None:
            if self.beating is not None:
                self.beating.set()
                with self.pen:              # a beat being written ends first
                    pass

        def _send(self, method, url, head, body, row, arrived, *, last: bool) -> bool:
            """One request upstream. False: it was refused with a 429 and there is time to try again."""
            row["sends"] += 1
            if (rest := sent_at[0] + every_s - time.monotonic()) > 0:
                sleep(rest)
            sent = sent_at[0] = time.monotonic()
            with (httpx.Client(timeout=httpx.Timeout(300, connect=20)) as c,
                  c.stream(method, url, headers=head, content=body) as r):
                if r.status_code in (429, 503) and not last:
                    if not _DAY.search(r.read()):
                        return False
                    row["day_quota"] = True
                row["status"], row["queue_s"] = r.status_code, round(sent - arrived, 2)
                self._quiet()
                if self.headed and r.status_code != 200:
                    return True             # the 200 is out: a stream cut without its end is a dropped connection
                self._head(r.status_code, r.headers.get("content-type", "application/json"))
                tail = b""
                for chunk in r.iter_bytes():
                    tail = (tail + chunk)[-4000:]
                    if "first_token_s" not in row and _TOKEN.search(tail):
                        row["first_token_s"] = round(time.monotonic() - sent, 2)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                row["model_s"] = round(time.monotonic() - sent, 2)
                if (ends := _FINISH.findall(tail)):         # none on a 200 stream: it was cut
                    row["finish"] = ends[-1].decode()
                row.update({k.decode(): int(v) for k, v in _USAGE.findall(tail)})
            return True

        def do_POST(self) -> None:
            self._go("POST")

        def do_GET(self) -> None:
            self._go("GET")

    return Relay


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstream", required=True)
    ap.add_argument("--log", type=Path, required=True)
    ap.add_argument("--port", type=int, default=8327)
    ap.add_argument("--every", type=float, default=0, help="least seconds between two sends")
    ap.add_argument("--day-tokens", type=int, default=0, help="send nothing past this many tokens a UTC day (0 = no limit)")
    ap.add_argument("--openai", action="store_true", help="the upstream is OpenAI itself (openai_names)")
    a = ap.parse_args()
    ThreadingHTTPServer(("127.0.0.1", a.port), handler(a.upstream, a.log, every_s=a.every, day_tokens=a.day_tokens, openai=a.openai)).serve_forever()
