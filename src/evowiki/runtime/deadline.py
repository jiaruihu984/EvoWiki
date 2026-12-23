from collections.abc import Callable
from concurrent.futures import Future
from threading import Thread


class DeadlineExceeded(TimeoutError):
    pass


def call_with_deadline[T](fn: Callable[[], T], seconds: float) -> T:
    """Run fn on a worker thread; give up waiting after `seconds`. The call itself keeps
    running, so a late LLM result is still logged by the Gateway and cached for next time."""
    result: Future[T] = Future()

    def run() -> None:
        try:
            result.set_result(fn())
        except BaseException as exc:  # noqa: BLE001 - propagate worker exceptions through the Future
            result.set_exception(exc)

    Thread(target=run, daemon=True, name="evowiki-llm").start()
    try:
        return result.result(timeout=seconds)
    except TimeoutError as exc:
        if result.done() and result.exception() is exc:
            raise
        raise DeadlineExceeded(f"no result within {seconds:.2f}s") from exc
