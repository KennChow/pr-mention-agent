"""Thread-safe in-memory ring-buffer logging handler for the Portal live log viewer."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import logging
import threading
from typing import Any


class PortalLogBuffer(logging.Handler):
    """Captures recent log records in memory so the Portal UI can stream/poll them."""

    def __init__(self, maxlen: int = 400) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._records: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._seq = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record) if self.formatter else record.getMessage()
        except Exception:
            msg = str(record.msg)
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%H:%M:%S")
        with self._lock:
            self._seq += 1
            self._records.append(
                {
                    "seq": self._seq,
                    "time": ts,
                    "level": record.levelname,
                    "logger": record.name,
                    "message": msg,
                }
            )

    def snapshot(self, *, after_seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            items = [r for r in self._records if r["seq"] > after_seq]
            return items[-limit:]
