"""Structured single-line-JSON events for the Semantica index type (Grove T6).

One logger (``ktem.semantica``), one JSON object per line, stdlib only:
    {"ts": "...", "level": "INFO", "event": "index.complete",
     "request_id": "1a2b3c4d", "collection": "kh_index_9911", ...}

Wired observability points (T6, no heavy APM):
    - index.complete     one indexing batch (files/chunks/graph nodes/duration)
    - retrieve.complete  one retrieval call (query head/recall/rerank+total ms)
    - delete.complete    one file deletion (three-leg counts: vector/rows/graph)
"""

import datetime
import json
import logging
import uuid
from typing import Any

logger = logging.getLogger("ktem.semantica")


def new_request_id() -> str:
    """Short (8-hex-char) request id to correlate one request's log events."""
    return uuid.uuid4().hex[:8]


def log_event(
    event: str,
    level: int = logging.INFO,
    request_id: str = "",
    **fields: Any,
) -> str:
    """Emit one structured event as a single-line JSON log record.

    Args:
        event: event name, e.g. ``index.complete``
        level: stdlib logging level (INFO default; WARNING when a leg degraded)
        request_id: short correlation id; generated when not supplied
        **fields: duration (``*_ms``) and count fields; must be JSON-serializable
            scalars/lists — anything else is stringified so a malformed field can
            never break the caller

    Returns:
        the request id used (callers may reuse it on follow-up events)
    """
    record: dict[str, Any] = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(
            timespec="milliseconds"
        ),
        "level": logging.getLevelName(level),
        "event": event,
        "request_id": request_id or new_request_id(),
    }
    for key, value in fields.items():
        if value is None or isinstance(value, (str, bool, int, float, list)):
            record[key] = value
        else:
            record[key] = str(value)
    logger.log(level, json.dumps(record, ensure_ascii=False))
    return record["request_id"]
