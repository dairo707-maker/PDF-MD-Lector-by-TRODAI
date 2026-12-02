"""Regression tests for structured multi-line PDF text selection, right-click Copy, and Ctrl+C."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication
from reportlab.pdfgen import canvas as rl_canvas

from pdf_lector.core.pdf_engine import PdfDocumentSession
from pdf_lector.theme.palette import register_embedded_fonts
from pdf_lector.theme.theme_profile import default_profile
from pdf_lector.ui.main_window import MainWindow
from pdf_lector.ui.pdf_canvas import PdfCanvas


def _qapp() -> QApplication:
    app = QApplication.instance() or QApplication(["pytest-m14-copy"])
    register_embedded_fonts(app)
    return app


def _make_out_of_order_multiline_pdf(path: Path) -> Path:
    """Create a PDF whose raw content stream draws Line 2 BEFORE Line 1 (common in exported PDFs)."""
    c = rl_canvas.Canvas(str(path), pagesize=(612, 792))
    c.setFont("Helvetica", 12)
    # Draw visual Line 2 FIRST in stream, then visual Line 1 ABOVE it
    c.drawString(72, 680, "Segunda linea completa del parrafo de lectura.")
    c.drawString(72, 704, "Primera linea completa del informe tecnico.")
    c.showPage()
    c.save()
    return path


def _make_two_column_pdf(path: Path) -> Path:
    """Create a 2-column academic-style PDF with wide prose on both sides of a clean gutter."""
    c = rl_canvas.Canvas(str(path), pagesize=(612, 792))
    c.setFont("Helvetica", 10)
    left_lines = [
        "Columna izquierda linea uno con texto largo.",
        "Columna izquierda linea dos con mas palabras.",
        "Columna izquierda linea tres de prueba real.",
        "Columna izquierda linea cuatro finalizacion.",
    ]
    right_lines = [
        "Columna derecha bloque uno independiente aqui.",
        "Columna derecha bloque dos que no debe mezclarse.",
        "Columna derecha bloque tres totalmente aparte.",
        "Columna derecha bloque cuatro cierre final.",
    ]
    y = 720
    for l_txt, r_txt in zip(left_lines, right_lines):
        c.drawString(54, y, l_txt)
        c.drawString(330, y, r_txt)
        y -= 18
    c.showPage()
    c.save()
    return path


def test_structured_multiline_flow_selection_and_out_of_order_stream(tmp_path: Path) -> None:
    pdf_path = _make_out_of_order_multiline_pdf(tmp_path / "out_of_order.pdf")
    sess = PdfDocumentSession(pdf_path)
    try:
        # Drag from middle of visual Line 1 ("completa...") down-left to middle of visual Line 2 ("Segunda linea")
        # A naive rectangular box would chop the end of Line 1 and the start of Line 2!
        sel_text, quads = sess.select_text_range(0, (145.0, 708.0), (165.0, 684.0))
        lines = sel_text.splitlines()
        assert len(lines) == 2, f"Expected 2 ordered lines, got: {sel_text!r}"
        assert "informe tecnico." in lines[0]
        assert lines[1].startswith("Segunda linea")
        assert len(quads) == 2

        # Reverse drag (from Line 2 up to Line 1) must produce the EXACT same reading order
        rev_text, rev_quads = sess.select_text_range(0, (165.0, 684.0), (145.0, 708.0))
        assert rev_text == sel_text
        assert len(rev_quads) == 2

        # Full rectangular selection must STILL sort visual Line 1 before Line 2 despite reversed PDF stream
        rect_text, rect_quads = sess.select_text_in_rect(0, (60.0, 670.0, 520.0, 720.0))
        rect_lines = rect_text.splitlines()
        assert rect_lines == [
            "Primera linea completa del informe tecnico.",
            "Segunda linea completa del parrafo de lectura.",
        ]
        assert len(rect_quads) == 2
    finally:
        sess.close()


def test_two_column_selection_stays_inside_column(tmp_path: Path) -> None:
    pdf_path = _make_two_column_pdf(tmp_path / "two_col.pdf")
    sess = PdfDocumentSession(pdf_path)
    try:
        # Drag down lines 1..3 inside left column (x=54..250); right column (x=330+) must NOT leak in
        sel_text, quads = sess.select_text_range(0, (54.0, 724.0), (245.0, 686.0))
        lines = sel_text.splitlines()
        assert len(lines) == 3, f"Expected 3 left-column lines, got: {sel_text!r}"
        assert all("izquierda" in ln for ln in lines)
        assert all("derecha" not in ln for ln in lines)
        assert len(quads) == 3
    finally:
        sess.close()


def test_right_click_copy_and_ctrl_c_shortcut_match_structured_selection(tmp_path: Path) -> None:
    app = _qapp()
    pdf_path = _make_out_of_order_multiline_pdf(tmp_path / "copy_ux.pdf")
    win = MainWindow(default_profile(), persist_profile=False, sample_pdf_dir=tmp_path)
    try:
        assert win.open_document_path(pdf_path, switch_to_viewer=True) is True
        win.resize(1120, 740)
        win.show()
        app.processEvents()

        tab = win.viewer_view.current_tab()
        assert tab is not None
        canvas: PdfCanvas = tab._page_canvases[0]

        # Simulate mouse drag from start of Line 1 to end of Line 2
        p_start = canvas._pdf_to_screen_point(70.0, 708.0)
        p_end = canvas._pdf_to_screen_point(460.0, 684.0)

        press = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            p_start,
            p_start,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        move = QMouseEvent(
            QEvent.Type.MouseMove,
            p_end,
            p_end,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        release = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            p_end,
            p_end,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        canvas.mousePressEvent(press)
        canvas.mouseMoveEvent(move)
        canvas.mouseReleaseEvent(release)
        app.processEvents()

        expected = (
            "Primera linea completa del informe tecnico.\n"
            "Segunda linea completa del parrafo de lectura."
        )
        assert canvas.selected_text() == expected

        # 1. Right-click context menu preserves multi-line selection and exposes "Copiar\tCtrl+C"
        cb = QApplication.clipboard()
        assert cb is not None
        cb.setText("")
        menu = canvas.build_context_menu(QPoint(int(p_end.x()), int(p_end.y())))
        copy_actions = [a for a in menu.actions() if "Ctrl+C" in a.text()]
        assert len(copy_actions) == 1
        assert copy_actions[0].isEnabled() is True
        copy_actions[0].trigger()
        app.processEvents()
        assert cb.text() == expected
        menu.deleteLater()

        # 2. Ctrl+C directly on PdfCanvas copies identically
        cb.setText("")
        key_ev = QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_C,
            Qt.KeyboardModifier.ControlModifier,
        )
        canvas.keyPressEvent(key_ev)
        assert key_ev.isAccepted() is True
        assert cb.text() == expected

        # 3. ViewerView Ctrl+C helper copies from active tab even if canvas isn't focused
        cb.setText("")
        copied = win.viewer_view.copy_current_selection()
        assert copied == expected
        assert cb.text() == expected

        # 4. Ctrl+C respects focused QLineEdit (Ctrl+F search box) without hijacking it
        win.viewer_view.open_find_bar()
        win.viewer_view.find_input.setText("informe")
        win.viewer_view.find_input.selectAll()
        win.viewer_view.find_input.setFocus()
        app.processEvents()
        cb.setText("")
        copied_input = win.viewer_view.copy_current_selection()
        assert copied_input == "informe"
        assert cb.text() == "informe"
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()
