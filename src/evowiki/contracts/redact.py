"""Credential masking shared by logging and telemetry."""
import logging
import re

_PG = re.compile(r"postgresql(?:\+\w+)?://[^:\s/@]+:[^@\s]+@", re.IGNORECASE)
_KEY = re.compile(r"(?:sk-ant-|sk-|tvly-)[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}")


def redact_secrets(text: str) -> str:
    return _KEY.sub("***REDACTED***", _PG.sub("postgresql://***:***@", text))


def _clean(value):
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, tuple):
        return tuple(map(_clean, value))
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return list(map(_clean, value))
    return value


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            record.args = _clean(record.args)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if isinstance(record.exc_text, str):
            record.exc_text = redact_secrets(record.exc_text)
        return True


def install_redacting_filter(logger: logging.Logger | None = None) -> RedactingFilter:
    logger = logger or logging.getLogger()
    guard = next((f for f in logger.filters if isinstance(f, RedactingFilter)), None)
    if guard is None:
        guard = RedactingFilter()
        logger.addFilter(guard)
    for handler in logger.handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(guard)
    return guard
