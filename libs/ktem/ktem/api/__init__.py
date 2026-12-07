"""Grove's knowledge-base service: the seven read-only endpoints of the contract.

Entry points:

    python -m ktem.api            # serve (``GROVE_SERVE=api`` in the container)
    ktem.api.create_app()         # the ASGI app, for a test client or uvicorn

The specification this implements is ``grove-openapi.yaml`` (design repository);
``contract.py`` transcribes its field tables and ``scripts/check_grove_api_schema.py``
compares the two, so drift between code and contract fails a check instead of a
customer.

Nothing here is specific to one application: a knowledge base is whatever
``ktem__index`` holds, and everything the service reports is measured from the
stores at request time.
"""

from __future__ import annotations

from .config import GroveApiSettings, GroveConfigError
from .errors import GroveError
from .server import create_app

__all__ = [
    "GroveApiSettings",
    "GroveConfigError",
    "GroveError",
    "create_app",
]
