"""Readiness self-check for the Grove container image.

Runs four checks in order, prints one line per check and exits non-zero with a
clear reason when any enabled check fails. Used both as the image HEALTHCHECK
and by CI / operators to tell "degraded but up" from "actually broken":

1. sidecar import — ``semantica`` and ``falkordb`` import through the same
   sys.path hook the app uses (``libs/ktem/ktem/index/file/semantica/syspath.py``),
   so a sidecar venv/Python mismatch fails here instead of at first query.
2. FalkorDB — RESP connect + PING on ``KH_SEMANTICA_GRAPH_HOST/PORT``.
3. Qdrant — HTTP GET ``KH_SEMANTICA_QDRANT_URL/healthz``.
4. app — HTTP GET on ``GRADIO_SERVER_NAME/PORT``, expecting 200.

The external services are optional at *startup* (Grove degrades: graph leg
skipped, swap-in vector store unavailable) but they are not optional for a
healthy deployment, hence the strict default. Pass ``--skip-external`` when the
image runs without FalkorDB/Qdrant attached, ``--skip-app`` at build time.

Usage:
    .venv/bin/python scripts/grove_healthcheck.py
    .venv/bin/python scripts/grove_healthcheck.py --skip-external --skip-app
"""

import argparse
import importlib.metadata
import importlib.util
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SYSPATH_SOURCE = REPO_ROOT / "libs/ktem/ktem/index/file/semantica/syspath.py"

QDRANT_HEALTH_PATH = "/healthz"


def _sidecar_syspath_module():
    """Load the sidecar sys.path hook without importing the ktem package."""
    spec = importlib.util.spec_from_file_location(
        "grove_sidecar_syspath", SYSPATH_SOURCE
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load sidecar hook at {SYSPATH_SOURCE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_sidecar() -> str:
    """Import semantica + falkordb from the sidecar venv."""
    module = _sidecar_syspath_module()
    if not module.ensure_semantica_importable():
        raise RuntimeError(
            "sidecar site-packages not found "
            f"(KH_SEMANTICA_SIDECAR={os.environ.get('KH_SEMANTICA_SIDECAR', '')!r})"
        )
    import falkordb  # noqa: F401  imported from the sidecar venv
    import semantica

    semantica_version = importlib.metadata.version("semantica")
    falkordb_version = importlib.metadata.version("falkordb")
    site_packages = module.semantica_sidecar_site_packages()
    return (
        f"semantica {semantica_version} (imported {semantica.__file__}), "
        f"falkordb {falkordb_version}, site-packages {site_packages}"
    )


def check_falkordb(host: str, port: int, timeout: float) -> str:
    """Connect to FalkorDB and PING it."""
    import falkordb

    client = falkordb.FalkorDB(
        host=host,
        port=port,
        socket_timeout=timeout,
        socket_connect_timeout=timeout,
    )
    try:
        client.connection.ping()
    finally:
        client.connection.close()
    return f"PING ok at {host}:{port}"


def _http_status(url: str, timeout: float) -> int:
    request = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read(256)
        return response.status


def check_qdrant(url: str, timeout: float) -> str:
    """HTTP GET <qdrant>/healthz and expect 2xx."""
    health_url = url.rstrip("/") + QDRANT_HEALTH_PATH
    status = _http_status(health_url, timeout)
    if not 200 <= status < 300:
        raise RuntimeError(f"{health_url} returned HTTP {status}")
    return f"HTTP {status} at {health_url}"


def check_app(url: str, timeout: float) -> str:
    """HTTP GET the app root and expect 200."""
    status = _http_status(url, timeout)
    if status != 200:
        raise RuntimeError(f"{url} returned HTTP {status} (expected 200)")
    return f"HTTP {status} at {url}"


def _default_app_url() -> str:
    host = os.environ.get("GRADIO_SERVER_NAME") or "127.0.0.1"
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    port = os.environ.get("GRADIO_SERVER_PORT") or "7860"
    return f"http://{host}:{port}/"


def run_check(name: str, func, *args) -> bool:
    """Run one check, print its outcome, and report whether it passed."""
    try:
        detail = func(*args)
    except Exception as exc:  # noqa: BLE001  every failure must be reported
        print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
        return False
    print(f"[ ok ] {name}: {detail}")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Readiness self-check for the Grove image."
    )
    parser.add_argument(
        "--skip-external",
        action="store_true",
        help="skip the FalkorDB and Qdrant checks (image runs without them)",
    )
    parser.add_argument(
        "--skip-sidecar",
        action="store_true",
        help="skip the semantica/falkordb import check",
    )
    parser.add_argument(
        "--skip-app",
        action="store_true",
        help="skip the app HTTP check (used at image build time)",
    )
    parser.add_argument(
        "--graph-host",
        default=os.environ.get("KH_SEMANTICA_GRAPH_HOST") or "127.0.0.1",
        help="FalkorDB host (default: KH_SEMANTICA_GRAPH_HOST)",
    )
    parser.add_argument(
        "--graph-port",
        type=int,
        default=int(os.environ.get("KH_SEMANTICA_GRAPH_PORT") or 6379),
        help="FalkorDB port (default: KH_SEMANTICA_GRAPH_PORT)",
    )
    parser.add_argument(
        "--qdrant-url",
        default=os.environ.get("KH_SEMANTICA_QDRANT_URL") or "http://127.0.0.1:6333",
        help="Qdrant base URL (default: KH_SEMANTICA_QDRANT_URL)",
    )
    parser.add_argument(
        "--app-url",
        default=_default_app_url(),
        help="app URL to probe (default: GRADIO_SERVER_NAME/GRADIO_SERVER_PORT)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="per-check timeout in seconds (default: 5)",
    )
    args = parser.parse_args(argv)

    passed = True
    if not args.skip_sidecar:
        passed &= run_check("sidecar import", check_sidecar)
    if not args.skip_external:
        passed &= run_check(
            "falkordb", check_falkordb, args.graph_host, args.graph_port, args.timeout
        )
        passed &= run_check("qdrant", check_qdrant, args.qdrant_url, args.timeout)
    if not args.skip_app:
        passed &= run_check("app", check_app, args.app_url, args.timeout)

    if not passed:
        print("grove healthcheck FAILED", file=sys.stderr)
        return 1
    print("grove healthcheck OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
