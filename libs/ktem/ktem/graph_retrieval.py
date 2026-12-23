"""Resolution of the per-knowledge-base graph retrieval switch.

``graph_retrieval_enabled`` is the single operator-facing switch for the graph
leg: when on, newly imported documents are extracted against the ontology and
queries use graph candidates (G2 merge); when off, neither runs. Existing
documents are never backfilled by toggling it.

``obie_enabled`` is the retired key from before the switch covered retrieval
too. Configs that predate the rename (kb2/kb3 in the production deployment)
only carry the legacy key, so resolution falls back to it whenever the new key
is absent. The new key always wins when both are present.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

GRAPH_RETRIEVAL_ENABLED = "graph_retrieval_enabled"
LEGACY_OBIE_ENABLED = "obie_enabled"


def resolve_graph_retrieval_enabled(config: Mapping[str, Any] | None) -> bool:
    """Return the per-kb graph switch, falling back to the legacy OBIE key."""
    if not config:
        return False
    if (
        GRAPH_RETRIEVAL_ENABLED in config
        and config.get(GRAPH_RETRIEVAL_ENABLED) is not None
    ):
        return bool(config.get(GRAPH_RETRIEVAL_ENABLED))
    return bool(config.get(LEGACY_OBIE_ENABLED, False))
