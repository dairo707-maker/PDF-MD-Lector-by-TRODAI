"""Collapsible in-viewer contextual PDF Tools side panel operating directly on the open PDF."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from typing import Any

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
import shiboken6

from ..core.i18n import t
from ..core.tools import ToolDefinition, ToolParamSpec, ToolRegistry, ToolResult
from ..theme.palette import MONO_FONT_FAMILY, UI_FONT_FAMILY, get_palette
from .svg_icons import load_svg_icon
from .widgets import AdaptiveButton, StatusTag

# Tools whose output can replace the active PDF in-place (single-file PDF output)
_INPLACE_ELIGIBLE_TOOLS = frozenset(
    {
        "merge_pdf",
        "rotate_pdf",
        "delete_pages",
        "delete_blank_pages",
        "extract_pages",
        "reorder_pages",
        "edit_pdf",
        "add_watermark",
        "add_page_numbers",
        "overlay_pdf",
        "crop_pdf",
        "edit_metadata",
        "resize_pages",
        "compress_pdf",
        "pdf_ocr",
        "optimize_web",
        "flatten_pdf",
        "repair_pdf",
        "protect_pdf",
        "unlock_pdf",
        "sign_pdf",
        "redact_pdf",
        "strip_metadata",
        "edit_bookmarks",
    }
)

# Destructive tools where in-place overwrite stays strictly unchecked by default with warning hint
_DESTRUCTIVE_TOOLS = frozenset(
    {
        "redact_pdf",
        "compress_pdf",
        "delete_pages",
        "delete_blank_pages",
        "flatten_pdf",
        "strip_metadata",
        "unlock_pdf",
        "crop_pdf",
    }
)

# Tools that combine the open PDF with additional user-selected files
_EXTRA_INPUT_TOOLS = frozenset({"merge_pdf", "overlay_pdf", "compare_pdf"})

# Contextual groups displayed inside the Viewer side drawer
VIEWER_TOOL_GROUPS: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
    (
        "organize",
        "Organizar paginas",
        (
            ("rotate_pdf", "rotate"),
            ("delete_pages", "edit"),
            ("extract_pages", "export"),
            ("reorder_pages", "merge"),
            ("split_pdf", "split"),
            ("merge_pdf", "merge"),
            ("delete_blank_pages", "edit"),
        ),
    ),
    (
        "edit",
        "Editar documento",
        (
            ("edit_pdf", "edit"),
            ("add_watermark", "shield"),
            ("add_page_numbers", "edit"),
            ("crop_pdf", "fit_width"),
            ("resize_pages", "fit_width"),
            ("flatten_pdf", "edit"),
            ("edit_metadata", "info"),
            ("edit_bookmarks", "viewer"),
        ),
    ),
    (
        "optimize",
        "Optimizar y convertir",
        (
            ("compress_pdf", "compress"),
            ("pdf_ocr", "ocr"),
            ("convert_from_pdf", "export"),
            ("pdf_to_images", "image"),
            ("optimize_web", "compress"),
            ("check_pdfa", "check"),
        ),
    ),
    (
        "security",
        "Seguridad y firma",
        (
            ("sign_pdf", "sign"),
            ("redact_pdf", "shield"),
            ("protect_pdf", "shield"),
            ("unlock_pdf", "shield"),
            ("strip_metadata", "shield"),
            ("compare_pdf", "compare"),
        ),
    ),
)

_GROUP_TITLES: dict[str, dict[str, str]] = {
    "es": {
        "organize": "Organizar paginas",
        "edit": "Editar documento",
        "optimize": "Optimizar y convertir",
        "security": "Seguridad y firma",
    },
    "en": {
        "organize": "Organize pages",
        "edit": "Edit document",
        "optimize": "Optimize & convert",
        "security": "Security & signature",
    },
    "pt": {
        "organize": "Organizar paginas",
        "edit": "Editar documento",
        "optimize": "Otimizar e converter",
        "security": "Seguranca e assinatura",
    },
}

_PANEL_TEXTS: dict[str, dict[str, str]] = {
    "es": {
        "title": "Herramientas PDF",
        "search": "Filtrar herramienta...",
        "no_pdf": "Abre un PDF para aplicar herramientas directamente aqui.",
        "active_prefix": "PDF activo:",
        "back": "Volver",
        "full_view": "Vista completa",
        "extra_files": "Archivos adicionales (el PDF activo va primero)",
        "add_extra": "Agregar PDF",
        "clear_extra": "Quitar extras",
        "params": "Parametros",
        "output": "Archivo de salida",
        "browse": "Cambiar",
        "replace_cb": "Reemplazar archivo actual (recargar pestana)",
        "destructive_hint": "Accion irreversible: guarda copia por defecto para proteger el original.",
        "run": "Aplicar al PDF actual",
        "open_result": "Abrir resultado",
        "ready": "LISTO",
        "running": "PROCESANDO",
        "done": "COMPLETADO",
        "error": "ERROR",
        "replaced_ok": "PDF actualizado y recargado en la pestana actual.",
    },
    "en": {
        "title": "PDF Tools",
        "search": "Filter tool...",
        "no_pdf": "Open a PDF to run tools directly on it.",
        "active_prefix": "Active PDF:",
        "back": "Back",
        "full_view": "Full view",
        "extra_files": "Additional files (active PDF is first)",
        "add_extra": "Add PDF",
        "clear_extra": "Clear extras",
        "params": "Parameters",
        "output": "Output path",
        "browse": "Change",
        "replace_cb": "Replace current file (reload tab)",
        "destructive_hint": "Destructive action: creates a safe copy by default.",
        "run": "Apply to active PDF",
        "open_result": "Open result",
        "ready": "READY",
        "running": "RUNNING",
        "done": "DONE",
        "error": "ERROR",
        "replaced_ok": "Active PDF replaced and reloaded in current tab.",
    },
    "pt": {
        "title": "Ferramentas PDF",
        "search": "Filtrar ferramenta...",
        "no_pdf": "Abra um PDF para aplicar ferramentas diretamente.",
        "active_prefix": "PDF ativo:",
        "back": "Voltar",
        "full_view": "Tela completa",
        "extra_files": "Arquivos adicionais (PDF ativo primeiro)",
        "add_extra": "Adicionar PDF",
        "clear_extra": "Limpar extras",
        "params": "Parametros",
        "output": "Arquivo de saida",
        "browse": "Alterar",
        "replace_cb": "Substituir arquivo atual (recarregar aba)",
        "destructive_hint": "Acao irreversivel: salva copia por padrao.",
        "run": "Aplicar ao PDF atual",
        "open_result": "Abrir resultado",
        "ready": "PRONTO",
        "running": "PROCESSANDO",
        "done": "CONCLUIDO",
        "error": "ERRO",
        "replaced_ok": "PDF atualizado e recarregado na aba atual.",
    },
}


class ViewerToolsPanel(QFrame):
    """Collapsible right-side drawer in ViewerView running PDF tools directly on the active PDF."""

    close_requested = Signal()
    open_result_requested = Signal(object)
    replace_active_pdf_requested = Signal(object, object)
    open_full_workspace_requested = Signal(str)
    tool_executed = Signal(str, object)

    def __init__(
        self,
        *,
        lang: str = "es",
        mode: str = "dark",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ViewerToolsPanel")
        self.setFixedWidth(340)
        self._lang = lang if lang in ("es", "en", "pt") else "es"
        self._mode = mode if mode in ("dark", "light") else "dark"
        self._active_pdf: Path | None = None
        self._active_pages: int = 0
        self._selected_tool: ToolDefinition | None = None
        self._extra_inputs: list[Path] = []
        self._param_widgets: dict[str, QWidget] = {}
        self._catalog_buttons: list[tuple[QPushButton, str, str, str]] = []
        self._group_headers: list[tuple[QLabel, str]] = []
        self._last_result: ToolResult | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self.title_lbl = QLabel("", self)
        tf = QFont(UI_FONT_FAMILY, 11)
        tf.setWeight(QFont.Weight.Bold)
        self.title_lbl.setFont(tf)
        hdr.addWidget(self.title_lbl, 1)

        self.close_btn = QPushButton("", self)
        self.close_btn.setProperty("role", "GhostAction")
        self.close_btn.setFixedSize(26, 26)
        self.close_btn.clicked.connect(self.close_requested.emit)
        hdr.addWidget(self.close_btn)
        root.addLayout(hdr)

        # Active PDF badge
        self.active_doc_lbl = QLabel("", self)
        self.active_doc_lbl.setProperty("mono", "true")
        self.active_doc_lbl.setProperty("tone", "secondary")
        self.active_doc_lbl.setWordWrap(True)
        root.addWidget(self.active_doc_lbl)

        # Stacked body: 0 = Grouped Catalog, 1 = Contextual Runner
        self.stack = QStackedWidget(self)
        root.addWidget(self.stack, 1)

        self._build_catalog_page()
        self._build_runner_page()
        self.retranslate(self._lang)
        self.apply_theme(self._mode)

    def _build_catalog_page(self) -> None:
        page = QWidget(self.stack)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        self.filter_edit = QLineEdit(page)
        self.filter_edit.textChanged.connect(self._apply_catalog_filter)
        lay.addWidget(self.filter_edit)

        scroll = QScrollArea(page)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        host = QWidget(scroll)
        host.setObjectName("TransparentHost")
        host_lay = QVBoxLayout(host)
        host_lay.setContentsMargins(0, 0, 4, 6)
        host_lay.setSpacing(6)

        for group_key, _fallback_title, items in VIEWER_TOOL_GROUPS:
            g_lbl = QLabel("", host)
            gf = QFont(UI_FONT_FAMILY, 9)
            gf.setWeight(QFont.Weight.Bold)
            g_lbl.setFont(gf)
            g_lbl.setProperty("tone", "muted")
            host_lay.addWidget(g_lbl)
            self._group_headers.append((g_lbl, group_key))

            for tool_id, icon_name in items:
                if tool_id not in ToolRegistry.list_ids():
                    continue
                btn = QPushButton("", host)
                btn.setProperty("role", "GhostAction")
                btn.setMinimumHeight(34)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.setStyleSheet("text-align: left; padding: 6px 10px;")
                btn.clicked.connect(lambda _checked=False, tid=tool_id: self.select_tool(tid))
                host_lay.addWidget(btn)
                self._catalog_buttons.append((btn, tool_id, icon_name, group_key))

        host_lay.addStretch(1)
        scroll.setWidget(host)
        lay.addWidget(scroll, 1)
        self.stack.addWidget(page)

    def _build_runner_page(self) -> None:
        page = QWidget(self.stack)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        self.back_btn = AdaptiveButton("", page, role="GhostAction")
        self.back_btn.clicked.connect(self.show_catalog)
        top_row.addWidget(self.back_btn)

        top_row.addStretch(1)

        self.full_ws_btn = AdaptiveButton("", page, role="GhostAction")
        self.full_ws_btn.clicked.connect(self._emit_open_full_workspace)
        top_row.addWidget(self.full_ws_btn)
        lay.addLayout(top_row)

        self.runner_title_lbl = QLabel("", page)
        rf = QFont(UI_FONT_FAMILY, 11)
        rf.setWeight(QFont.Weight.Bold)
        self.runner_title_lbl.setFont(rf)
        self.runner_title_lbl.setWordWrap(True)
        lay.addWidget(self.runner_title_lbl)

        self.runner_desc_lbl = QLabel("", page)
        self.runner_desc_lbl.setProperty("tone", "secondary")
        self.runner_desc_lbl.setWordWrap(True)
        lay.addWidget(self.runner_desc_lbl)

        scroll = QScrollArea(page)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        form_host = QWidget(scroll)
        form_host.setObjectName("TransparentHost")
        form_lay = QVBoxLayout(form_host)
        form_lay.setContentsMargins(0, 0, 4, 4)
        form_lay.setSpacing(8)

        # Extra inputs block (for merge_pdf, overlay_pdf, compare_pdf)
        self.extra_inputs_card = QFrame(form_host)
        self.extra_inputs_card.setObjectName("CardPanel")
        ex_lay = QVBoxLayout(self.extra_inputs_card)
        ex_lay.setContentsMargins(8, 8, 8, 8)
        ex_lay.setSpacing(6)

        self.extra_hdr_lbl = QLabel("", self.extra_inputs_card)
        self.extra_hdr_lbl.setFont(QFont(UI_FONT_FAMILY, 9, QFont.Weight.Bold))
        ex_lay.addWidget(self.extra_hdr_lbl)

        self.extra_list = QListWidget(self.extra_inputs_card)
        self.extra_list.setMaximumHeight(88)
        ex_lay.addWidget(self.extra_list)

        ex_btns = QHBoxLayout()
        ex_btns.setSpacing(6)
        self.add_extra_btn = AdaptiveButton("", self.extra_inputs_card, role="GhostAction")
        self.add_extra_btn.clicked.connect(self._browse_extra_inputs)
        ex_btns.addWidget(self.add_extra_btn)

        self.clear_extra_btn = AdaptiveButton("", self.extra_inputs_card, role="GhostAction")
        self.clear_extra_btn.clicked.connect(self._clear_extra_inputs)
        ex_btns.addWidget(self.clear_extra_btn)
        ex_lay.addLayout(ex_btns)
        self.extra_inputs_card.setVisible(False)
        form_lay.addWidget(self.extra_inputs_card)

        # Tool parameters
        self.params_card = QFrame(form_host)
        self.params_card.setObjectName("CardPanel")
        p_lay = QVBoxLayout(self.params_card)
        p_lay.setContentsMargins(8, 8, 8, 8)
        p_lay.setSpacing(6)

        self.params_hdr_lbl = QLabel("", self.params_card)
        self.params_hdr_lbl.setFont(QFont(UI_FONT_FAMILY, 9, QFont.Weight.Bold))
        p_lay.addWidget(self.params_hdr_lbl)

        self.params_form = QFormLayout()
        self.params_form.setSpacing(6)
        p_lay.addLayout(self.params_form)
        form_lay.addWidget(self.params_card)

        # Output destination + safe in-place toggle
        self.output_card = QFrame(form_host)
        self.output_card.setObjectName("CardPanel")
        o_lay = QVBoxLayout(self.output_card)
        o_lay.setContentsMargins(8, 8, 8, 8)
        o_lay.setSpacing(6)

        self.output_hdr_lbl = QLabel("", self.output_card)
        self.output_hdr_lbl.setFont(QFont(UI_FONT_FAMILY, 9, QFont.Weight.Bold))
        o_lay.addWidget(self.output_hdr_lbl)

        out_row = QHBoxLayout()
        out_row.setSpacing(6)
        self.output_edit = QLineEdit(self.output_card)
        out_row.addWidget(self.output_edit, 1)

        self.browse_out_btn = AdaptiveButton("", self.output_card, role="GhostAction")
        self.browse_out_btn.clicked.connect(self._browse_output)
        out_row.addWidget(self.browse_out_btn)
        o_lay.addLayout(out_row)

        self.replace_active_cb = QCheckBox("", self.output_card)
        self.replace_active_cb.setChecked(False)
        self.replace_active_cb.toggled.connect(self._on_replace_toggled)
        o_lay.addWidget(self.replace_active_cb)

        self.destructive_hint_lbl = QLabel("", self.output_card)
        self.destructive_hint_lbl.setProperty("tone", "muted")
        self.destructive_hint_lbl.setWordWrap(True)
        self.destructive_hint_lbl.setVisible(False)
        o_lay.addWidget(self.destructive_hint_lbl)
        form_lay.addWidget(self.output_card)

        form_lay.addStretch(1)
        scroll.setWidget(form_host)
        lay.addWidget(scroll, 1)

        # Status + Action Footer
        foot_top = QHBoxLayout()
        self.status_tag = StatusTag("LISTO", tone="accent", parent=page)
        foot_top.addWidget(self.status_tag)
        self.progress_bar = QProgressBar(page)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(6)
        self.progress_bar.setTextVisible(False)
        foot_top.addWidget(self.progress_bar, 1)
        lay.addLayout(foot_top)

        self.summary_lbl = QLabel("", page)
        self.summary_lbl.setProperty("tone", "secondary")
        self.summary_lbl.setWordWrap(True)
        lay.addWidget(self.summary_lbl)

        self.run_btn = AdaptiveButton("", page, role="PrimaryAction")
        self.run_btn.clicked.connect(self.execute_selected_tool)
        lay.addWidget(self.run_btn)

        self.open_result_btn = AdaptiveButton("", page, role="GhostAction")
        self.open_result_btn.setVisible(False)
        self.open_result_btn.clicked.connect(self._emit_open_last_result)
        lay.addWidget(self.open_result_btn)

        self.stack.addWidget(page)

    def set_active_document(self, pdf_path: Path | None, *, page_count: int = 0) -> None:
        self._active_pdf = Path(pdf_path).resolve() if (pdf_path is not None and Path(pdf_path).suffix.lower() == ".pdf") else None
        self._active_pages = max(0, int(page_count))
        self._refresh_active_doc_label()
        if self._selected_tool is not None:
            self._refresh_suggested_output()
            self._refresh_extra_list()

    def active_pdf(self) -> Path | None:
        return self._active_pdf

    def selected_tool_id(self) -> str | None:
        return self._selected_tool.id if self._selected_tool is not None else None

    def show_catalog(self) -> None:
        self.stack.setCurrentIndex(0)

    def select_tool(self, tool_id: str) -> bool:
        try:
            defn = ToolRegistry.get(tool_id)
        except Exception:
            return False
        self._selected_tool = defn
        self._extra_inputs.clear()
        self._last_result = None
        txt = _PANEL_TEXTS[self._lang]

        self.runner_title_lbl.setText(t(defn.title_key, self._lang))
        self.runner_desc_lbl.setText(t(defn.desc_key, self._lang))
        self._rebuild_param_controls(defn)

        needs_extra = defn.id in _EXTRA_INPUT_TOOLS
        self.extra_inputs_card.setVisible(needs_extra)
        self._refresh_extra_list()

        can_replace = defn.id in _INPLACE_ELIGIBLE_TOOLS and defn.output_kind == "file"
        self.replace_active_cb.blockSignals(True)
        self.replace_active_cb.setChecked(False)
        self.replace_active_cb.setVisible(can_replace)
        self.replace_active_cb.blockSignals(False)
        self.destructive_hint_lbl.setVisible(can_replace and defn.id in _DESTRUCTIVE_TOOLS)
        self.output_edit.setEnabled(True)
        self.browse_out_btn.setEnabled(True)

        self._refresh_suggested_output()
        self.status_tag.set_tone("accent", txt["ready"])
        self.progress_bar.setValue(0)
        self.summary_lbl.setText("")
        self.open_result_btn.setVisible(False)
        self.run_btn.setEnabled(self._active_pdf is not None)
        self.stack.setCurrentIndex(1)
        return True

    def _clear_param_form(self) -> None:
        self._param_widgets.clear()
        while self.params_form.rowCount() > 0:
            self.params_form.removeRow(0)

    def _rebuild_param_controls(self, defn: ToolDefinition) -> None:
        self._clear_param_form()
        self.params_card.setVisible(bool(defn.params))
        for spec in defn.params:
            w = self._create_param_widget(spec)
            self._param_widgets[spec.name] = w
            lbl_text = spec.label or spec.name.replace("_", " ").capitalize()
            self.params_form.addRow(lbl_text, w)

    def _create_param_widget(self, spec: ToolParamSpec) -> QWidget:
        parent = self.params_card
        if spec.kind == "bool":
            cb = QCheckBox(parent)
            cb.setChecked(bool(spec.default))
            return cb
        if spec.kind == "choice" or spec.choices:
            combo = QComboBox(parent)
            if spec.allow_custom:
                combo.setEditable(True)
            for ch in (spec.choices or ()):
                combo.addItem(str(ch), ch)
            if spec.default is not None:
                idx = combo.findData(spec.default)
                if idx < 0:
                    idx = combo.findText(str(spec.default))
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            if spec.name == "output_format":
                combo.currentIndexChanged.connect(lambda _i: self._refresh_suggested_output())
            return combo
        if spec.kind == "int":
            sp = QSpinBox(parent)
            sp.setRange(
                int(spec.min_val) if spec.min_val is not None else -100000,
                int(spec.max_val) if spec.max_val is not None else 100000,
            )
            sp.setValue(int(spec.default) if spec.default is not None else 0)
            return sp
        if spec.kind == "float":
            dsp = QDoubleSpinBox(parent)
            dsp.setDecimals(2)
            dsp.setRange(
                float(spec.min_val) if spec.min_val is not None else -10000.0,
                float(spec.max_val) if spec.max_val is not None else 10000.0,
            )
            dsp.setValue(float(spec.default) if spec.default is not None else 0.0)
            return dsp
        edit = QLineEdit(parent)
        if spec.default is not None:
            if isinstance(spec.default, (list, tuple)):
                edit.setText(", ".join(str(x) for x in spec.default))
            else:
                edit.setText(str(spec.default))
        if spec.name in ("password", "user_password", "owner_password"):
            edit.setEchoMode(QLineEdit.EchoMode.Password)
        return edit

    def collect_params(self) -> dict[str, Any]:
        if self._selected_tool is None:
            return {}
        out: dict[str, Any] = {}
        spec_map = {s.name: s for s in self._selected_tool.params}
        for name, widget in self._param_widgets.items():
            spec = spec_map.get(name)
            if isinstance(widget, QCheckBox):
                out[name] = widget.isChecked()
            elif isinstance(widget, QSpinBox):
                out[name] = int(widget.value())
            elif isinstance(widget, QDoubleSpinBox):
                out[name] = float(widget.value())
            elif isinstance(widget, QComboBox):
                data = widget.currentData()
                text = widget.currentText().strip()
                if spec and spec.kind == "int":
                    try:
                        out[name] = int(text) if widget.isEditable() and text else int(data)
                    except (TypeError, ValueError):
                        out[name] = text
                else:
                    out[name] = data if (data is not None and not widget.isEditable()) else text
            elif isinstance(widget, QLineEdit):
                val = widget.text().strip()
                if spec and spec.kind == "list":
                    out[name] = [part.strip() for part in val.split(",") if part.strip()]
                else:
                    out[name] = val
        return out

    def _suggested_ext(self, defn: ToolDefinition, params: dict[str, Any]) -> str:
        if defn.id == "convert_from_pdf":
            fmt = str(params.get("output_format") or "txt").lower().lstrip(".")
            return f".{fmt if fmt else 'txt'}"
        if defn.id in ("check_pdfa", "validate_einvoice"):
            return ".json"
        return ".pdf"

    def _refresh_suggested_output(self) -> None:
        if self._selected_tool is None or self._active_pdf is None:
            self.output_edit.setText("")
            return
        defn = self._selected_tool
        if self.replace_active_cb.isChecked():
            self.output_edit.setText(str(self._active_pdf))
            return
        params = self.collect_params()
        if defn.output_kind == "dir":
            suggested = self._active_pdf.parent / f"{self._active_pdf.stem}_{defn.id}"
        else:
            ext = self._suggested_ext(defn, params)
            suggested = self._active_pdf.parent / f"{self._active_pdf.stem}_{defn.id}{ext}"
        self.output_edit.setText(str(suggested))

    def _on_replace_toggled(self, checked: bool) -> None:
        self.output_edit.setEnabled(not checked)
        self.browse_out_btn.setEnabled(not checked)
        self._refresh_suggested_output()

    def _browse_output(self) -> None:
        if self._selected_tool is None:
            return
        txt = _PANEL_TEXTS[self._lang]
        if self._selected_tool.output_kind == "dir":
            chosen = QFileDialog.getExistingDirectory(self, txt["output"])
            if chosen:
                self.output_edit.setText(chosen)
            return
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            txt["output"],
            self.output_edit.text().strip(),
            "PDF / Archivos (*.pdf *.md *.txt *.docx *.xlsx *.json *.png);;Todos (*.*)",
        )
        if chosen:
            self.output_edit.setText(chosen)

    def add_extra_input(self, path: str | Path) -> bool:
        p = Path(path)
        if not p.exists():
            return False
        resolved = p.resolve()
        if resolved not in self._extra_inputs:
            self._extra_inputs.append(resolved)
            self._refresh_extra_list()
        return True

    def _browse_extra_inputs(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            _PANEL_TEXTS[self._lang]["add_extra"],
            str(self._active_pdf.parent) if self._active_pdf else "",
            "PDF (*.pdf);;Todos (*.*)",
        )
        for f in files:
            self.add_extra_input(f)

    def _clear_extra_inputs(self) -> None:
        self._extra_inputs.clear()
        self._refresh_extra_list()

    def _refresh_extra_list(self) -> None:
        self.extra_list.clear()
        if self._active_pdf is not None:
            self.extra_list.addItem(f"1. [Activo] {self._active_pdf.name}")
        for idx, p in enumerate(self._extra_inputs, start=2):
            self.extra_list.addItem(f"{idx}. {p.name}")

    def execute_selected_tool(self) -> ToolResult | None:
        defn = self._selected_tool
        if defn is None or self._active_pdf is None or not self._active_pdf.exists():
            return None
        txt = _PANEL_TEXTS[self._lang]
        params = self.collect_params()
        inputs = [self._active_pdf, *self._extra_inputs]

        replace_in_place = bool(self.replace_active_cb.isVisible() and self.replace_active_cb.isChecked())
        temp_target: Path | None = None
        if replace_in_place:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self._active_pdf.stem}_inplace_",
                suffix=".pdf",
                dir=str(self._active_pdf.parent),
            )
            os.close(fd)
            temp_target = Path(tmp_name)
            try:
                temp_target.unlink(missing_ok=True)
            except OSError:
                pass
            target_output = temp_target
        else:
            raw_out = self.output_edit.text().strip()
            if not raw_out:
                self._refresh_suggested_output()
                raw_out = self.output_edit.text().strip()
            target_output = Path(raw_out)

        self.status_tag.set_tone("warn", txt["running"])
        self.progress_bar.setValue(15)
        self.open_result_btn.setVisible(False)
        QApplication.processEvents()

        result = defn.run(
            inputs,
            target_output,
            params,
            progress_cb=lambda pct, msg="": self._on_progress(pct, msg),
        )
        self._last_result = result

        if result.success:
            self.progress_bar.setValue(100)
            self.status_tag.set_tone("ok", txt["done"])
            if replace_in_place and temp_target is not None and temp_target.exists():
                self.summary_lbl.setText(txt["replaced_ok"])
                self.replace_active_pdf_requested.emit(self._active_pdf, temp_target)
            else:
                self.summary_lbl.setText(result.summary)
                first_viewable = next(
                    (
                        Path(p)
                        for p in result.output_paths
                        if Path(p).suffix.lower() in (".pdf", ".md", ".markdown") and Path(p).exists()
                    ),
                    None,
                )
                self.open_result_btn.setVisible(first_viewable is not None)
                if first_viewable is not None:
                    self.open_result_requested.emit(first_viewable)
            self.tool_executed.emit(defn.id, result)
        else:
            if temp_target is not None:
                try:
                    temp_target.unlink(missing_ok=True)
                except OSError:
                    pass
            self.status_tag.set_tone("risk", txt["error"])
            self.summary_lbl.setText(result.summary)
        return result

    def _on_progress(self, pct: int, msg: str = "") -> None:
        if shiboken6.isValid(self):
            self.progress_bar.setValue(max(0, min(100, int(pct))))
            if msg:
                self.summary_lbl.setText(msg)

    def _emit_open_last_result(self) -> None:
        if self._last_result is None:
            return
        for p in self._last_result.output_paths:
            path = Path(p)
            if path.exists() and path.suffix.lower() in (".pdf", ".md", ".markdown"):
                self.open_result_requested.emit(path)
                return

    def _emit_open_full_workspace(self) -> None:
        if self._selected_tool is not None:
            self.open_full_workspace_requested.emit(self._selected_tool.id)

    def _apply_catalog_filter(self, query: str) -> None:
        q = (query or "").strip().lower()
        visible_groups: set[str] = set()
        for btn, tid, _icon, gkey in self._catalog_buttons:
            label = btn.text().lower()
            tip = btn.toolTip().lower()
            match = (not q) or (q in label) or (q in tip) or (q in tid.lower())
            btn.setVisible(match)
            if match:
                visible_groups.add(gkey)
        for lbl, gkey in self._group_headers:
            lbl.setVisible(gkey in visible_groups)

    def _refresh_active_doc_label(self) -> None:
        txt = _PANEL_TEXTS[self._lang]
        if self._active_pdf is None:
            self.active_doc_lbl.setText(txt["no_pdf"])
            self.run_btn.setEnabled(False)
        else:
            pg = f" ({self._active_pages} p.)" if self._active_pages > 0 else ""
            self.active_doc_lbl.setText(f"{txt['active_prefix']} {self._active_pdf.name}{pg}")
            self.run_btn.setEnabled(self._selected_tool is not None)

    def retranslate(self, lang: str) -> None:
        self._lang = lang if lang in ("es", "en", "pt") else "es"
        txt = _PANEL_TEXTS[self._lang]
        g_titles = _GROUP_TITLES[self._lang]

        self.title_lbl.setText(txt["title"])
        self.filter_edit.setPlaceholderText(txt["search"])
        self.back_btn.setText(txt["back"])
        self.full_ws_btn.setText(txt["full_view"])
        self.extra_hdr_lbl.setText(txt["extra_files"])
        self.add_extra_btn.setText(txt["add_extra"])
        self.clear_extra_btn.setText(txt["clear_extra"])
        self.params_hdr_lbl.setText(txt["params"])
        self.output_hdr_lbl.setText(txt["output"])
        self.browse_out_btn.setText(txt["browse"])
        self.replace_active_cb.setText(txt["replace_cb"])
        self.destructive_hint_lbl.setText(txt["destructive_hint"])
        self.run_btn.setText(txt["run"])
        self.open_result_btn.setText(txt["open_result"])

        for lbl, gkey in self._group_headers:
            lbl.setText(g_titles.get(gkey, gkey).upper())
        for btn, tid, _icon, _gkey in self._catalog_buttons:
            try:
                defn = ToolRegistry.get(tid)
                btn.setText(t(defn.title_key, self._lang))
                btn.setToolTip(t(defn.desc_key, self._lang))
            except Exception:
                btn.setText(tid)
        if self._selected_tool is not None:
            self.runner_title_lbl.setText(t(self._selected_tool.title_key, self._lang))
            self.runner_desc_lbl.setText(t(self._selected_tool.desc_key, self._lang))
        self._refresh_active_doc_label()

    def apply_theme(self, mode: str) -> None:
        self._mode = "light" if mode == "light" else "dark"
        p = get_palette(self._mode)
        self.setStyleSheet(
            f"QFrame#ViewerToolsPanel {{ background-color: {p['bg_glass_elevated']}; "
            f"border-left: 1px solid {p['border_strong']}; }}"
        )
        self.close_btn.setIcon(load_svg_icon("close", color=p["icon_color"], size=13))
        self.back_btn.setIcon(load_svg_icon("prev", color=p["icon_color"], size=13))
        self.full_ws_btn.setIcon(load_svg_icon("viewer", color=p["icon_color"], size=13))
        self.add_extra_btn.setIcon(load_svg_icon("open", color=p["icon_color"], size=13))
        self.browse_out_btn.setIcon(load_svg_icon("folder", color=p["icon_color"], size=13))
        self.run_btn.setIcon(load_svg_icon("check", color=p["primary_fg"], size=14))
        self.open_result_btn.setIcon(load_svg_icon("viewer", color=p["icon_color"], size=13))
        self.status_tag.apply_theme(self._mode)
        for btn, _tid, icon_name, _gkey in self._catalog_buttons:
            btn.setIcon(load_svg_icon(icon_name, color=p["icon_color"], size=15))
            btn.setIconSize(QSize(15, 15))
