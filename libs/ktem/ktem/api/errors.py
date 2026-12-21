"""The single error envelope of the Grove API contract.

Every non-2xx response is ``{"error": {...}}`` with a stable machine-readable
``code``. :data:`ERROR_CODES` is the spec's enum and those thirteen codes are
the only values :func:`error_response` accepts, so a handler cannot invent a
code the client's ``switch`` does not know.

``HTTP_STATUS_FOR_CODE`` is the status each code is documented with; the
``Retry-After`` header and ``retry_after_seconds`` field are filled only for the
transient codes, because for the others retrying will not help.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Optional

from fastapi.responses import JSONResponse

__all__ = [
    "ERROR_CODES",
    "HTTP_STATUS_FOR_CODE",
    "RETRYABLE_CODES",
    "GroveError",
    "error_response",
    "error_payload",
    "new_request_id",
]


#: The spec's ``ErrorEnvelope.error.code`` enum (grove-openapi.yaml).
ERROR_CODES = (
    "invalid_request",
    "unauthorized",
    "forbidden",
    "not_found",
    "conflict",
    "kb_version_stale",
    "payload_too_large",
    "unsupported_media_type",
    "rate_limited",
    "kb_rebuilding",
    "kb_not_ready",
    "upstream_unavailable",
    "internal",
)

#: Status code each error code is documented with. ``upstream_unavailable`` is
#: the dependency failure behind ``503 NotReady``; ``internal`` is ``500``.
HTTP_STATUS_FOR_CODE = {
    "invalid_request": 400,
    "unauthorized": 401,
    "forbidden": 403,
    "not_found": 404,
    "conflict": 409,
    "kb_version_stale": 409,
    "payload_too_large": 413,
    "unsupported_media_type": 415,
    "rate_limited": 429,
    "kb_rebuilding": 503,
    "kb_not_ready": 503,
    "upstream_unavailable": 503,
    "internal": 500,
}

#: Codes whose ``retry_after_seconds`` / ``Retry-After`` carry a value.
RETRYABLE_CODES = frozenset({"kb_rebuilding", "kb_not_ready", "rate_limited"})


def new_request_id() -> str:
    """Correlation id echoed in every error envelope and logged per request."""
    return f"req_{uuid.uuid4().hex[:16]}"


@dataclass
class GroveError(Exception):
    """A failure that maps onto one error code of the contract.

    Raised from the data layer and turned into a response in one place
    (:func:`error_response`), so a handler never assembles an envelope by hand.

    Deliberately *not* ``frozen=True``: from Python 3.11 on, ``contextlib``
    assigns ``exc.__traceback__`` when an exception leaves a ``with`` block, and
    a frozen dataclass refuses the assignment -- which would turn every error
    raised inside :func:`index_store._write_transaction` into a
    ``FrozenInstanceError`` (a 500 where the contract promises e.g. a 409).
    """

    code: str
    message: str
    retry_after_seconds: Optional[int] = None
    details: Optional[dict[str, Any]] = None
    #: HTTP status override. Most codes map 1:1 (see ``HTTP_STATUS_FOR_CODE``);
    #: this exists for the one case the contract separates -- an unsupported
    #: ontology ``format`` is documented as ``406`` in the spec's responses but
    #: has no dedicated code in the ``ErrorEnvelope`` enum, so it keeps
    #: ``invalid_request`` as the code while answering 406.
    http_status: Optional[int] = None

    def __post_init__(self) -> None:
        if self.code not in ERROR_CODES:
            raise ValueError(f"unknown Grove error code {self.code!r}")
        Exception.__init__(self, self.message)

    @property
    def status_code(self) -> int:
        return self.http_status or HTTP_STATUS_FOR_CODE[self.code]


def error_payload(
    code: str,
    message: str,
    request_id: str,
    retry_after_seconds: Optional[int] = None,
    details: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """The envelope body, with every documented field present."""
    if code not in ERROR_CODES:
        raise ValueError(f"unknown Grove error code {code!r}")
    retry_after = retry_after_seconds if code in RETRYABLE_CODES else None
    return {
        "error": {
            "code": code,
            "message": message,
            "request_id": request_id,
            "retry_after_seconds": retry_after,
            "details": details,
        }
    }


def error_response(error: GroveError, request_id: Optional[str] = None) -> JSONResponse:
    """Turn a :class:`GroveError` into the contract's response."""
    request_id = request_id or new_request_id()
    headers = {"X-Request-Id": request_id}
    body = error_payload(
        error.code,
        error.message,
        request_id,
        error.retry_after_seconds,
        error.details,
    )
    retry_after = body["error"]["retry_after_seconds"]
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(status_code=error.status_code, content=body, headers=headers)
