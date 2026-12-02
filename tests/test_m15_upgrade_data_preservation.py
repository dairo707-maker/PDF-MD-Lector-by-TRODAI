"""Regression tests guaranteeing user data, recent files, settings, and open tabs survive updates."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

from PySide6.QtWidgets import QApplication
import pytest
import pypdf

from pdf_lector.core.autosave import SessionAutosaveManager
from pdf_lector.core.bookmarks_store import BookmarksStore
from pdf_lector.core.recent_docs import RecentDocumentsStore
from pdf_lector.core.updater import ReleaseInfo, build_detached_update_script
from pdf_lector.core.usage_insights import LocalUsageInsights
from pdf_lector.theme.theme_profile import default_profile, load_theme_profile
from pdf_lector.ui.about_updater_dialog import AboutUpdaterDialog
from pdf_lector.ui.main_window import MainWindow
from pdf_lector.ui.preferences_dialog import UserPreferences, load_preferences, save_preferences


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


def test_installer_iss_and_update_script_never_wipe_user_appdata(tmp_path: Path) -> None:
    """Inno Setup script and detached updater script must preserve %LOCALAPPDATA% and prior user choices."""
    repo_root = Path(__file__).resolve().parents[1]
    iss_text = (repo_root / "packaging" / "installer.iss").read_text(encoding="utf-8")

    # Explicit upgrade preservation directives in [Setup]
    for directive in (
        "UsePreviousAppDir=yes",
        "UsePreviousGroup=yes",
        "UsePreviousTasks=yes",
        "UsePreviousLanguage=yes",
    ):
        assert directive in iss_text, f"Missing upgrade directive in installer.iss: {directive}"

    # [UninstallDelete] must only clean installation binaries under {app}, never user AppData
    uninst_block = iss_text.split("[UninstallDelete]", 1)[1].split("[Code]", 1)[0].lower()
    for forbidden in ("localappdata", "userappdata", "appdata", "trodai\\pdflector"):
        assert forbidden not in uninst_block

    # Detached updater script must never delete user data directories
    fake_installer = tmp_path / "PDF-MD-Lector-Setup.exe"
    fake_installer.write_bytes(b"MZ")
    script = build_detached_update_script(
        installer_path=fake_installer,
        relaunch_exe=tmp_path / "app" / "PDF-MD-Lector.exe",
        wait_pid=99999,
        log_path=tmp_path / "update.log",
    )
    low = script.lower()
    assert "localappdata" not in low
    assert "rmdir" not in low
    assert "del " not in low
    assert "/lang=" not in low


def test_update_restart_flushes_state_and_restores_open_tabs_and_user_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-app update restart must flush theme/settings, preserve recents/bookmarks/insights, and reopen tabs."""
    app = _ensure_qapp()
    appdata_root = tmp_path / "localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(appdata_root))

    pdf_a = _make_pdf(tmp_path / "informe_anual.pdf", pages=4)
    pdf_b = _make_pdf(tmp_path / "manual_operativo.pdf", pages=3)
    md_doc = tmp_path / "notas_proyecto.md"
    md_doc.write_text("# Plan\n\nContenido guardado.", encoding="utf-8")

    # Pre-populate user preferences, bookmarks, usage insights, and recent/pinned files
    save_preferences(
        UserPreferences(
            annotation_author="Dairo Trocha",
            default_dpi=300,
            default_source_lang="es",
            offline_only=False,
            insights_enabled=True,
            show_button_labels=True,
            continuous_scroll=False,
        )
    )
    insights = LocalUsageInsights()
    insights.record_tool_use("merge_pdf")
    insights.record_tool_use("compress_pdf")
    bookmarks = BookmarksStore()
    bookmarks.add_bookmark(pdf_a, "Capitulo 3", 2)

    recent_store = RecentDocumentsStore()
    win1 = MainWindow(
        default_profile(),
        persist_profile=True,
        recent_store=recent_store,
        insights_store=insights,
        bookmarks_store=bookmarks,
        sample_pdf_dir=tmp_path / "samples",
    )
    try:
        assert win1.open_document_path(pdf_a, switch_to_viewer=True)
        tab_a = win1.viewer_view.current_tab()
        tab_a.set_page(2)
        tab_a.set_zoom(1.5)
        tab_a.set_page_layout_mode("two_page")

        assert win1.open_document_path(md_doc, switch_to_viewer=True)
        assert win1.open_document_path(pdf_b, switch_to_viewer=True)
        win1.recent_docs.toggle_pin(pdf_a)
        win1.viewer_view.tabs.setCurrentIndex(0)

        # Trigger a debounced dark->light profile change (timer still active!)
        win1.apply_profile(replace(win1.current_profile, base_mode="light"), save=True)
        assert win1._profile_save_timer.isActive()

        # Simulate clicking "Actualizar y reiniciar ahora" via AboutUpdaterDialog
        fake_pkg = tmp_path / "PDF-MD-Lector-Setup.exe"
        fake_pkg.write_bytes(b"fake-setup")
        launched_paths: list[Path] = []
        quit_called: list[bool] = []
        dlg = AboutUpdaterDialog(
            current_version="0.4.5",
            has_unsaved_fn=win1.has_unsaved_changes,
            has_active_tasks_fn=lambda: False,
            before_restart_fn=win1.prepare_for_update_restart,
            initial_release=ReleaseInfo(
                version="0.4.6",
                tag_name="v0.4.6",
                notes="Update test",
                html_url="https://example.invalid/release",
                asset_url="https://example.invalid/setup.exe",
                sums_url="https://example.invalid/SHA256SUMS.txt",
                update_available=True,
                asset_name="PDF-MD-Lector-Setup.exe",
            ),
            parent=win1,
        )
        dlg._downloaded_installer_path = fake_pkg
        ok = dlg.install_downloaded_release(
            launcher=lambda installer_path, relaunch_exe=None: launched_paths.append(Path(installer_path)),
            quit_callback=lambda: quit_called.append(True),
        )
        assert ok is True
        assert launched_paths == [fake_pkg]
        assert quit_called == [True]
        dlg.close()

        # Verify pending debounced theme profile was immediately flushed to disk
        assert not win1._profile_save_timer.isActive()
        reloaded_profile = load_theme_profile()
        assert reloaded_profile.base_mode == "light"

        # Verify autosave snapshot was saved as clean_exit + restore_on_next_launch
        snap = SessionAutosaveManager().load_snapshot()
        assert snap is not None
        assert snap.clean_exit is True
        assert snap.restore_on_next_launch is True
        assert snap.active_index == 0
        assert len(snap.tabs) == 3
        assert snap.tabs[0].page_index == 2
        assert abs(snap.tabs[0].zoom - 1.5) < 0.02
        assert snap.tabs[0].layout_mode == "two_page"
    finally:
        win1.close()
        app.processEvents()

    # Simulate fresh launch of the UPDATED app reading the same %LOCALAPPDATA%
    prefs_after = load_preferences()
    assert prefs_after.annotation_author == "Dairo Trocha"
    assert prefs_after.default_dpi == 300
    assert prefs_after.show_button_labels is True
    assert prefs_after.continuous_scroll is False

    recents_after = RecentDocumentsStore()
    recent_paths = [Path(e.path).resolve() for e in recents_after.list_entries()]
    assert pdf_a.resolve() in recent_paths
    assert pdf_b.resolve() in recent_paths
    assert md_doc.resolve() in recent_paths
    assert recents_after.is_pinned(pdf_a) is True

    bookmarks_after = BookmarksStore()
    bm_list = bookmarks_after.list_bookmarks(pdf_a)
    assert any(b.title == "Capitulo 3" and b.page_index == 2 for b in bm_list)

    insights_after = LocalUsageInsights()
    top_tools = [tid for tid, _ in insights_after.get_recommended_tools(limit=4)]
    assert "merge_pdf" in top_tools

    # Re-create MainWindow and run post-update recovery (previous_crashed=False!)
    win2 = MainWindow(
        load_theme_profile(),
        persist_profile=True,
        sample_pdf_dir=tmp_path / "samples2",
    )
    try:
        assert win2.current_profile.base_mode == "light"
        restored = win2.recover_previous_session(previous_crashed=False)
        assert restored == 3
        assert win2.viewer_view.tabs.count() == 3
        assert win2.viewer_view.tabs.currentIndex() == 0
        assert "actualizacion" in win2.recovery_banner_lbl.text().lower()
        assert "inesperado" not in win2.recovery_banner_lbl.text().lower()

        restored_tab = win2.viewer_view.tabs.widget(0)
        assert restored_tab.current_page == 2
        assert restored_tab.page_layout_mode() == "two_page"

        # One-shot flag must be cleared after restore so subsequent normal restarts don't loop
        snap_after = SessionAutosaveManager().load_snapshot()
        assert snap_after is not None
        assert snap_after.restore_on_next_launch is False
    finally:
        win2.close()
        app.processEvents()


def test_legacy_v1_session_snapshot_loads_cleanly_after_upgrade(tmp_path: Path) -> None:
    """Older session_snapshot.json files without restore_on_next_launch/fit_mode/layout_mode load safely."""
    pdf = _make_pdf(tmp_path / "legacy.pdf", pages=2)
    mgr = SessionAutosaveManager(base_dir=tmp_path / "autosave")
    legacy_payload = {
        "version": 1,
        "saved_at_iso": "2026-11-27T18:00:00Z",
        "clean_exit": False,
        "active_index": 0,
        "tabs": [
            {
                "doc_path": str(pdf),
                "doc_type": "pdf",
                "page_index": 1,
                "zoom": 4.5,
                "rotation": 90,
                "scroll_y": 120,
                "dirty": False,
                "annotations": [],
            }
        ],
    }
    mgr.snapshot_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    loaded = mgr.load_snapshot()
    assert loaded is not None
    assert loaded.restore_on_next_launch is False
    assert len(loaded.tabs) == 1
    assert abs(loaded.tabs[0].zoom - 4.5) < 0.01
    assert loaded.tabs[0].fit_mode == "custom"
    assert loaded.tabs[0].layout_mode == "continuous"
    assert mgr.should_offer_recovery(previous_crashed=False) is True
