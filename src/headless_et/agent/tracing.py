"""Traces of every LLM call and tool run, one JSON object per line.

The file holds financial data from the user's own ledger, so it stays on the server (a Docker
volume) and is never sent anywhere. Point ``AGENT_TRACE_PATH`` at it; leave it empty to only log.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("headless_et.agent.trace")

_PREVIEW = 2000


class Tracer(Protocol):
    def new_trace_id(self) -> str: ...

    def emit(self, kind: str, trace_id: str, **fields: Any) -> None: ...


class JsonlTracer:
    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        if self._path:
            self._path.parent.mkdir(parents=True, exist_ok=True)

    def new_trace_id(self) -> str:
        return uuid.uuid4().hex[:16]

    def emit(self, kind: str, trace_id: str, **fields: Any) -> None:
        record = {"ts": datetime.now(UTC).isoformat(), "kind": kind, "trace_id": trace_id, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str)
        log.debug("%s", line)
        if self._path is None:
            return
        try:
            with self._lock, self._path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            log.exception("could not write trace to %s", self._path)


class MemoryTracer:
    """Keeps records in a list. For tests and evals."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def new_trace_id(self) -> str:
        return uuid.uuid4().hex[:16]

    def emit(self, kind: str, trace_id: str, **fields: Any) -> None:
        self.records.append({"kind": kind, "trace_id": trace_id, **fields})


def preview(text: str) -> str:
    return text if len(text) <= _PREVIEW else text[:_PREVIEW] + "…"


def usage_dict(usage: Any) -> dict[str, int]:
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    )
    return {k: int(getattr(usage, k, 0) or 0) for k in keys}


class Stopwatch:
    def __init__(self) -> None:
        self._t = time.perf_counter()

    def ms(self) -> int:
        return int((time.perf_counter() - self._t) * 1000)
