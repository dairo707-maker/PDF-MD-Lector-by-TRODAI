"""Regression tests for M16 collapsible in-viewer PDF tools panel and active-document workflows."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication
import pypdf

from pdf_lector.theme.theme_profile import default_profile
from pdf_lector.ui.main_window import MainWindow


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_pdf(path: Path, pages: int = 3) -> Path:
    writer = pypdf.PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def test_viewer_tools_panel_safe_copy_and_inplace_replace_reload(tmp_path: Path) -> None:
    """In-viewer tools panel must pre-load active PDF, open safe copy in new tab, and support in-place reload."""
    app = _ensure_qapp()
    pdf_main = _make_pdf(tmp_path / "informe.pdf", pages=3)
    pdf_extra = _make_pdf(tmp_path / "anexo.pdf", pages=2)

    win = MainWindow(
        default_profile(),
        persist_profile=False,
        sample_pdf_dir=tmp_path / "samples",
    )
    try:
        win.show()
        app.processEvents()
        assert win.open_document_path(pdf_main, switch_to_viewer=True)
        vv = win.viewer_view
        assert vv.tabs.count() == 1

        # Open contextual tools drawer via toolbar/rail toggle
        vv.set_tools_panel_visible(True)
        panel = vv.tools_panel
        assert panel.isVisible()
        assert vv.tools_btn.isChecked()
        assert vv.tools_rail_btn.isChecked()
        assert panel.active_pdf() == pdf_main.resolve()
        assert "informe.pdf" in panel.active_doc_lbl.text()

        # 1. Safe-by-default execution (rotate_pdf -> sibling copy opened in new tab, original untouched)
        assert panel.select_tool("rotate_pdf")
        assert panel.replace_active_cb.isVisible()
        assert panel.replace_active_cb.isChecked() is False
        res_copy = panel.execute_selected_tool()
        assert res_copy is not None and res_copy.success is True
        expected_copy = tmp_path / "informe_rotate_pdf.pdf"
        assert expected_copy.exists()
        assert vv.tabs.count() == 2
        assert vv.current_tab().pdf_path.resolve() == expected_copy.resolve()

        # Switch back to original tab and test destructive tool with explicit in-place replacement
        vv.tabs.setCurrentIndex(0)
        assert vv.current_tab().pdf_path.resolve() == pdf_main.resolve()
        assert vv.current_tab().session.page_count == 3

        assert panel.select_tool("delete_pages")
        # Destructive tool must default to safe copy (unchecked) with warning hint visible
        assert panel.replace_active_cb.isChecked() is False
        assert panel.destructive_hint_lbl.isVisible()
        panel._param_widgets["pages"].setText("3")
        panel.replace_active_cb.setChecked(True)

        tabs_before = vv.tabs.count()
        res_replace = panel.execute_selected_tool()
        assert res_replace is not None and res_replace.success is True
        app.processEvents()

        # Same tab reloaded in-place with updated 2-page PDF and no file lock error
        assert vv.tabs.count() == tabs_before
        reloaded_tab = vv.tabs.widget(0)
        assert reloaded_tab.pdf_path.resolve() == pdf_main.resolve()
        assert reloaded_tab.session.page_count == 2
        assert len(pypdf.PdfReader(str(pdf_main)).pages) == 2

        # 2. Multi-input tool (merge_pdf) uses active PDF as #1 + extra file
        assert panel.select_tool("merge_pdf")
        assert panel.extra_inputs_card.isVisible()
        assert panel.add_extra_input(pdf_extra)
        res_merge = panel.execute_selected_tool()
        assert res_merge is not None and res_merge.success is True
        merged_out = tmp_path / "informe_merge_pdf.pdf"
        assert merged_out.exists()
        assert len(pypdf.PdfReader(str(merged_out)).pages) == 4
        assert vv.current_tab().pdf_path.resolve() == merged_out.resolve()
    finally:
        win.close()
        app.processEvents()


def test_hub_tool_workspace_offers_and_preloads_open_pdf(tmp_path: Path) -> None:
    """Opening ToolWorkspace from Hub or Viewer exposes 1-click 'Usar PDF abierto' and optional preload."""
    app = _ensure_qapp()
    pdf_open = _make_pdf(tmp_path / "contrato.pdf", pages=2)

    win = MainWindow(
        default_profile(),
        persist_profile=False,
        sample_pdf_dir=tmp_path / "samples",
    )
    try:
        win.show()
        app.processEvents()
        assert win.open_document_path(pdf_open, switch_to_viewer=True)

        # From Hub: button is visible and 1-click adds the active PDF
        win.open_tool_workspace("compress_pdf", preload_active_doc=False)
        ws = win._active_tool_workspace
        assert ws is not None
        assert ws.use_active_doc_btn.isVisible()
        assert ws.add_active_document() is True
        assert pdf_open.resolve() in [p.resolve() for p in ws._inputs]

        # From Viewer 'Vista completa': active PDF is preloaded automatically
        win.open_tool_workspace("add_watermark", preload_active_doc=True)
        ws2 = win._active_tool_workspace
        assert ws2 is not None
        assert pdf_open.resolve() in [p.resolve() for p in ws2._inputs]
    finally:
        win.close()
        app.processEvents()
