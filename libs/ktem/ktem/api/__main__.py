"""``python -m ktem.api``: serve the Grove knowledge-base API.

The module exists so the container can start the service without knowing which
callable builds the app (``launch.sh``, ``GROVE_SERVE=api``), and so an operator
gets a non-zero exit code with the reason when the deployment is unusable --
for example an empty bearer token, which the contract forbids.
"""

from __future__ import annotations

import sys

from .server import run

if __name__ == "__main__":
    sys.exit(run())
