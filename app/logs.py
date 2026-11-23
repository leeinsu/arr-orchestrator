from __future__ import annotations

import logging
import re
from collections import deque
from datetime import UTC, datetime
from threading import RLock

_SECRET_PATTERNS = (
    (re.compile(r"(?im)(authorization)\s*:\s*[^\r\n]+"), r"\1: [REDACTED]"),
    (re.compile(r"(?im)((?:set-)?cookie)\s*:\s*[^\r\n]+"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)(arr_session)\s*=\s*[^\s,;\"'&]+"), r"\1=[REDACTED]"),
    (
        re.compile(
            r"""(?i)(["']?(?:x-api-key|api[_-]?key|password|passkey|token|secret)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;&}\]]+)"""
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)(https?://)[^/\s@\"'<>]+@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)magnet:\?[^\s\"'<>]+"), "magnet:?[REDACTED]"),
    (
        re.compile(
            r"(?i)https?://[^\s\"'<>]+(?:\?[^\s\"'<>]+|/(?:download|dl|torrent|nzb|grab)[^\s\"'<>]*)"
        ),
        "[REDACTED_URL]",
    ),
)


def redact_log_message(message: str) -> str:
    redacted = message
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


class LogBuffer(logging.Handler):
    """Thread-safe in-memory ring buffer for redacted runtime logs."""

    def __init__(self, maxlen: int = 500) -> None:
        super().__init__()
        self._entries: deque[dict[str, str]] = deque(maxlen=maxlen)
        self._lock = RLock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            rendered = self.format(record) if self.formatter else record.getMessage()
            safe_message = redact_log_message(str(rendered))
            entry = {
                "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": safe_message,
            }
            with self._lock:
                self._entries.append(entry)
        except (KeyError, OSError, OverflowError, TypeError, ValueError):
            self.handleError(record)

    def entries(self, limit: int = 100) -> list[dict[str, str]]:
        bounded = max(1, min(limit, 500))
        with self._lock:
            recent = list(self._entries)[-bounded:]
        recent.reverse()
        return recent
