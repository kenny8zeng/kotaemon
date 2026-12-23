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

import logging
import shutil
from typing import Any

from ktem.graph_retrieval import (
    GRAPH_RETRIEVAL_ENABLED,
    resolve_graph_retrieval_enabled,
)
from ktem.index.file import FileIndex

from ..base import BaseFileIndexIndexing, BaseFileIndexRetriever
from .pipelines import (
    SemanticaIndexingPipeline,
    SemanticaRetrievalPipeline,
    SemanticaVectorStoreFacade,
    _delete_collection_graph,
    _evict_graph_store,
    _evict_vector_store,
    _get_vector_store,
    _semantica_lock,
    semantica_store_dir,
)
from .vector_backend import collection_name_for, vector_backend_name

logger = logging.getLogger(__name__)


def _delete_grove_file_records(kb_id: str) -> None:
    """Best-effort removal of the API's ``grove__files`` rows for this kb.

    The API's file ledger lives outside the index tables; a console delete
    never runs the API worker's teardown, so it is cleared here as well. If
    the API package is unavailable (e.g. a bare UI process) or the table does
    not exist, only a warning is printed -- cleanup must not block deletes.
    """
    try:
        from ktem.api.worker import _delete_file_records

        _delete_file_records(str(kb_id))
    except Exception as exc:  # noqa: BLE001 - cleanup must not block deletes
        print(f"[Semantica] grove__files cleanup skipped for kb {kb_id!r}: {exc}")


class SemanticaFileIndex(FileIndex):
    @classmethod
    def get_admin_settings(cls):
        admin_settings = super().get_admin_settings()

        # remove embedding from admin settings: the semantica vector leg owns
        # embedding (fixed local model), the kotaemon pool is not consulted
        admin_settings.pop("embedding")

        # Graph retrieval switch: on = newly imported documents extract entities
        # and relations per the ontology AND retrieval uses graph candidates;
        # off = neither. Existing documents are not backfilled by this switch --
        # that remains an explicit operator action (scripts/obie_extract_kb.py).
        admin_settings.update(
            {
                GRAPH_RETRIEVAL_ENABLED: {
                    "name": "图检索（导入自动生成图谱并参与检索）",
                    "value": False,
                    "component": "checkbox",
                    "info": (
                        "开=新导入的文档按本体自动抽取实体/关系写入图谱，"
                        "检索时结合图谱候选（G2 合并，无候选退基线）；"
                        "关=都不做。已导入资料不自动补图，需回填请运行 "
                        "scripts/obie_extract_kb.py。"
                    ),
                },
                "obie_business_scenario": {
                    "name": "业务场景说明",
                    "value": "",
                    "component": "text",
                    "info": (
                        "用日常语言描述业务是什么、客户会问哪些问题。"
                        "这段文字会被用来生成本体，请写具体（业务领域、关键实体、"
                        "关心的问题），不要写成宣传语。"
                    ),
                    "metadata": {"lines": 10},
                },
                "obie_ontology_prompt": {
                    "name": "本体生成 Prompt（留空使用默认）",
                    "value": "",
                    "component": "text",
                    "info": (
                        "留空则使用内置默认 Prompt。自定义时可用 "
                        "{business_scenario} 占位符引用上面的业务场景说明；"
                        "不写占位符时，场景说明会追加在末尾。"
                    ),
                    "metadata": {"lines": 8},
                },
                "obie_ontology": {
                    "name": "本体定义（JSON，可人工修改）",
                    "value": "",
                    "component": "text",
                    "info": ("由业务场景生成，或直接粘贴。非空时以这里的定义为准。" "可人工审阅修改后粘回——这通常比重新生成更可靠。"),
                    "metadata": {"lines": 12},
                },
            }
        )
        return admin_settings

    def _setup_indexing_cls(self):
        self._indexing_pipeline_cls = SemanticaIndexingPipeline

    def _setup_file_index_ui_cls(self):
        """Use the Semantica page so the ontology panel is present.

        Overridden here rather than registered through ``FILE_INDEX_UI`` in
        flowsettings: that setting is global to every file index, and the
        ontology panel only makes sense for this collection.
        """
        from .ui import SemanticaIndexPage

        self._index_ui_cls = SemanticaIndexPage

    def _setup_retriever_cls(self):
        self._retriever_pipeline_cls = [SemanticaRetrievalPipeline]

    def _setup_resources(self):
        super()._setup_resources()
        # Wrap the kotaemon vectorstore so the UI delete path
        # (FileIndexPage.delete_event -> self._index._vs.delete(vs_ids)) also
        # cleans the Semantica vector leg; see SemanticaVectorStoreFacade.
        self._vs = SemanticaVectorStoreFacade(self._vs, collection_name_for(self.id))

    def _ledger_vector_ids(self) -> list[str]:
        """Vector ids this index recorded in its relation ledger.

        Read before ``super().on_delete()`` drops the Index table: server
        vector backends outlive the index, so these ids are the only record of
        what has to be removed from the collection.
        """
        from ktem.db.models import engine
        from sqlalchemy import select
        from sqlalchemy.orm import Session

        index_table = getattr(self, "_resources", {}).get("Index")
        if index_table is None:
            return []
        try:
            with Session(engine) as session:
                rows = session.execute(
                    select(index_table.target_id).where(
                        index_table.relation_type == "vector"
                    )
                ).all()
        except Exception as exc:  # noqa: BLE001 - no ledger table, nothing recorded
            logger.warning("vector ledger unreadable for index %s: %s", self.id, exc)
            return []
        return [row[0] for row in rows]

    def on_delete(self):
        backend = vector_backend_name()
        collection_name = collection_name_for(self.id)
        vector_ids = self._ledger_vector_ids() if backend != "faiss" else []
        super().on_delete()
        if backend == "faiss":
            # faiss is a per-index local directory: removing it removes this
            # index's vector leg.
            shutil.rmtree(semantica_store_dir(collection_name), ignore_errors=True)
        elif vector_ids:
            # Server backends outlive the index: delete the vectors recorded in
            # the ledger through the adapter (§3: delete by ledger vector ids).
            try:
                with _semantica_lock:
                    store = _get_vector_store(collection_name)
                    store.delete_vectors(vector_ids)
                print(
                    f"[Semantica] deleted {len(vector_ids)} vectors from "
                    f"{collection_name!r} ({backend})"
                )
            except Exception as exc:  # noqa: BLE001 - cleanup must not block deletes
                print(
                    f"[Semantica] vector leg cleanup skipped for "
                    f"{collection_name!r}: {exc}"
                )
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
        # The vector store cache holds a client bound to this collection; the
        # id may be reused by a new kb, which must not inherit it (faiss too).
        _evict_vector_store(collection_name)
        # Console deletes bypass the API worker, so the API's per-kb file
        # ledger (grove__files) must be cleared here or an id-reusing kb would
        # inherit the deleted kb's file rows as phantom entries.
        _delete_grove_file_records(str(self.id))

    def get_indexing_pipeline(self, settings, user_id) -> BaseFileIndexIndexing:
        """Define the interface of the indexing pipeline"""
        obj = super().get_indexing_pipeline(settings, user_id)
        # disable the kotaemon vectorstore for this kind of Index
        obj.VS = None
        obj.collection_name = collection_name_for(self.id)
        obj.obie_enabled = resolve_graph_retrieval_enabled(self.config)
        obj.obie_ontology = self.config.get("obie_ontology") or ""

        return obj

    def get_retriever_pipelines(
        self, settings: dict, user_id: int, selected: Any = None
    ) -> list["BaseFileIndexRetriever"]:
        retrievers = super().get_retriever_pipelines(settings, user_id, selected)

        for obj in retrievers:
            # disable the kotaemon vectorstore for this kind of Index
            obj.VS = None
            obj.collection_name = collection_name_for(self.id)
            obj.graph_retrieval_enabled = resolve_graph_retrieval_enabled(self.config)

        return retrievers
