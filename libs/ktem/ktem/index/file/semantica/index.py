"""Semantica index type for Grove (P1a PoC).

Follows the ``knet`` (KnowledgeNetworkFileIndex) template: an external/backend
index type that disables the kotaemon vectorstore. Differences vs knet:
    - retrieval is the in-process semantica vector leg, not a REST search call
    - the embedding admin setting is removed (embedding owned by the semantica
      vector leg with the fixed local model, see pipelines.py)
    - the index-level ``_vs`` is wrapped in SemanticaVectorStoreFacade so UI
      deletes (FileIndexPage.delete_event -> ``index._vs.delete(vs_ids)``) also
      clean the semantica vector leg
"""

import shutil
from typing import Any

from ktem.index.file import FileIndex

from ..base import BaseFileIndexIndexing, BaseFileIndexRetriever
from .pipelines import (
    SemanticaIndexingPipeline,
    SemanticaRetrievalPipeline,
    SemanticaVectorStoreFacade,
    _delete_collection_graph,
    _evict_graph_store,
    semantica_store_dir,
)


class SemanticaFileIndex(FileIndex):
    @classmethod
    def get_admin_settings(cls):
        admin_settings = super().get_admin_settings()

        # remove embedding from admin settings: the semantica vector leg owns
        # embedding (fixed local model), the kotaemon pool is not consulted
        admin_settings.pop("embedding")
        return admin_settings

    def _setup_indexing_cls(self):
        self._indexing_pipeline_cls = SemanticaIndexingPipeline

    def _setup_retriever_cls(self):
        self._retriever_pipeline_cls = [SemanticaRetrievalPipeline]

    def _setup_resources(self):
        super()._setup_resources()
        # Wrap the kotaemon vectorstore so the UI delete path
        # (FileIndexPage.delete_event -> self._index._vs.delete(vs_ids)) also
        # cleans the Semantica vector leg; see SemanticaVectorStoreFacade.
        self._vs = SemanticaVectorStoreFacade(self._vs, f"kh_index_{self.id}")

    def on_delete(self):
        super().on_delete()
        collection_name = f"kh_index_{self.id}"
        # drop the per-index semantica vector store directory as well
        shutil.rmtree(semantica_store_dir(collection_name), ignore_errors=True)
        # r2a leftover #2: the FalkorDB graph must not outlive the index. The
        # graph name equals the collection name (dedicated per index), so the
        # collection-scoped GroveChunk delete removes exactly this index's
        # nodes (and the empty graph shell via the backend).
        try:
            deleted = _delete_collection_graph(collection_name)
            print(
                f"[Semantica] deleted FalkorDB graph {collection_name!r} "
                f"({deleted} chunk nodes)"
            )
        except Exception as exc:  # noqa: BLE001 - cleanup must not block deletes
            _evict_graph_store(collection_name)
            print(
                f"[Semantica] FalkorDB graph cleanup skipped for "
                f"{collection_name!r}: {exc}"
            )

    def get_indexing_pipeline(self, settings, user_id) -> BaseFileIndexIndexing:
        """Define the interface of the indexing pipeline"""
        obj = super().get_indexing_pipeline(settings, user_id)
        # disable the kotaemon vectorstore for this kind of Index
        obj.VS = None
        obj.collection_name = f"kh_index_{self.id}"

        return obj

    def get_retriever_pipelines(
        self, settings: dict, user_id: int, selected: Any = None
    ) -> list["BaseFileIndexRetriever"]:
        retrievers = super().get_retriever_pipelines(settings, user_id, selected)

        for obj in retrievers:
            # disable the kotaemon vectorstore for this kind of Index
            obj.VS = None
            obj.collection_name = f"kh_index_{self.id}"

        return retrievers
