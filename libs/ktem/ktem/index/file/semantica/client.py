"""Thin REST client for a Semantica 0.7.0 instance (governance face only).

Since P2a r2a the Grove indexing graph leg does NOT use REST import anymore:
chunk nodes are written straight to FalkorDB via the semantica library
(``GraphStore(backend="falkordb")``, see pipelines.py). The ``import_nodes``
endpoint wrapper below is kept for the governance/ops face (manual bulk
repair of a Semantica server's in-memory graph) and is intentionally not
wired into any indexing path.

Only the endpoints Grove needs today:
    - GET  /health            liveness (semantica.server exposes /health,
                              not /api/health)
    - GET  /api/graph/stats   node/edge counts (smoke test / observability)
    - POST /api/import        bulk JSON import (multipart file upload)

Notes:
    - The import endpoint expects a multipart upload of a ``*.json`` file
      whose content is ``{"nodes": [...], "edges": [...]}``; per-node keys:
      ``id``, ``type``, ``text`` (or ``content``), ``metadata``.
    - Import is upsert-per-node and Semantica has no single-node delete
      (known semantica gap, tracked as CON-8) — one more reason the index
      write path moved to FalkorDB (MERGE + DETACH DELETE).
    - Retrieval deliberately does NOT use any REST search endpoint: the
      REST/keyword path is broken for Chinese (P0 probe hit@1=0.05). The
      retrieval leg is the in-process library vector store instead.
"""

import json
import logging
from typing import Any

import requests

logger = logging.getLogger(__name__)


class SemanticaClient:
    def __init__(self, base_url: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def health(self) -> dict[str, Any]:
        response = requests.get(f"{self.base_url}/health", timeout=self.timeout)
        response.raise_for_status()
        return response.json()

    def graph_stats(self) -> dict[str, Any]:
        response = requests.get(
            f"{self.base_url}/api/graph/stats", timeout=self.timeout
        )
        response.raise_for_status()
        return response.json()

    def import_nodes(self, nodes: list[dict[str, Any]]) -> tuple[bool, str]:
        """Bulk import chunk nodes. Returns (success, message).

        Governance face only: not used by the indexing pipeline since P2a
        r2a (graph writes go to FalkorDB, see pipelines.py). The REST import
        is CREATE-per-node, so re-running it duplicates nodes.
        """
        payload = json.dumps({"nodes": nodes, "edges": []}, ensure_ascii=False)
        try:
            response = requests.post(
                f"{self.base_url}/api/import",
                files={"file": ("import.json", payload, "application/json")},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.warning("Semantica import request failed: %s", exc)
            return False, f"request failed: {exc}"

        if response.status_code != 200:
            logger.warning(
                "Semantica import failed (%s): %s",
                response.status_code,
                response.text[:200],
            )
            return False, f"HTTP {response.status_code}: {response.text[:200]}"

        data = response.json()
        return True, (
            f"imported {data.get('nodes_added', data.get('nodes_imported', '?'))} nodes"
        )
