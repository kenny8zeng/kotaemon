"""Index page for the Semantica collection, with the OBIE ontology panel.

The upstream page is a file manager; everything here is additive. The ontology
panel is where a non-technical operator turns "here is how our business works"
into the ontology that gates entity/relation extraction.

Why a panel instead of the generic settings tab: the four ontology settings need
a button next to them (generate / validate), and the generic renderer only
renders widgets. Extending the page keeps the change local to this collection
and leaves every other index untouched.
"""

from __future__ import annotations

import gradio as gr
from ktem.graph_retrieval import (
    GRAPH_RETRIEVAL_ENABLED,
    resolve_graph_retrieval_enabled,
)
from ktem.index.file.ui import FileIndexPage
from ktem.settings import SettingItem

from .index import SemanticaFileIndex
from .obie import OntologyError, generate_ontology, validate_ontology

#: Settings owned by this panel. Kept in sync with SemanticaFileIndex.
OBIE_SETTINGS = (
    GRAPH_RETRIEVAL_ENABLED,
    "obie_business_scenario",
    "obie_ontology_prompt",
    "obie_ontology",
)


class SemanticaIndexPage(FileIndexPage):
    """The Semantica collection page plus the ontology setup panel."""

    def __init__(self, app, index):
        super().__init__(app, index)
        # ``on_building_ui`` runs inside FileIndexPage.__init__, so the panel is
        # appended right after it rather than overridden into the middle of the
        # upstream layout.
        self._render_obie_panel()

    # ---- rendering ---------------------------------------------------

    def _setting_item(self, key: str) -> SettingItem:
        spec = SemanticaFileIndex.get_admin_settings()[key]
        return SettingItem(
            name=spec.get("name", key),
            value=spec.get("value"),
            choices=spec.get("choices") or [],
            metadata=spec.get("metadata") or {},
            component=spec.get("component", "text"),
        )

    def _current(self, key: str):
        """Current value: the index config, falling back to the class default."""
        if key == GRAPH_RETRIEVAL_ENABLED:
            # Legacy configs only carry obie_enabled; show their effective state.
            return resolve_graph_retrieval_enabled(self._index.config or {})
        if key in (self._index.config or {}):
            return self._index.config[key]
        return SemanticaFileIndex.get_admin_settings()[key].get("value")

    def _render_obie_panel(self):
        from ktem.pages.settings import render_setting_item

        with gr.Accordion(label="本体抽取（OBIE）· 管理员", open=False):
            gr.Markdown(
                "用业务场景说明生成本体，再按本体约束从导入文档中自动抽取实体与关系。"
                "**默认关闭**。开启后：新导入的文档自动抽取实体/关系写入图谱，"
                "检索时结合图候选（无候选退基线）；关闭则都不做。"
                "**已导入资料不自动补图**，回填请运行 `scripts/obie_extract_kb.py`。"
                "抽取产生模型调用费用。\n\n"
                "推荐流程：填写业务场景说明 → 生成本体 → 人工审阅修改 → 保存。"
                "人工确认过的本体通常比重新生成更可靠。"
            )
            self.graph_retrieval_enabled = render_setting_item(
                self._setting_item(GRAPH_RETRIEVAL_ENABLED),
                self._current(GRAPH_RETRIEVAL_ENABLED),
            )
            self.obie_business_scenario = render_setting_item(
                self._setting_item("obie_business_scenario"),
                self._current("obie_business_scenario"),
            )
            self.obie_ontology_prompt = render_setting_item(
                self._setting_item("obie_ontology_prompt"),
                self._current("obie_ontology_prompt"),
            )
            self.obie_ontology = render_setting_item(
                self._setting_item("obie_ontology"), self._current("obie_ontology")
            )

            with gr.Row():
                self.obie_primary_btn = gr.Button("生成/校验本体", variant="primary")
                self.obie_regenerate_btn = gr.Button("强制重新生成", variant="secondary")

            self.obie_status = gr.Markdown("")

            self.obie_primary_btn.click(
                self._on_primary,
                inputs=[
                    self.obie_business_scenario,
                    self.obie_ontology_prompt,
                    self.obie_ontology,
                ],
                outputs=[self.obie_ontology, self.obie_status],
            )
            self.obie_regenerate_btn.click(
                self._on_regenerate,
                inputs=[self.obie_business_scenario, self.obie_ontology_prompt],
                outputs=[self.obie_ontology, self.obie_status],
            )

    # ---- actions -----------------------------------------------------

    @staticmethod
    def _format_issues(issues) -> str:
        if not issues:
            return "✅ 本体可用，没有发现问题。"
        lines = ["⚠️ 发现 %d 个问题：" % len(issues)]
        lines += [f"- {issue}" for issue in issues]
        return "\n".join(lines)

    def _save(self, ontology_text: str, enabled) -> str:
        """Persist the panel state into the index config.

        Read-modify-write: the config dict also holds upstream keys (chunk size,
        file limits), so it must not be replaced wholesale. A failure to persist
        is reported to the operator rather than swallowed -- otherwise the
        ontology looks saved and is gone after a reload.
        """
        from ktem.db.engine import engine
        from ktem.index.manager import IndexManager
        from sqlmodel import Session

        with Session(engine) as session:
            manager = IndexManager(session)
            merged = dict(self._index.config or {})
            merged.update(
                {
                    GRAPH_RETRIEVAL_ENABLED: bool(enabled),
                    "obie_business_scenario": self.obie_business_scenario.value,
                    "obie_ontology_prompt": self.obie_ontology_prompt.value,
                    "obie_ontology": ontology_text,
                }
            )
            try:
                manager.update_index(self._index.id, self._index.name, merged)
            except Exception as exc:  # noqa: BLE001 - surfaced to the operator
                return f"❌ 保存失败：{type(exc).__name__}: {exc}"
        self._index.config = merged
        return ""

    def _on_primary(self, scenario: str, prompt: str, ontology_text: str):
        """Default action: validate what is there, generate only when empty.

        Generating over a hand-edited ontology would silently discard reviewed
        work, so overwriting requires the explicit "强制重新生成" button.
        """
        if (ontology_text or "").strip():
            issues = validate_ontology(ontology_text)
            saved = self._save(ontology_text, self.graph_retrieval_enabled.value)
            status = self._format_issues(issues)
            status += "\n\n已有本体，本次只做校验。要重新生成请点「强制重新生成」。"
            return ontology_text, status + (("\n" + saved) if saved else "")
        return self._do_generate(scenario, prompt)

    def _on_regenerate(self, scenario: str, prompt: str):
        # Destructive by design, but only reachable through the second button.
        return self._do_generate(scenario, prompt)

    def _do_generate(self, scenario: str, prompt: str):
        try:
            result = generate_ontology(scenario, prompt)
        except OntologyError as exc:
            # Domain errors are written for the operator; show the message.
            return gr.update(), f"❌ {exc}"
        except Exception as exc:  # noqa: BLE001 - never crash the page
            return gr.update(), f"❌ 生成失败：{type(exc).__name__}: {exc}"

        text = result.to_json()
        status = self._format_issues(result.issues)
        if result.competency_questions:
            status += "\n\n**该本体应能回答的问题：**\n" + "\n".join(
                f"{i}. {q}" for i, q in enumerate(result.competency_questions, 1)
            )
        saved = self._save(text, self.graph_retrieval_enabled.value)
        if saved:
            status += "\n\n" + saved
        return text, status
