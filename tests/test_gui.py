import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image
from PySide6 import QtCore, QtWidgets

from pdf_to_md.config import ConversionOptions, is_c_drive_path
from pdf_to_md.gpu_monitor import GpuStats
from pdf_to_md.gui import (
    MainWindow,
    SingleInstanceBridge,
    create_app_icon,
    filter_supported_paths,
    format_elapsed,
    format_eta,
    notify_existing_instance,
)
from pdf_to_md.pipeline import JobSummary


@pytest.fixture(scope="module")
def qapp():
    app = QtWidgets.QApplication.instance()
    created = False
    if app is None:
        app = QtWidgets.QApplication([])
        created = True
    yield app
    app.processEvents()
    if created:
        app.quit()


def test_env_temp_is_isolated_off_c_drive():
    assert not is_c_drive_path(os.environ.get("TEMP", ""))
    assert not is_c_drive_path(os.environ.get("TMP", ""))


def test_format_eta():
    assert format_eta(None) == "계산 중..."
    assert format_eta(0) == "곧 완료"
    assert format_eta(42) == "약 42초"
    assert format_eta(125) == "약 2분 5초"
    assert format_eta(3665) == "약 1시간 1분"
    assert format_elapsed(9) == "9초"
    assert format_elapsed(125) == "2분 5초"


def test_filter_supported_paths_rejects_empty_folder_and_dedups(tmp_path: Path):
    pdf = tmp_path / "book.pdf"
    docx = tmp_path / "doc.docx"
    txt = tmp_path / "ignore.txt"
    img_dir = tmp_path / "scans"
    empty_dir = tmp_path / "empty_folder"
    pdf.write_bytes(b"%PDF")
    docx.write_bytes(b"PK")
    txt.write_text("hi", encoding="utf-8")
    img_dir.mkdir()
    Image.new("RGB", (100, 100), "white").save(img_dir / "1.png")
    empty_dir.mkdir()

    filtered = filter_supported_paths([pdf, txt, empty_dir, docx, pdf, img_dir])
    assert filtered == [pdf.resolve(), docx.resolve(), img_dir.resolve()]


def test_main_window_defaults_presets_and_options(qapp, tmp_path: Path):
    win = MainWindow(engine_shutdown_fn=lambda: None)
    assert "font-size: 20pt;" in win.styleSheet()
    assert "font-size: 30pt;" in win.styleSheet()
    assert win.btn_start.minimumHeight() == 76
    opts = win.build_options()

    assert opts.max_side == 2200
    assert opts.use_doc_unwarping is False
    assert opts.auto_split_spreads is True
    assert opts.force_ocr is False
    assert opts.right_to_left is False
    assert opts.include_frontmatter is True
    assert opts.include_page_dividers is False
    assert opts.auto_shutdown_engine is True
    assert opts.page_range is None
    assert opts.output_dir_mode == "beside_source"

    win.btn_preset_fast.click()
    assert win.slider_max_side.value() == 1800
    assert win.build_options().max_side == 1800

    win.btn_preset_hq.click()
    assert win.slider_max_side.value() == 2400
    assert win.build_options().max_side == 2400

    win.slider_max_side.setValue(2000)
    assert win.build_options().max_side == 2000

    win.chk_unwarp.setChecked(True)
    win.chk_force_ocr.setChecked(True)
    win.chk_rtl.setChecked(True)
    win.chk_dividers.setChecked(True)
    win.chk_test_range.setChecked(True)
    win.spin_page_start.setValue(4)
    win.spin_page_end.setValue(2)
    win.radio_single_folder.setChecked(True)
    win.edit_output_dir.setText(str(tmp_path / "out_all"))

    opts2 = win.build_options()
    assert opts2.use_doc_unwarping is True
    assert opts2.auto_split_spreads is True
    assert opts2.force_ocr is True
    assert opts2.right_to_left is True
    assert opts2.include_page_dividers is True
    assert opts2.page_range == (2, 4)
    assert opts2.output_dir_mode == "single_folder"
    assert opts2.output_dir == tmp_path / "out_all"

    # Disabling auto-split disables RTL option cleanly
    win.chk_auto_split.setChecked(False)
    opts3 = win.build_options()
    assert opts3.auto_split_spreads is False
    assert opts3.right_to_left is False

    # Unsupported files dropped into GUI log a clear Korean notice
    bad_file = tmp_path / "notes.hwp"
    bad_file.write_bytes(b"hwp")
    win.add_paths([bad_file])
    assert "지원하지 않는 형식" in win.log_box.toPlainText()
    assert "notes.hwp" in win.log_box.toPlainText()
    win.close()
    win.deleteLater()
    qapp.processEvents()


def test_gui_worker_cancel_and_close_lifecycle(qapp, tmp_path: Path):
    shutdown_spy = MagicMock()

    class SlowFakeRunner:
        def convert_batch(self, inputs, options=None, progress_cb=None, cancel_event=None):
            for _ in range(40):
                if cancel_event is not None and cancel_event.is_set():
                    return [JobSummary(source_path=inputs[0], total_pages=5, processed_pages=1, cancelled=True)]
                time.sleep(0.02)
            return [JobSummary(source_path=inputs[0], total_pages=5, processed_pages=5)]

    win = MainWindow(engine_shutdown_fn=shutdown_spy, runner_factory=SlowFakeRunner)
    p1 = tmp_path / "a.pdf"
    p1.write_bytes(b"%PDF")
    win.add_paths([p1])
    win.start_conversion()
    qapp.processEvents()

    win._on_cancel()
    assert win._worker is not None
    win._worker.wait(3000)
    qapp.processEvents()

    assert "중단됨" in win.lbl_eta.text()
    assert win.bar_batch.value() != 100

    win.close()
    win.deleteLater()
    qapp.processEvents()
    shutdown_spy.assert_called_once()


def test_create_app_icon_writes_valid_ico(tmp_path: Path):
    ico = tmp_path / "app_icon.ico"
    create_app_icon(ico)
    assert ico.exists()
    assert ico.stat().st_size > 100


def test_desktop_shortcut_uses_windows_gui_subsystem_pythonw():
    import struct
    from pdf_to_md.config import APP_ROOT

    pyw = APP_ROOT / ".uv_python" / "cpython-3.11-windows-x86_64-none" / "pythonw.exe"
    if not pyw.exists():
        pytest.skip("Managed pythonw.exe not present in this environment")
    raw = pyw.read_bytes()
    pe_offset = struct.unpack_from("<I", raw, 0x3C)[0]
    subsystem = struct.unpack_from("<H", raw, pe_offset + 24 + 68)[0]
    # IMAGE_SUBSYSTEM_WINDOWS_GUI == 2 (prevents any black console window on launch)
    assert subsystem == 2


def test_gui_displays_live_gpu_badge_boot_status_and_page_preview(qapp, tmp_path: Path):
    class FakeGpuMonitor:
        def read_stats(self):
            return GpuStats(util_pct=72, mem_used_gb=9.5, mem_total_gb=16.0)

        def close(self):
            pass

    class PreviewFakeRunner:
        def convert_batch(self, inputs, options=None, progress_cb=None, cancel_event=None):
            src = inputs[0]
            out_md = tmp_path / "res.md"
            out_md.write_text("# Done\n", encoding="utf-8")
            if progress_cb is not None:
                progress_cb("batch_item", {"index": 1, "total": 1, "source": str(src)})
                progress_cb("file_start", {"source": str(src), "total_pages": 2})
                progress_cb(
                    "status_update",
                    {"phase": "engine_boot", "message": "글자 인식 AI 모델(1.8GB) 그래픽카드에 불러오는 중...", "elapsed_s": 5.0},
                )
                time.sleep(0.25)
                progress_cb("page_done", {"page": 1, "total_pages": 2, "cached": False, "duration_s": 1.8, "preview": "1.1 도메인 모델의 이해"})
                progress_cb("page_done", {"page": 2, "total_pages": 2, "cached": True, "preview": "1.2 엔티티와 밸류"})
                progress_cb("status_update", {"phase": "engine_shutdown", "message": "GPU / WSL 엔진 자동 종료 및 메모리 회수 중..."})
            return [JobSummary(source_path=src, output_md=out_md, total_pages=2, processed_pages=2, elapsed_s=2.1)]

    win = MainWindow(
        engine_shutdown_fn=lambda: None,
        runner_factory=PreviewFakeRunner,
        gpu_monitor=FakeGpuMonitor(),  # type: ignore[arg-type]
    )
    src_pdf = tmp_path / "sample.pdf"
    src_pdf.write_bytes(b"%PDF")
    win.add_paths([src_pdf])
    win.start_conversion()
    assert win._worker is not None

    badge_seen = False
    deadline = time.monotonic() + 3.0
    while win._worker.isRunning() and time.monotonic() < deadline:
        qapp.processEvents()
        if "GPU 72%" in win.lbl_engine_badge.text():
            badge_seen = True
        time.sleep(0.02)
    win._worker.wait(3000)
    qapp.processEvents()

    log_text = win.log_box.toPlainText()
    assert badge_seen
    assert "글자 인식 AI 모델(1.8GB)" in log_text
    assert '[1/2] 완료 (1.8초) | "1.1 도메인 모델의 이해"' in log_text
    assert '[2/2] 캐시에서 불러옴 | "1.2 엔티티와 밸류"' in log_text
    assert "VRAM 점유 0%" in win.lbl_engine_badge.text()

    win.close()
    win.deleteLater()
    qapp.processEvents()


def test_gui_cache_button_displays_size_and_clears_safely(qapp, monkeypatch, tmp_path: Path):
    fake_cache = tmp_path / "isolated_cache"
    job_dir = fake_cache / "jobs" / "abc123"
    job_dir.mkdir(parents=True)
    (job_dir / "page_0001.json").write_bytes(b"z" * (1024 * 1024 + 200000))

    monkeypatch.setattr("pdf_to_md.gui.DEFAULT_CACHE_DIR", fake_cache)
    monkeypatch.setattr(
        QtWidgets.QMessageBox,
        "question",
        lambda *a, **kw: QtWidgets.QMessageBox.StandardButton.Yes,
    )

    win = MainWindow(engine_shutdown_fn=lambda: None)
    assert "MB" in win.btn_clear_cache.text()
    assert win.btn_clear_cache.isEnabled() is True

    win.btn_clear_cache.click()
    assert "0 MB" in win.btn_clear_cache.text()
    assert win.btn_clear_cache.isEnabled() is False
    assert not job_dir.exists()

    win.close()
    win.deleteLater()
    qapp.processEvents()


def test_single_instance_wakeup_screen_snap_and_idle_close_safety(qapp, monkeypatch, tmp_path: Path):
    shutdown_calls: list[int] = []
    monkeypatch.setattr(MainWindow, "_default_shutdown_engine", lambda self: shutdown_calls.append(1))

    win = MainWindow()
    win.show()
    # Push window far off-screen as if DisplayPort disconnected/reconnected
    win.move(-32000, -32000)
    win.hide()

    test_pipe = f"pdf_to_md_test_pipe_{os.getpid()}"
    from PySide6 import QtNetwork

    bridge = SingleInstanceBridge(server_name=test_pipe)
    bridge.show_requested.connect(win.restore_and_raise)
    assert bridge.start() is True
    assert bridge._server.socketOptions() & QtNetwork.QLocalServer.SocketOption.UserAccessOption

    sample_pdf = tmp_path / "wakeup_book.pdf"
    sample_pdf.write_bytes(b"%PDF")
    assert notify_existing_instance(server_name=test_pipe, paths=[str(sample_pdf)]) is True
    for _ in range(10):
        qapp.processEvents()
        time.sleep(0.02)

    assert win.isVisible() is True
    screen = QtWidgets.QApplication.primaryScreen()
    if screen is not None:
        avail = screen.availableGeometry()
        assert win.x() >= avail.left() - 20
        assert win.y() >= avail.top() - 20
    assert sample_pdf.resolve() in win._queued_paths

    bridge.close()
    # Closing an idle window that never started conversion must NOT shut down shared WSL engine!
    win.close()
    win.deleteLater()
    qapp.processEvents()
    assert shutdown_calls == []
