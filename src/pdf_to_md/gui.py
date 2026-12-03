from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from PIL import Image, ImageDraw, ImageFont
from PySide6 import QtCore, QtGui, QtNetwork, QtWidgets

from pdf_to_md.checkpoint import (
    cleanup_stale_temp_artifacts,
    clear_jobs_cache,
    format_bytes_human,
    get_jobs_cache_stats,
)
from pdf_to_md.config import (
    APP_ROOT,
    DEFAULT_CACHE_DIR,
    DEFAULT_MAX_SIDE,
    DEFAULT_SAFE_OUTPUT_ROOT,
    DEFAULT_TEMP_DIR,
    MAX_MAX_SIDE,
    MIN_MAX_SIDE,
    AppSettings,
    ConversionOptions,
    clamp_max_side,
    enforce_non_c_env,
    load_app_settings,
    resolve_resource_path,
    save_app_settings,
)
from pdf_to_md.doctor import DoctorReport, SystemDoctor
from pdf_to_md.engine_installer import InstallResult, LocalEngineInstaller, WSL_ENABLE_COMMAND
from pdf_to_md.gpu_monitor import GpuMonitor, GpuStats
from pdf_to_md.pipeline import ConversionJobRunner, JobSummary
from pdf_to_md.preprocess import collect_image_folder
from pdf_to_md.secret_store import protect_secret, unprotect_secret
from pdf_to_md.self_test import run_self_test
from pdf_to_md.vision_api_backend import VISION_API_PRESETS, check_vision_api_connection
from pdf_to_md.wsl_engine import WslEngineManager

SUPPORTED_FILE_EXTS = {".pdf", ".docx"}
DEFAULT_ICON_PATH = resolve_resource_path("assets/app_icon.ico")
SINGLE_INSTANCE_SERVER_NAME = "pdf_to_markdown_app_instance_v1"

# Keep references to retiring worker threads on abrupt window close so Qt never aborts on running QThread.
_RETIRING_WORKERS: list[QtCore.QThread] = []


def notify_existing_instance(server_name: str = SINGLE_INSTANCE_SERVER_NAME, paths: list[str] | None = None) -> bool:
    """If another GUI instance is listening, ask it to come to the front (and optionally queue paths)."""
    sock = QtNetwork.QLocalSocket()
    sock.connectToServer(server_name)
    if not sock.waitForConnected(350):
        return False
    try:
        payload = {"cmd": "SHOW", "paths": paths or []}
        import json

        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        sock.write(data)
        sock.flush()
        QtCore.QCoreApplication.processEvents()
        sock.waitForBytesWritten(350)
        QtCore.QCoreApplication.processEvents()
        sock.waitForDisconnected(150)
        return True
    finally:
        sock.disconnectFromServer()


class SingleInstanceBridge(QtCore.QObject):
    """Local IPC server that brings the existing window to the foreground on second launch."""

    show_requested = QtCore.Signal(list)

    def __init__(self, server_name: str = SINGLE_INSTANCE_SERVER_NAME, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._server_name = server_name
        self._server = QtNetwork.QLocalServer(self)
        self._server.newConnection.connect(self._on_new_connection)

    def start(self) -> bool:
        QtNetwork.QLocalServer.removeServer(self._server_name)
        self._server.setSocketOptions(QtNetwork.QLocalServer.SocketOption.UserAccessOption)
        return self._server.listen(self._server_name)

    def close(self) -> None:
        if self._server.isListening():
            self._server.close()
        QtNetwork.QLocalServer.removeServer(self._server_name)

    def _on_new_connection(self) -> None:
        import json

        while self._server.hasPendingConnections():
            conn = self._server.nextPendingConnection()
            if conn is None:
                continue
            state = {"buf": bytearray(), "done": False}

            def _finish(c: QtNetwork.QLocalSocket = conn, st: dict = state) -> None:
                if st["done"]:
                    return
                st["done"] = True
                if c.bytesAvailable() > 0:
                    st["buf"].extend(bytes(c.readAll()))
                raw = bytes(st["buf"]).decode("utf-8", errors="replace").strip()
                paths: list[Path] = []
                if raw:
                    try:
                        msg = json.loads(raw.splitlines()[0])
                        if isinstance(msg, dict):
                            paths = [Path(p) for p in msg.get("paths", []) if p]
                    except Exception:
                        pass
                self.show_requested.emit(paths)
                c.disconnectFromServer()
                c.deleteLater()

            def _on_ready(c: QtNetwork.QLocalSocket = conn, st: dict = state) -> None:
                st["buf"].extend(bytes(c.readAll()))
                if b"\n" in st["buf"]:
                    _finish(c, st)

            conn.readyRead.connect(_on_ready)
            conn.disconnected.connect(_finish)
            QtCore.QTimer.singleShot(500, _finish)
            if conn.bytesAvailable() > 0:
                _on_ready()


def format_elapsed(seconds: float) -> str:
    """Format elapsed seconds into a compact Korean duration string."""
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}초"
    mins, rem_sec = divmod(sec, 60)
    if mins < 60:
        return f"{mins}분 {rem_sec}초" if rem_sec else f"{mins}분"
    hours, rem_min = divmod(mins, 60)
    return f"{hours}시간 {rem_min}분" if rem_min else f"{hours}시간"


def format_eta(seconds: float | None) -> str:
    """Format remaining seconds into an easy-to-read Korean ETA string."""
    if seconds is None:
        return "계산 중..."
    sec = max(0, int(round(seconds)))
    if sec == 0:
        return "곧 완료"
    if sec < 60:
        return f"약 {sec}초"
    mins, rem_sec = divmod(sec, 60)
    if mins < 60:
        return f"약 {mins}분 {rem_sec}초" if rem_sec else f"약 {mins}분"
    hours, rem_min = divmod(mins, 60)
    return f"약 {hours}시간 {rem_min}분" if rem_min else f"약 {hours}시간"


def filter_supported_paths(paths: list[Path | str], existing: list[Path] | None = None) -> list[Path]:
    """Filter dropped/selected paths to supported .pdf/.docx files and non-empty image folders."""
    seen: set[Path] = {p.resolve() for p in (existing or [])}
    accepted: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            continue
        rp = p.resolve()
        if rp in seen:
            continue
        if p.is_dir():
            if not collect_image_folder(p):
                continue
            seen.add(rp)
            accepted.append(rp)
        elif p.is_file() and p.suffix.lower() in SUPPORTED_FILE_EXTS:
            seen.add(rp)
            accepted.append(rp)
    return accepted


def create_app_icon(icon_path: Path = DEFAULT_ICON_PATH) -> Path:
    """Generate a crisp multi-size PDF-to-Markdown application .ico file."""
    icon_path.parent.mkdir(parents=True, exist_ok=True)
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle([12, 12, 244, 244], radius=48, fill=(37, 99, 235, 255))
    draw.rounded_rectangle([54, 42, 186, 206], radius=16, fill=(255, 255, 255, 255))
    draw.polygon([(148, 42), (186, 80), (148, 80)], fill=(191, 219, 254, 255))
    draw.rounded_rectangle([74, 88, 164, 102], radius=5, fill=(148, 163, 184, 255))
    draw.rounded_rectangle([74, 114, 150, 128], radius=5, fill=(148, 163, 184, 255))
    draw.rounded_rectangle([114, 146, 226, 214], radius=18, fill=(16, 185, 129, 255))

    try:
        font = ImageFont.truetype("arialbd.ttf", 40)
    except Exception:
        font = ImageFont.load_default()
    draw.text((137, 158), "MD", fill=(255, 255, 255, 255), font=font)

    img.save(icon_path, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
    return icon_path


class QueueListWidget(QtWidgets.QListWidget):
    """List widget accepting drag-and-drop for multiple files and folders."""

    paths_dropped = QtCore.Signal(list)

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DragDropMode.DropOnly)
        self.setAlternatingRowColors(True)

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QtGui.QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QtGui.QDropEvent) -> None:
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        local_paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        if local_paths:
            self.paths_dropped.emit(local_paths)
            event.acceptProposedAction()


class ConversionWorker(QtCore.QThread):
    """Background worker executing ConversionJobRunner without freezing the UI."""

    batch_progress = QtCore.Signal(int, int, str)
    page_progress = QtCore.Signal(int, int, str, object)
    status_update = QtCore.Signal(str, str)
    item_status = QtCore.Signal(str, str)
    log_message = QtCore.Signal(str)
    finished_batch = QtCore.Signal(list)
    failed_batch = QtCore.Signal(str)

    def __init__(
        self,
        inputs: list[Path],
        options: ConversionOptions,
        cancel_event: threading.Event,
        runner_factory: Callable[[], ConversionJobRunner] = ConversionJobRunner,
    ) -> None:
        super().__init__()
        self.inputs = inputs
        self.options = options
        self.cancel_event = cancel_event
        self._runner_factory = runner_factory

    def run(self) -> None:
        runner = self._runner_factory()
        current_file_start = time.perf_counter()
        last_page_t = current_file_start
        ocr_page_durations: list[float] = []

        def on_progress(event: str, payload: dict) -> None:
            nonlocal current_file_start, last_page_t
            if event == "batch_item":
                idx = int(payload["index"])
                total = int(payload["total"])
                src = str(payload["source"])
                current_file_start = time.perf_counter()
                last_page_t = current_file_start
                ocr_page_durations.clear()
                self.batch_progress.emit(idx, total, src)
                self.item_status.emit(src, "변환 중...")
                self.log_message.emit(f"[{idx}/{total}] 시작: {Path(src).name}")
            elif event == "c_drive_redirect":
                self.log_message.emit(
                    f"※ C 드라이브 용량 보호를 위해 결과를 {payload['out_dir']} 에 저장합니다."
                )
            elif event == "file_start":
                total_p = int(payload["total_pages"])
                self.page_progress.emit(0, total_p, "준비 중", None)
                self.status_update.emit("file_start", f"총 {total_p}쪽 작업 준비 중...")
            elif event == "status_update":
                phase = str(payload.get("phase") or "")
                msg = str(payload.get("message") or "")
                self.status_update.emit(phase, msg)
            elif event == "page_done":
                now = time.perf_counter()
                dt = now - last_page_t
                last_page_t = now
                p = int(payload["page"])
                total_p = int(payload["total_pages"])
                cached = bool(payload.get("cached", False))
                dur_val = payload.get("duration_s")
                preview = str(payload.get("preview") or "").strip()
                if not cached and dt > 0.15:
                    ocr_page_durations.append(dt)
                eta_s: float | None = None
                remaining = max(0, total_p - p)
                if remaining == 0:
                    eta_s = 0.0
                elif ocr_page_durations:
                    recent = ocr_page_durations[-10:]
                    eta_s = (sum(recent) / len(recent)) * remaining
                status_tag = "캐시됨" if cached else "완료"
                self.page_progress.emit(p, total_p, status_tag, eta_s)

                dur_note = ""
                if not cached and isinstance(dur_val, (int, float)):
                    dur_note = f" ({float(dur_val):.1f}초)"
                preview_note = f' | "{preview}"' if preview else ""
                if cached:
                    self.log_message.emit(f"  [{p}/{total_p}] 캐시에서 불러옴{preview_note}")
                else:
                    self.log_message.emit(f"  [{p}/{total_p}] 완료{dur_note}{preview_note}")

        try:
            summaries = runner.convert_batch(
                self.inputs,
                options=self.options,
                progress_cb=on_progress,
                cancel_event=self.cancel_event,
            )
            for s in summaries:
                src_str = str(s.source_path)
                if s.error:
                    self.item_status.emit(src_str, f"실패 ({s.error})")
                    self.log_message.emit(f"오류: {s.source_path.name} -> {s.error}")
                elif s.cancelled:
                    self.item_status.emit(src_str, f"중단됨 ({s.processed_pages}/{s.total_pages}쪽)")
                    self.log_message.emit(f"중단됨: {s.source_path.name} (이어하기 캐시 저장됨)")
                elif s.failed_pages:
                    self.item_status.emit(src_str, f"부분 완료 (실패 쪽: {s.failed_pages})")
                    self.log_message.emit(f"부분 완료: {s.source_path.name} -> {s.output_md}")
                else:
                    self.item_status.emit(src_str, f"완료 ({s.elapsed_s:.1f}초)")
                    self.log_message.emit(f"완료: {s.source_path.name} -> {s.output_md}")
            self.finished_batch.emit(summaries)
        except Exception as exc:
            self.failed_batch.emit(f"{type(exc).__name__}: {exc}")


class EngineInstallWorker(QtCore.QThread):
    """Runs LocalEngineInstaller in a background thread with live progress and cancellation."""

    progress = QtCore.Signal(int, str, str)
    finished_install = QtCore.Signal(object)

    def __init__(
        self,
        installer: LocalEngineInstaller,
        cancel_event: threading.Event,
        force: bool = False,
        parent: QtCore.QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._installer = installer
        self._cancel_event = cancel_event
        self._force = force

    def run(self) -> None:
        res = self._installer.install(
            progress_cb=lambda pct, stage, msg: self.progress.emit(pct, stage, msg),
            cancel_event=self._cancel_event,
            force=self._force,
        )
        self.finished_install.emit(res)


class EngineSettingsDialog(QtWidgets.QDialog):
    """2-tab dialog for hardware diagnostics / 1-click WSL engine installer and Vision API settings."""

    def __init__(
        self,
        settings: AppSettings,
        settings_path: Path | None = None,
        doctor: SystemDoctor | None = None,
        installer: LocalEngineInstaller | None = None,
        initial_tab: int = 0,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._settings_path = settings_path
        self._doctor = doctor or SystemDoctor(settings=settings)
        self._installer = installer or LocalEngineInstaller(settings=settings, doctor=self._doctor)
        self._install_worker: EngineInstallWorker | None = None
        self._install_cancel = threading.Event()
        self._last_report: DoctorReport | None = None
        self._saved_key_dpapi = settings.vision_api_key_dpapi
        self.setWindowTitle("환경 진단 · OCR 엔진 설정")
        self.setMinimumWidth(840)
        self._build_ui()
        self.tabs.setCurrentIndex(initial_tab)
        self.refresh_diagnostics(probe_wsl_internals=False)

    def _build_ui(self) -> None:
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(16)

        self.tabs = QtWidgets.QTabWidget()
        layout.addWidget(self.tabs, 1)

        # --- Tab 1: Diagnostics & 1-Click Local Engine Installer ---
        diag_tab = QtWidgets.QWidget()
        diag_lay = QtWidgets.QVBoxLayout(diag_tab)
        diag_lay.setSpacing(12)

        self.diag_box = QtWidgets.QPlainTextEdit()
        self.diag_box.setReadOnly(True)
        self.diag_box.setMinimumHeight(210)
        diag_lay.addWidget(self.diag_box)

        self.wsl_help_row = QtWidgets.QWidget()
        wsl_help_lay = QtWidgets.QHBoxLayout(self.wsl_help_row)
        wsl_help_lay.setContentsMargins(0, 0, 0, 0)
        self.lbl_wsl_cmd = QtWidgets.QLabel(f"WSL2 활성화 명령어 (관리자 PowerShell): {WSL_ENABLE_COMMAND}")
        self.btn_copy_wsl_cmd = QtWidgets.QPushButton("명령어 복사")
        self.btn_copy_wsl_cmd.clicked.connect(self._on_copy_wsl_cmd)
        wsl_help_lay.addWidget(self.lbl_wsl_cmd, 1)
        wsl_help_lay.addWidget(self.btn_copy_wsl_cmd)
        self.wsl_help_row.setVisible(False)
        diag_lay.addWidget(self.wsl_help_row)

        self.bar_install = QtWidgets.QProgressBar()
        self.bar_install.setRange(0, 100)
        self.bar_install.setValue(0)
        self.bar_install.setVisible(False)
        diag_lay.addWidget(self.bar_install)

        self.install_log = QtWidgets.QPlainTextEdit()
        self.install_log.setReadOnly(True)
        self.install_log.setMaximumHeight(160)
        self.install_log.setVisible(False)
        diag_lay.addWidget(self.install_log)

        diag_btn_row = QtWidgets.QHBoxLayout()
        self.btn_recheck = QtWidgets.QPushButton("정밀 환경 진단")
        self.btn_recheck.clicked.connect(lambda: self.refresh_diagnostics(probe_wsl_internals=True))
        self.btn_shortcut = QtWidgets.QPushButton("바탕화면 바로가기 만들기")
        self.btn_shortcut.clicked.connect(self._on_create_shortcut)
        self.btn_install_engine = QtWidgets.QPushButton("원클릭 AI 엔진 자동 설치")
        self.btn_install_engine.setObjectName("PrimaryButton")
        self.btn_install_engine.clicked.connect(self._on_start_install)
        self.btn_cancel_install = QtWidgets.QPushButton("설치 중단")
        self.btn_cancel_install.setVisible(False)
        self.btn_cancel_install.clicked.connect(self._on_cancel_install)
        diag_btn_row.addWidget(self.btn_recheck)
        diag_btn_row.addWidget(self.btn_shortcut)
        diag_btn_row.addStretch(1)
        diag_btn_row.addWidget(self.btn_cancel_install)
        diag_btn_row.addWidget(self.btn_install_engine)
        diag_lay.addLayout(diag_btn_row)

        self.tabs.addTab(diag_tab, "1. 환경 진단 · 원클릭 엔진 설치")

        # --- Tab 2: OCR Backend Switch & Vision API Settings ---
        api_tab = QtWidgets.QWidget()
        api_tab_lay = QtWidgets.QVBoxLayout(api_tab)
        api_tab_lay.setSpacing(14)

        mode_group = QtWidgets.QGroupBox("스캔 OCR 엔진 선택")
        mode_lay = QtWidgets.QVBoxLayout(mode_group)
        self.radio_local = QtWidgets.QRadioButton("로컬 GPU 엔진 (WSL2 + vLLM · NVIDIA 8GB+ · 무제한 무료)")
        self.radio_api = QtWidgets.QRadioButton("Vision API 모드 (Ollama · LM Studio · OpenAI · Gemini)")
        if self._settings.ocr_backend == "vision_api":
            self.radio_api.setChecked(True)
        else:
            self.radio_local.setChecked(True)
        mode_lay.addWidget(self.radio_local)
        mode_lay.addWidget(self.radio_api)
        api_tab_lay.addWidget(mode_group)

        self.api_group = QtWidgets.QGroupBox("Vision API 연결 설정 (OpenAI 호환 규격)")
        api_lay = QtWidgets.QVBoxLayout(self.api_group)

        preset_row = QtWidgets.QHBoxLayout()
        preset_row.addWidget(QtWidgets.QLabel("프리셋:"))
        for _, (label, url, model) in VISION_API_PRESETS.items():
            btn = QtWidgets.QPushButton(label.split(" ")[0])
            btn.setToolTip(f"{label} ({url})")
            btn.clicked.connect(lambda _=False, u=url, m=model: self._apply_preset(u, m))
            preset_row.addWidget(btn)
        preset_row.addStretch(1)
        api_lay.addLayout(preset_row)

        form = QtWidgets.QFormLayout()
        self.edit_api_url = QtWidgets.QLineEdit(self._settings.vision_api_base_url)
        self.edit_api_model = QtWidgets.QLineEdit(self._settings.vision_api_model)
        self.edit_api_key = QtWidgets.QLineEdit()
        self.edit_api_key.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        if self._saved_key_dpapi:
            self.edit_api_key.setPlaceholderText("Windows 계정 암호화 키 저장됨 (변경 시에만 입력)")
        else:
            self.edit_api_key.setPlaceholderText("로컬 Ollama/LM Studio는 비워 두셔도 됩니다")
        self.chk_clear_key = QtWidgets.QCheckBox("저장된 API 키 삭제")
        self.chk_clear_key.setEnabled(bool(self._saved_key_dpapi))

        form.addRow("API 주소 (Base URL):", self.edit_api_url)
        form.addRow("모델명:", self.edit_api_model)
        form.addRow("API 키:", self.edit_api_key)
        form.addRow("", self.chk_clear_key)
        api_lay.addLayout(form)

        test_row = QtWidgets.QHBoxLayout()
        self.btn_test_api = QtWidgets.QPushButton("연결 테스트")
        self.btn_test_api.clicked.connect(self._on_test_connection)
        self.lbl_test_status = QtWidgets.QLabel("")
        self.lbl_test_status.setWordWrap(True)
        test_row.addWidget(self.btn_test_api)
        test_row.addWidget(self.lbl_test_status, 1)
        api_lay.addLayout(test_row)

        hint = QtWidgets.QLabel(
            "※ Vision API 키는 현재 Windows 계정 전용 암호화(DPAPI)로 안전하게 저장됩니다.\n"
            "※ Vision API 모드에서는 좌표 환각 없이 본문·표·코드·쪽수 마크다운 변환에 집중합니다."
        )
        hint.setObjectName("HintLabel")
        api_lay.addWidget(hint)
        api_tab_lay.addWidget(self.api_group)

        self.radio_api.toggled.connect(self.api_group.setEnabled)
        self.api_group.setEnabled(self.radio_api.isChecked())
        self.tabs.addTab(api_tab, "2. OCR 모드 · Vision API 설정")

        btn_row = QtWidgets.QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_close_cancel = QtWidgets.QPushButton("닫기")
        self.btn_save = QtWidgets.QPushButton("설정 저장")
        self.btn_save.setObjectName("PrimaryButton")
        self.btn_close_cancel.clicked.connect(self.reject)
        self.btn_save.clicked.connect(self._on_save)
        btn_row.addWidget(self.btn_close_cancel)
        btn_row.addWidget(self.btn_save)
        layout.addLayout(btn_row)

    def refresh_diagnostics(self, probe_wsl_internals: bool = False) -> DoctorReport:
        rep = self._doctor.diagnose(probe_wsl_internals=probe_wsl_internals)
        self._last_report = rep
        self.diag_box.setPlainText(rep.format_human())
        self.wsl_help_row.setVisible(rep.os_name.lower() == "windows" and not rep.wsl_available)
        if rep.local_engine_ready:
            self.btn_install_engine.setText("엔진 점검 · 복구 (준비됨)")
            self.btn_install_engine.setEnabled(True)
        elif rep.can_install_local_engine and rep.wsl_available:
            self.btn_install_engine.setText("원클릭 AI 엔진 자동 설치")
            self.btn_install_engine.setEnabled(True)
        else:
            self.btn_install_engine.setText("로컬 엔진 조건 미충족 (Vision API 권장)")
            self.btn_install_engine.setEnabled(False)
        return rep

    def _on_copy_wsl_cmd(self) -> None:
        cb = QtWidgets.QApplication.clipboard()
        if cb is not None:
            cb.setText(WSL_ENABLE_COMMAND)
        self.install_log.setVisible(True)
        self.install_log.appendPlainText(f"[복사됨] 관리자 PowerShell에 붙여넣으세요: {WSL_ENABLE_COMMAND}")

    def _on_create_shortcut(self) -> None:
        import subprocess

        script = resolve_resource_path("scripts/create_shortcut.ps1")
        self.install_log.setVisible(True)
        if not script.exists():
            self.install_log.appendPlainText(f"바로가기 스크립트를 찾지 못했습니다: {script}")
            return
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
                timeout=15,
            )
            if proc.returncode == 0:
                self.install_log.appendPlainText("[완료] 바탕화면에 'PDF to Markdown 변환기' 바로가기를 만들었습니다.")
            else:
                self.install_log.appendPlainText(f"[오류] 바로가기 생성 실패: {proc.stderr.strip() or proc.stdout.strip()}")
        except Exception as exc:
            self.install_log.appendPlainText(f"[오류] 바로가기 생성 실패: {exc}")

    def _on_start_install(self) -> None:
        if self._install_worker is not None and self._install_worker.isRunning():
            return
        self._install_cancel.clear()
        self.bar_install.setVisible(True)
        self.bar_install.setValue(0)
        self.install_log.setVisible(True)
        self.install_log.clear()
        self.btn_install_engine.setEnabled(False)
        self.btn_recheck.setEnabled(False)
        self.btn_cancel_install.setVisible(True)
        self.btn_cancel_install.setEnabled(True)
        force_repair = bool(self._last_report and self._last_report.local_engine_ready)
        self._install_worker = EngineInstallWorker(
            self._installer, self._install_cancel, force=force_repair, parent=self
        )
        self._install_worker.progress.connect(self._on_install_progress)
        self._install_worker.finished_install.connect(self._on_install_finished)
        self._install_worker.start()

    def _on_cancel_install(self) -> None:
        self._install_cancel.set()
        self.btn_cancel_install.setEnabled(False)
        self.install_log.appendPlainText("설치 중단 요청됨...")

    def _on_install_progress(self, pct: int, _stage: str, msg: str) -> None:
        self.bar_install.setValue(max(0, min(100, pct)))
        self.install_log.appendPlainText(msg)

    def _on_install_finished(self, result: object) -> None:
        self.btn_cancel_install.setVisible(False)
        self.btn_recheck.setEnabled(True)
        if isinstance(result, InstallResult):
            self.install_log.appendPlainText(result.message)
            if result.ok:
                self.bar_install.setValue(100)
        self.refresh_diagnostics(probe_wsl_internals=True)

    def _apply_preset(self, url: str, model: str) -> None:
        self.edit_api_url.setText(url)
        self.edit_api_model.setText(model)

    def _resolve_current_key_for_test(self) -> str:
        typed = self.edit_api_key.text().strip()
        if typed:
            return typed
        if self.chk_clear_key.isChecked() or not self._saved_key_dpapi:
            return ""
        try:
            return unprotect_secret(self._saved_key_dpapi)
        except Exception:
            return ""

    def _on_test_connection(self) -> None:
        ok, msg = check_vision_api_connection(
            self.edit_api_url.text().strip(),
            self.edit_api_model.text().strip(),
            api_key=self._resolve_current_key_for_test(),
        )
        prefix = "성공 — " if ok else "실패 — "
        self.lbl_test_status.setText(prefix + msg)

    def _on_save(self) -> None:
        self._settings.ocr_backend = "vision_api" if self.radio_api.isChecked() else "local_wsl"
        self._settings.vision_api_base_url = self.edit_api_url.text().strip() or "http://127.0.0.1:11434/v1"
        self._settings.vision_api_model = self.edit_api_model.text().strip() or "qwen2.5vl:7b"

        typed_key = self.edit_api_key.text().strip()
        if self.chk_clear_key.isChecked():
            self._settings.vision_api_key_dpapi = ""
        elif typed_key:
            self._settings.vision_api_key_dpapi = protect_secret(typed_key)

        save_app_settings(self._settings, settings_path=self._settings_path)
        self.accept()

    def updated_settings(self) -> AppSettings:
        return self._settings


class MainWindow(QtWidgets.QMainWindow):
    """Desktop GUI for local PDF, scanned book, image folder, and DOCX to Markdown conversion."""

    _gpu_stats_ready = QtCore.Signal(object)

    def __init__(
        self,
        engine_shutdown_fn: Callable[[], None] | None = None,
        runner_factory: Callable[[], ConversionJobRunner] = ConversionJobRunner,
        gpu_monitor: GpuMonitor | None = None,
        enable_tray: bool = False,
        confirm_on_close: bool = False,
    ) -> None:
        super().__init__()
        self._engine_shutdown_fn = engine_shutdown_fn
        self._runner_factory = runner_factory
        self._app_settings = load_app_settings()
        self._gpu_monitor = gpu_monitor if gpu_monitor is not None else GpuMonitor(allow_cli_fallback=False)
        self._confirm_on_close = confirm_on_close
        self._force_closing = False
        self._explicitly_hidden_to_tray = False
        self._has_started_conversion = False
        self._tray: QtWidgets.QSystemTrayIcon | None = None
        self._queued_paths: list[Path] = []
        self._item_map: dict[str, QtWidgets.QListWidgetItem] = {}
        self._worker: ConversionWorker | None = None
        self._cancel_event = threading.Event()
        self._last_output_dir: Path | None = None
        self._last_cache_bytes = 0
        self._gpu_poll_stop: threading.Event | None = None
        self._active_phase = ""
        self._phase_label = ""
        self._last_logged_stage = ""
        self._phase_started_at = 0.0
        self._run_started_at = 0.0
        self._cur_batch_idx = 0
        self._cur_batch_total = 0
        self._cur_page = 0
        self._cur_total_pages = 0
        self._cur_eta_s: float | None = None

        self._tick_timer = QtCore.QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._on_heartbeat_tick)
        self._gpu_stats_ready.connect(self._on_gpu_stats_ready)

        self.setWindowTitle("PDF to Markdown 로컬 변환기")
        self.setMinimumSize(960, 720)
        screen = QtWidgets.QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            self.resize(min(1560, max(960, avail.width() - 40)), min(1480, max(720, avail.height() - 60)))
        else:
            self.resize(1560, 1480)
        if DEFAULT_ICON_PATH.exists():
            self.setWindowIcon(QtGui.QIcon(str(DEFAULT_ICON_PATH)))

        self._build_ui()
        self._apply_styles()
        self._refresh_cache_button(running=False)
        self._sync_action_buttons()
        self._connect_screen_watchers()
        if enable_tray and QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            self._setup_tray_icon()

    def _default_shutdown_engine(self) -> None:
        WslEngineManager(ConversionOptions()).shutdown(terminate_wsl=True)

    def _connect_screen_watchers(self) -> None:
        app = QtWidgets.QApplication.instance()
        if not isinstance(app, QtGui.QGuiApplication):
            return
        app.screenAdded.connect(self._on_screen_added)
        app.primaryScreenChanged.connect(self._schedule_screen_recheck)
        for scr in app.screens():
            scr.availableGeometryChanged.connect(self._schedule_screen_recheck)

    def _schedule_screen_recheck(self, *_args: object) -> None:
        if not self._force_closing:
            QtCore.QTimer.singleShot(400, self._on_screen_reconfigured)

    def _on_screen_added(self, screen: QtGui.QScreen) -> None:
        screen.availableGeometryChanged.connect(self._schedule_screen_recheck)
        self._schedule_screen_recheck()

    def _on_screen_reconfigured(self) -> None:
        try:
            if self._force_closing or self._explicitly_hidden_to_tray:
                return
            if not self.isVisible():
                self.show()
            self.ensure_within_screen()
        except RuntimeError:
            return

    def ensure_within_screen(self) -> None:
        """Snap window size and position back inside the active monitor bounds if pushed off-screen."""
        screen = self.screen() or QtWidgets.QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        if avail.width() < 320 or avail.height() < 240:
            return

        new_w = min(self.width(), max(self.minimumWidth(), avail.width() - 24))
        new_h = min(self.height(), max(self.minimumHeight(), avail.height() - 24))
        if (new_w, new_h) != (self.width(), self.height()):
            self.resize(new_w, new_h)

        fg = self.frameGeometry()
        # Consider off-screen if the title/top area or bulk of window is outside available monitor area
        out_of_bounds = (
            fg.right() < avail.left() + 120
            or fg.left() > avail.right() - 120
            or fg.top() < avail.top() - 20
            or fg.top() > avail.bottom() - 80
        )
        if out_of_bounds:
            target_x = avail.left() + max(0, (avail.width() - self.width()) // 2)
            target_y = avail.top() + max(0, (avail.height() - self.height()) // 2)
            self.move(target_x, target_y)

    def restore_and_raise(self, extra_paths: list[Path] | None = None) -> None:
        """Restore window visibility, pull back onto screen, bring to foreground, and optionally queue files."""
        self._explicitly_hidden_to_tray = False
        self.setWindowState(self.windowState() & ~QtCore.Qt.WindowState.WindowMinimized)
        if not self.isVisible():
            self.show()
        if not self.isMaximized():
            self.showNormal()
        self.ensure_within_screen()
        self.raise_()
        self.activateWindow()
        if extra_paths and not (self._worker is not None and self._worker.isRunning()):
            self.add_paths(extra_paths)

    def hide_to_tray(self) -> None:
        """Hide main window while keeping active batch conversion running safely in the background."""
        self._explicitly_hidden_to_tray = True
        self.hide()
        if self._tray is not None and self._tray.isVisible():
            self._tray.showMessage(
                "PDF to Markdown 변환기",
                "창만 숨기고 백그라운드에서 계속 변환 중입니다. 시계 옆 아이콘이나 바탕화면 아이콘을 누르면 다시 열립니다.",
                QtWidgets.QSystemTrayIcon.MessageIcon.Information,
                3500,
            )

    def _setup_tray_icon(self) -> None:
        icon = self.windowIcon()
        if icon.isNull() and DEFAULT_ICON_PATH.exists():
            icon = QtGui.QIcon(str(DEFAULT_ICON_PATH))
        tray = QtWidgets.QSystemTrayIcon(icon, self)
        tray.setToolTip("PDF to Markdown 로컬 변환기 (대기 중)")

        menu = QtWidgets.QMenu(self)
        act_open = menu.addAction("창 열기 (화면 앞으로 가져오기)")
        act_open.triggered.connect(lambda: self.restore_and_raise())
        menu.addSeparator()
        act_quit = menu.addAction("종료")
        act_quit.triggered.connect(self._request_full_quit)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray

    def _on_tray_activated(self, reason: QtWidgets.QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QtWidgets.QSystemTrayIcon.ActivationReason.Trigger,
            QtWidgets.QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.restore_and_raise()

    def _request_full_quit(self) -> None:
        self.restore_and_raise()
        self.close()

    def _update_tray_tooltip(self, text: str) -> None:
        if self._tray is not None:
            self._tray.setToolTip(f"PDF to Markdown 변환기 — {text}")

    def _build_ui(self) -> None:
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.setCentralWidget(scroll)

        central = QtWidgets.QWidget()
        scroll.setWidget(central)
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(36, 32, 36, 32)
        root.setSpacing(24)

        header_row = QtWidgets.QHBoxLayout()
        title_box = QtWidgets.QVBoxLayout()
        title_lbl = QtWidgets.QLabel("PDF / 스캔북 → Markdown 변환기")
        title_lbl.setObjectName("TitleLabel")
        subtitle_lbl = QtWidgets.QLabel("vFlat 스캔 PDF · 디지털 PDF · 이미지 폴더 · Word(.docx) 로컬 일괄 변환")
        subtitle_lbl.setObjectName("SubTitleLabel")
        title_box.addWidget(title_lbl)
        title_box.addWidget(subtitle_lbl)
        header_row.addLayout(title_box, 1)

        self.btn_engine_settings = QtWidgets.QPushButton("환경 진단 · 엔진 설정")
        self.btn_engine_settings.clicked.connect(self._on_open_engine_settings)
        header_row.addWidget(self.btn_engine_settings, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)

        self.lbl_engine_badge = QtWidgets.QLabel("엔진 대기 중 (VRAM 점유 0%)")
        self.lbl_engine_badge.setObjectName("BadgeIdle")
        header_row.addWidget(self.lbl_engine_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header_row)
        self._refresh_idle_badge()

        # 1. Queue Section
        queue_group = QtWidgets.QGroupBox("1. 변환 대기열 (파일이나 폴더를 아래로 끌어다 놓으세요)")
        queue_layout = QtWidgets.QVBoxLayout(queue_group)

        self.queue_list = QueueListWidget()
        self.queue_list.setMinimumHeight(230)
        self.queue_list.paths_dropped.connect(self.add_paths)
        queue_layout.addWidget(self.queue_list)

        self.lbl_drop_hint = QtWidgets.QLabel("지원 형식: .pdf, .docx, 스캔 이미지 폴더 (.jpg/.png/.webp)")
        self.lbl_drop_hint.setObjectName("HintLabel")
        queue_layout.addWidget(self.lbl_drop_hint)

        qbtn_row = QtWidgets.QHBoxLayout()
        self.btn_add_files = QtWidgets.QPushButton("+ 파일 추가 (PDF / DOCX)")
        self.btn_add_folder = QtWidgets.QPushButton("+ 이미지 폴더 추가")
        self.btn_remove = QtWidgets.QPushButton("선택 삭제")
        self.btn_clear = QtWidgets.QPushButton("목록 비우기")
        self.btn_add_files.clicked.connect(self._on_add_files)
        self.btn_add_folder.clicked.connect(self._on_add_folder)
        self.btn_remove.clicked.connect(self.remove_selected_items)
        self.btn_clear.clicked.connect(self.clear_queue)
        for b in (self.btn_add_files, self.btn_add_folder, self.btn_remove, self.btn_clear):
            qbtn_row.addWidget(b)
        qbtn_row.addStretch(1)
        queue_layout.addLayout(qbtn_row)
        root.addWidget(queue_group)

        # 2. Quality & Options Section
        opt_group = QtWidgets.QGroupBox("2. 화질 · 테스트 · 저장 옵션")
        opt_layout = QtWidgets.QVBoxLayout(opt_group)
        opt_layout.setSpacing(16)

        res_row = QtWidgets.QHBoxLayout()
        res_row.addWidget(QtWidgets.QLabel("이미지 크기(긴 변):"))
        self.btn_preset_fast = QtWidgets.QPushButton("빠름 (1800)")
        self.btn_preset_rec = QtWidgets.QPushButton("권장 (2200 · 기본)")
        self.btn_preset_hq = QtWidgets.QPushButton("고화질 (2400)")
        self.btn_preset_fast.clicked.connect(lambda: self.slider_max_side.setValue(1800))
        self.btn_preset_rec.clicked.connect(lambda: self.slider_max_side.setValue(2200))
        self.btn_preset_hq.clicked.connect(lambda: self.slider_max_side.setValue(2400))
        for b in (self.btn_preset_fast, self.btn_preset_rec, self.btn_preset_hq):
            res_row.addWidget(b)

        self.slider_max_side = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider_max_side.setRange(MIN_MAX_SIDE, MAX_MAX_SIDE)
        self.slider_max_side.setSingleStep(100)
        self.slider_max_side.setPageStep(100)
        self.slider_max_side.setValue(DEFAULT_MAX_SIDE)
        self.lbl_max_side_val = QtWidgets.QLabel(f"{DEFAULT_MAX_SIDE} px")
        self.lbl_max_side_val.setMinimumWidth(128)
        self.slider_max_side.valueChanged.connect(self._on_slider_changed)
        res_row.addWidget(self.slider_max_side, 1)
        res_row.addWidget(self.lbl_max_side_val)
        opt_layout.addLayout(res_row)

        res_hint = QtWidgets.QLabel("※ 글자가 작고 빽빽한 책은 높이고(2400), 빠른 속도를 원하면 낮추세요(1800).")
        res_hint.setObjectName("HintLabel")
        opt_layout.addWidget(res_hint)

        tune_row = QtWidgets.QHBoxLayout()
        self.chk_unwarp = QtWidgets.QCheckBox("종이 굽음 펴기 보정 (UVDoc)")
        self.chk_unwarp.setChecked(False)
        self.chk_unwarp.setToolTip("vFlat 스캔본은 꺼두는 것이 가장 선명합니다. 일반 사진으로 심하게 휘었을 때만 켜세요.")
        tune_row.addWidget(self.chk_unwarp)

        tune_row.addSpacing(36)
        self.chk_test_range = QtWidgets.QCheckBox("일부 페이지만 시험 변환:")
        self.chk_test_range.setChecked(False)
        self.spin_page_start = QtWidgets.QSpinBox()
        self.spin_page_start.setRange(1, 9999)
        self.spin_page_start.setValue(1)
        self.spin_page_start.setMinimumWidth(128)
        self.spin_page_end = QtWidgets.QSpinBox()
        self.spin_page_end.setRange(1, 9999)
        self.spin_page_end.setValue(3)
        self.spin_page_end.setMinimumWidth(128)
        self.spin_page_start.setEnabled(False)
        self.spin_page_end.setEnabled(False)
        self.chk_test_range.toggled.connect(self.spin_page_start.setEnabled)
        self.chk_test_range.toggled.connect(self.spin_page_end.setEnabled)

        tune_row.addWidget(self.chk_test_range)
        tune_row.addWidget(self.spin_page_start)
        tune_row.addWidget(QtWidgets.QLabel("~"))
        tune_row.addWidget(self.spin_page_end)
        tune_row.addWidget(QtWidgets.QLabel("쪽"))
        tune_row.addStretch(1)
        opt_layout.addLayout(tune_row)

        scan_opt_row = QtWidgets.QHBoxLayout()
        self.chk_auto_split = QtWidgets.QCheckBox("양면 펼침 자동 분할 (책 스캔)")
        self.chk_auto_split.setChecked(True)
        self.chk_auto_split.setToolTip("16:9 가로 슬라이드(PPT)나 가로 문서는 체크를 끄면 반으로 잘리지 않습니다.")
        self.chk_force_ocr = QtWidgets.QCheckBox("모든 페이지 강제 OCR")
        self.chk_force_ocr.setChecked(False)
        self.chk_force_ocr.setToolTip("워터마크 텍스트만 들어있는 스캔 PDF를 강제로 OCR 처리할 때 켜세요.")
        self.chk_rtl = QtWidgets.QCheckBox("오른쪽→왼쪽 순서 (우철/일본서적)")
        self.chk_rtl.setChecked(False)
        self.chk_rtl.setToolTip("만화·고서·일본 서적처럼 오른쪽 면을 먼저 읽어야 하는 양면 스캔본에 켜세요.")
        self.chk_auto_split.toggled.connect(self.chk_rtl.setEnabled)
        scan_opt_row.addWidget(self.chk_auto_split)
        scan_opt_row.addWidget(self.chk_force_ocr)
        scan_opt_row.addWidget(self.chk_rtl)
        scan_opt_row.addStretch(1)
        opt_layout.addLayout(scan_opt_row)

        md_row = QtWidgets.QHBoxLayout()
        self.chk_frontmatter = QtWidgets.QCheckBox("상단 요약 정보(Frontmatter) 포함")
        self.chk_frontmatter.setChecked(True)
        self.chk_dividers = QtWidgets.QCheckBox("눈에 보이는 페이지 구분선(---) 추가")
        self.chk_dividers.setChecked(False)
        self.chk_auto_shutdown = QtWidgets.QCheckBox("완료 후 GPU/WSL 자동 종료 (자원 0%)")
        self.chk_auto_shutdown.setChecked(True)
        md_row.addWidget(self.chk_frontmatter)
        md_row.addWidget(self.chk_dividers)
        md_row.addWidget(self.chk_auto_shutdown)
        md_row.addStretch(1)
        opt_layout.addLayout(md_row)

        out_row = QtWidgets.QHBoxLayout()
        self.radio_beside_source = QtWidgets.QRadioButton("원본 파일 옆 (<파일명>_md 폴더)")
        self.radio_beside_source.setChecked(True)
        self.radio_single_folder = QtWidgets.QRadioButton("지정 단일 폴더에 모으기:")
        self.edit_output_dir = QtWidgets.QLineEdit(str(DEFAULT_SAFE_OUTPUT_ROOT))
        self.edit_output_dir.setEnabled(False)
        self.btn_browse_out = QtWidgets.QPushButton("폴더 선택...")
        self.btn_browse_out.setEnabled(False)
        self.radio_single_folder.toggled.connect(self.edit_output_dir.setEnabled)
        self.radio_single_folder.toggled.connect(self.btn_browse_out.setEnabled)
        self.btn_browse_out.clicked.connect(self._on_browse_output)

        out_row.addWidget(self.radio_beside_source)
        out_row.addWidget(self.radio_single_folder)
        out_row.addWidget(self.edit_output_dir, 1)
        out_row.addWidget(self.btn_browse_out)
        opt_layout.addLayout(out_row)

        root.addWidget(opt_group)

        # 3. Progress Section
        prog_group = QtWidgets.QGroupBox("3. 실시간 진행 현황")
        prog_layout = QtWidgets.QVBoxLayout(prog_group)

        batch_top = QtWidgets.QHBoxLayout()
        self.lbl_batch_progress = QtWidgets.QLabel("전체 진행: 0 / 0권")
        batch_top.addWidget(self.lbl_batch_progress, 1)
        prog_layout.addLayout(batch_top)

        self.bar_batch = QtWidgets.QProgressBar()
        self.bar_batch.setRange(0, 100)
        self.bar_batch.setValue(0)
        prog_layout.addWidget(self.bar_batch)

        page_top = QtWidgets.QHBoxLayout()
        self.lbl_page_progress = QtWidgets.QLabel("페이지 진행: 대기 중")
        self.lbl_eta = QtWidgets.QLabel("예상 남은 시간: --")
        page_top.addWidget(self.lbl_page_progress, 1)
        page_top.addWidget(self.lbl_eta)
        prog_layout.addLayout(page_top)

        self.bar_page = QtWidgets.QProgressBar()
        self.bar_page.setRange(0, 100)
        self.bar_page.setValue(0)
        prog_layout.addWidget(self.bar_page)

        self.log_box = QtWidgets.QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(500)
        self.log_box.setMinimumHeight(170)
        self.log_box.setMaximumHeight(250)
        self.log_box.setPlaceholderText("작업 로그가 여기에 표시됩니다.")
        prog_layout.addWidget(self.log_box)
        root.addWidget(prog_group)

        action_row = QtWidgets.QHBoxLayout()
        self.btn_open_result = QtWidgets.QPushButton("결과 폴더 열기")
        self.btn_open_result.setEnabled(False)
        self.btn_open_result.clicked.connect(self._on_open_result)

        self.btn_clear_cache = QtWidgets.QPushButton("캐시 비우기 (0 MB)")
        self.btn_clear_cache.clicked.connect(self._on_clear_cache)

        self.btn_cancel = QtWidgets.QPushButton("변환 중단")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._on_cancel)

        self.btn_start = QtWidgets.QPushButton("변환 시작")
        self.btn_start.setObjectName("PrimaryButton")
        self.btn_start.setMinimumHeight(76)
        self.btn_start.setMinimumWidth(280)
        self.btn_start.clicked.connect(self.start_conversion)

        action_row.addWidget(self.btn_open_result)
        action_row.addWidget(self.btn_clear_cache)
        action_row.addStretch(1)
        action_row.addWidget(self.btn_cancel)
        action_row.addWidget(self.btn_start)
        root.addLayout(action_row)

    def _apply_styles(self) -> None:
        check_svg = resolve_resource_path("assets/check_white.svg").as_posix()
        self.setStyleSheet(
            f"""
            QMainWindow, QWidget {{
                background-color: #F6F8FB;
                color: #0F172A;
                font-family: "Malgun Gothic", "Segoe UI", sans-serif;
                font-size: 20pt;
            }}
            QLabel, QCheckBox, QRadioButton {{
                background-color: transparent;
                spacing: 12px;
            }}
            QCheckBox::indicator {{
                width: 24px;
                height: 24px;
                border: 2px solid #64748B;
                border-radius: 5px;
                background-color: #FFFFFF;
            }}
            QCheckBox::indicator:hover {{
                border-color: #2563EB;
            }}
            QCheckBox::indicator:checked {{
                background-color: #2563EB;
                border: 2px solid #1D4ED8;
                image: url("{check_svg}");
            }}
            QRadioButton::indicator {{
                width: 24px;
                height: 24px;
                border: 2px solid #64748B;
                border-radius: 14px;
                background-color: #FFFFFF;
            }}
            QRadioButton::indicator:hover {{
                border-color: #2563EB;
            }}
            QRadioButton::indicator:checked {{
                border: 2px solid #1D4ED8;
                background-color: qradialgradient(
                    cx: 0.5, cy: 0.5, radius: 0.5, fx: 0.5, fy: 0.5,
                    stop: 0 #2563EB, stop: 0.55 #2563EB, stop: 0.62 #FFFFFF, stop: 1 #FFFFFF
                );
            }}
            QLabel#TitleLabel {{
                font-size: 30pt;
                font-weight: 700;
                color: #0F172A;
            }}
            QLabel#SubTitleLabel, QLabel#HintLabel {{
                color: #64748B;
                font-size: 18pt;
            }}
            QLabel#BadgeIdle {{
                background-color: #E2E8F0;
                color: #334155;
                border-radius: 20px;
                padding: 10px 22px;
                font-weight: 600;
                font-size: 18pt;
            }}
            QLabel#BadgeActive {{
                background-color: #DBEAFE;
                color: #1D4ED8;
                border-radius: 20px;
                padding: 10px 22px;
                font-weight: 600;
                font-size: 18pt;
            }}
            QGroupBox {{
                background-color: #FFFFFF;
                border: 1px solid #E2E8F0;
                border-radius: 20px;
                margin-top: 22px;
                padding-top: 28px;
                font-weight: 600;
            }}
            QGroupBox::title {{
                subcontrol-origin: margin;
                left: 24px;
                padding: 0 12px;
                color: #1E293B;
            }}
            QListWidget, QPlainTextEdit, QLineEdit, QSpinBox {{
                background-color: #FFFFFF;
                border: 1px solid #CBD5E1;
                border-radius: 12px;
                padding: 8px;
            }}
            QPushButton {{
                background-color: #F1F5F9;
                border: 1px solid #CBD5E1;
                border-radius: 12px;
                padding: 12px 24px;
                font-weight: 500;
            }}
            QPushButton:hover:enabled {{
                background-color: #E2E8F0;
            }}
            QPushButton:disabled {{
                color: #94A3B8;
                background-color: #F8FAFC;
            }}
            QPushButton#PrimaryButton {{
                background-color: #2563EB;
                color: #FFFFFF;
                border: none;
                font-weight: 700;
                font-size: 21pt;
            }}
            QPushButton#PrimaryButton:hover:enabled {{
                background-color: #1D4ED8;
            }}
            QPushButton#PrimaryButton:disabled {{
                background-color: #93C5FD;
            }}
            QProgressBar {{
                border: 1px solid #CBD5E1;
                border-radius: 12px;
                text-align: center;
                background-color: #F1F5F9;
                height: 40px;
            }}
            QProgressBar::chunk {{
                background-color: #2563EB;
                border-radius: 10px;
            }}
            """
        )

    def _on_slider_changed(self, value: int) -> None:
        snapped = clamp_max_side(round(value / 100) * 100)
        if snapped != value:
            self.slider_max_side.blockSignals(True)
            self.slider_max_side.setValue(snapped)
            self.slider_max_side.blockSignals(False)
        self.lbl_max_side_val.setText(f"{snapped} px")

    def _on_add_files(self) -> None:
        files, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self,
            "변환할 PDF 또는 Word 파일 선택",
            str(APP_ROOT),
            "문서 파일 (*.pdf *.docx);;모든 파일 (*.*)",
        )
        if files:
            self.add_paths([Path(f) for f in files])

    def _on_add_folder(self) -> None:
        folder = QtWidgets.QFileDialog.getExistingDirectory(
            self,
            "스캔 이미지가 들어 있는 폴더 선택",
            str(APP_ROOT),
        )
        if folder:
            self.add_paths([Path(folder)])

    def _on_browse_output(self) -> None:
        folder = QtWidgets.QFileDialog.getExistingDirectory(
            self,
            "Markdown 결과를 모을 폴더 선택",
            self.edit_output_dir.text() or str(APP_ROOT),
        )
        if folder:
            self.edit_output_dir.setText(folder)

    def add_paths(self, paths: list[Path]) -> None:
        for raw in paths:
            p = Path(raw)
            if not p.exists():
                continue
            if p.is_dir():
                if not collect_image_folder(p):
                    self.log_box.appendPlainText(f"제외됨 (이미지 파일 없음): {p.name}")
            elif p.is_file() and p.suffix.lower() not in SUPPORTED_FILE_EXTS:
                self.log_box.appendPlainText(
                    f"제외됨 (지원하지 않는 형식 — .pdf, .docx, 이미지 폴더만 지원): {p.name}"
                )

        accepted = filter_supported_paths(paths, existing=self._queued_paths)
        for p in accepted:
            self._queued_paths.append(p)
            kind_tag = "폴더" if p.is_dir() else p.suffix.lstrip(".").upper()
            item = QtWidgets.QListWidgetItem(f"[{kind_tag}] {p.name} — 대기 중")
            item.setToolTip(str(p))
            item.setData(QtCore.Qt.ItemDataRole.UserRole, str(p))
            self.queue_list.addItem(item)
            self._item_map[str(p)] = item
        self._sync_action_buttons()

    def remove_selected_items(self) -> None:
        for item in self.queue_list.selectedItems():
            path_str = item.data(QtCore.Qt.ItemDataRole.UserRole)
            self._queued_paths = [p for p in self._queued_paths if str(p) != path_str]
            self._item_map.pop(path_str, None)
            row = self.queue_list.row(item)
            self.queue_list.takeItem(row)
        self._sync_action_buttons()

    def clear_queue(self) -> None:
        self.queue_list.clear()
        self._queued_paths.clear()
        self._item_map.clear()
        self._sync_action_buttons()

    def _refresh_idle_badge(self) -> None:
        if self._app_settings.ocr_backend == "vision_api":
            self.lbl_engine_badge.setText(f"Vision API ({self._app_settings.vision_api_model})")
        else:
            self.lbl_engine_badge.setText("엔진 대기 중 (VRAM 점유 0%)")

    def _on_open_engine_settings(self, initial_tab: int = 0) -> None:
        dlg = EngineSettingsDialog(self._app_settings, initial_tab=initial_tab, parent=self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self._app_settings = dlg.updated_settings()
            self._refresh_idle_badge()

    def build_options(self) -> ConversionOptions:
        page_range: tuple[int, int] | None = None
        if self.chk_test_range.isChecked():
            a = self.spin_page_start.value()
            b = self.spin_page_end.value()
            page_range = (min(a, b), max(a, b))

        single_mode = self.radio_single_folder.isChecked()
        out_dir = Path(self.edit_output_dir.text().strip()) if single_mode and self.edit_output_dir.text().strip() else None

        api_key = ""
        if self._app_settings.ocr_backend == "vision_api" and self._app_settings.vision_api_key_dpapi:
            try:
                api_key = unprotect_secret(self._app_settings.vision_api_key_dpapi)
            except Exception:
                api_key = ""

        return ConversionOptions(
            use_doc_unwarping=self.chk_unwarp.isChecked(),
            auto_split_spreads=self.chk_auto_split.isChecked(),
            force_ocr=self.chk_force_ocr.isChecked(),
            right_to_left=self.chk_rtl.isChecked() and self.chk_auto_split.isChecked(),
            max_side=clamp_max_side(self.slider_max_side.value()),
            include_page_dividers=self.chk_dividers.isChecked(),
            include_frontmatter=self.chk_frontmatter.isChecked(),
            output_dir_mode="single_folder" if single_mode else "beside_source",
            output_dir=out_dir,
            page_range=page_range,
            ocr_backend=self._app_settings.ocr_backend,
            vision_api_base_url=self._app_settings.vision_api_base_url,
            vision_api_model=self._app_settings.vision_api_model,
            vision_api_key=api_key,
            auto_shutdown_engine=self.chk_auto_shutdown.isChecked(),
        )

    def _sync_action_buttons(self) -> None:
        running = self._worker is not None and self._worker.isRunning()
        has_items = len(self._queued_paths) > 0
        self.btn_start.setEnabled(has_items and not running)
        self.btn_cancel.setEnabled(running)
        self.btn_add_files.setEnabled(not running)
        self.btn_add_folder.setEnabled(not running)
        self.btn_remove.setEnabled(not running and has_items)
        self.btn_clear.setEnabled(not running and has_items)
        self.btn_engine_settings.setEnabled(not running)
        self.btn_open_result.setEnabled(self._last_output_dir is not None and self._last_output_dir.exists())
        self.btn_clear_cache.setEnabled((not running) and self._last_cache_bytes > 0)

    def _refresh_cache_button(self, running: bool | None = None) -> None:
        if running is None:
            running = self._worker is not None and self._worker.isRunning()
        job_cnt, total_bytes = get_jobs_cache_stats(DEFAULT_CACHE_DIR)
        self._last_cache_bytes = total_bytes
        size_txt = format_bytes_human(total_bytes)
        self.btn_clear_cache.setText(f"캐시 비우기 ({size_txt})")
        self.btn_clear_cache.setToolTip(
            f"이어하기 임시 캐시: {job_cnt}권 분량 ({size_txt}) — 완성된 Markdown 결과 파일에는 영향이 없습니다."
        )
        self.btn_clear_cache.setEnabled((not running) and total_bytes > 0)

    def _on_clear_cache(self) -> None:
        job_cnt, total_bytes = get_jobs_cache_stats(DEFAULT_CACHE_DIR)
        if total_bytes <= 0:
            self._refresh_cache_button()
            return
        size_txt = format_bytes_human(total_bytes)
        ans = QtWidgets.QMessageBox.question(
            self,
            "이어하기 캐시 정리",
            f"현재 저장된 이어하기 캐시 {job_cnt}권 분량({size_txt})을 비울까요?\n\n"
            "(이미 완성된 Markdown 및 이미지 파일은 지워지지 않습니다.)",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if ans == QtWidgets.QMessageBox.StandardButton.Yes:
            removed, freed = clear_jobs_cache(DEFAULT_CACHE_DIR)
            self.log_box.appendPlainText(
                f"[캐시] 이어하기 캐시 {removed}건({format_bytes_human(freed)}) 정리 완료"
            )
            self._refresh_cache_button()

    def start_conversion(self) -> None:
        if not self._queued_paths or (self._worker is not None and self._worker.isRunning()):
            return
        opts = self.build_options()
        if opts.output_dir_mode == "single_folder" and opts.output_dir is None:
            QtWidgets.QMessageBox.warning(self, "폴더 확인", "결과를 모을 대상 폴더를 지정해 주세요.")
            return

        # Non-intrusive pre-flight check for fresh PCs without local WSL distro installed yet
        needs_scan_capable_engine = any(p.is_dir() or p.suffix.lower() == ".pdf" for p in self._queued_paths)
        if (
            opts.ocr_backend == "local_wsl"
            and needs_scan_capable_engine
            and self._runner_factory is ConversionJobRunner
        ):
            quick_rep = SystemDoctor(settings=self._app_settings).diagnose(probe_wsl_internals=False)
            if not quick_rep.distro_exists:
                box = QtWidgets.QMessageBox(self)
                box.setWindowTitle("로컬 AI 엔진 미설치 안내")
                box.setIcon(QtWidgets.QMessageBox.Icon.Information)
                box.setText(
                    "이 PC에는 아직 로컬 스캔 OCR 엔진(WSL2)이 설치되어 있지 않습니다.\n"
                    "(디지털 텍스트 PDF와 Word 문서는 엔진 없이도 바로 변환됩니다.)"
                )
                btn_setup = box.addButton("원클릭 엔진 설치 열기", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
                btn_api = box.addButton("Vision API로 전환", QtWidgets.QMessageBox.ButtonRole.ActionRole)
                btn_continue = box.addButton("그대로 진행 (디지털 PDF용)", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
                box.addButton("취소", QtWidgets.QMessageBox.ButtonRole.RejectRole)
                box.exec()
                clicked = box.clickedButton()
                if clicked == btn_setup:
                    self._on_open_engine_settings(initial_tab=0)
                    return
                if clicked == btn_api:
                    self._on_open_engine_settings(initial_tab=1)
                    return
                if clicked != btn_continue:
                    return

        self._cancel_event.clear()
        self._has_started_conversion = True
        self.bar_batch.setValue(0)
        self.bar_page.setValue(0)
        now = time.monotonic()
        self._run_started_at = now
        self._phase_started_at = now
        self._active_phase = "starting"
        self._phase_label = "문서 분석 및 엔진 준비 중..."
        self._last_logged_stage = ""
        self._cur_page = 0
        self._cur_total_pages = 0
        self._cur_eta_s = None
        self.lbl_page_progress.setText("페이지 진행: 작업 시작 중... (경과 0초)")
        self.lbl_eta.setText("예상 남은 시간: 계산 중... · 경과 0초")
        self.log_box.clear()
        self.log_box.appendPlainText("[안내] 변환 중 PC 본체 절전(수면) 모드를 자동 방지합니다. (모니터는 꺼두셔도 됩니다)")

        self.lbl_engine_badge.setText("변환 실행 중 (필요 시 GPU 엔진 자동 기동)")
        self.lbl_engine_badge.setObjectName("BadgeActive")
        self.lbl_engine_badge.style().polish(self.lbl_engine_badge)

        self._worker = ConversionWorker(
            list(self._queued_paths),
            opts,
            self._cancel_event,
            runner_factory=self._runner_factory,
        )
        self._worker.batch_progress.connect(self._on_batch_progress)
        self._worker.page_progress.connect(self._on_page_progress)
        self._worker.status_update.connect(self._on_status_update)
        self._worker.item_status.connect(self._on_item_status)
        self._worker.log_message.connect(self.log_box.appendPlainText)
        self._worker.finished_batch.connect(self._on_finished_batch)
        self._worker.failed_batch.connect(self._on_failed_batch)
        self._start_live_telemetry()
        self._worker.start()
        self._sync_action_buttons()

    def _start_live_telemetry(self) -> None:
        self._stop_live_telemetry()
        self._tick_timer.start()
        stop_ev = threading.Event()
        self._gpu_poll_stop = stop_ev

        def poll_loop() -> None:
            while not stop_ev.is_set():
                stats = self._gpu_monitor.read_stats()
                if stop_ev.is_set():
                    break
                if stats is not None:
                    self._gpu_stats_ready.emit(stats)
                stop_ev.wait(2.5)

        threading.Thread(target=poll_loop, name="gui-gpu-telemetry", daemon=True).start()

    def _stop_live_telemetry(self) -> None:
        self._tick_timer.stop()
        if self._gpu_poll_stop is not None:
            self._gpu_poll_stop.set()
            self._gpu_poll_stop = None

    def _on_gpu_stats_ready(self, stats: object) -> None:
        running = self._worker is not None and self._worker.isRunning()
        if not running or not isinstance(stats, GpuStats):
            return
        self.lbl_engine_badge.setText(f"실행 중 · {stats.format_badge_suffix()}")

    def _on_heartbeat_tick(self) -> None:
        running = self._worker is not None and self._worker.isRunning()
        if not running:
            return
        now = time.monotonic()
        total_txt = format_elapsed(now - self._run_started_at)
        phase_elapsed = now - self._phase_started_at
        phase_txt = format_elapsed(phase_elapsed)

        if self._active_phase == "engine_boot":
            self.lbl_page_progress.setText(f"페이지 진행: {self._phase_label} (경과 {phase_txt})")
            self.lbl_eta.setText(f"전체 경과: {total_txt} · 보통 1~2분 소요")
        elif self._active_phase == "engine_shutdown":
            self.lbl_page_progress.setText(f"페이지 진행: {self._phase_label} (경과 {phase_txt})")
            self.lbl_eta.setText(f"전체 경과: {total_txt} · 마무리 중...")
        elif self._active_phase == "saving":
            self.lbl_page_progress.setText(f"페이지 진행: {self._phase_label} ({phase_txt})")
            self.lbl_eta.setText(f"전체 경과: {total_txt} · 저장 중...")
        elif self._cur_total_pages > 0:
            self.lbl_page_progress.setText(
                f"페이지 진행: {self._cur_page} / {self._cur_total_pages}쪽 ({phase_txt}째 처리 중)"
            )
            self.lbl_eta.setText(f"예상 남은 시간: {format_eta(self._cur_eta_s)} · 경과 {total_txt}")
        else:
            self.lbl_page_progress.setText(f"페이지 진행: {self._phase_label} (경과 {phase_txt})")
            self.lbl_eta.setText(f"전체 경과: {total_txt}")

    def _on_status_update(self, phase: str, message: str) -> None:
        if phase != self._active_phase or message != self._phase_label:
            self._phase_started_at = time.monotonic()
        self._active_phase = phase
        if message:
            self._phase_label = message

        if phase in ("engine_boot", "engine_ready", "engine_shutdown", "saving") and message:
            if message != self._last_logged_stage:
                self._last_logged_stage = message
                tag = "마무리" if phase in ("engine_shutdown", "saving") else "엔진"
                self.log_box.appendPlainText(f"[{tag}] {message}")
        self._on_heartbeat_tick()

    def _on_cancel(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._cancel_event.set()
            self.btn_cancel.setEnabled(False)
            self.log_box.appendPlainText("중단 요청됨 — 진행 중인 작업을 안전하게 멈춥니다...")

    def _on_batch_progress(self, idx: int, total: int, src: str) -> None:
        self._cur_batch_idx = idx
        self._cur_batch_total = total
        self.lbl_batch_progress.setText(f"전체 진행: {idx} / {total}권 ({Path(src).name})")
        pct = int((max(0, idx - 1) / max(1, total)) * 100)
        self.bar_batch.setValue(pct)
        self._update_tray_tooltip(f"{idx}/{total}권 준비 중 ({Path(src).name})")

    def _on_page_progress(self, page: int, total_pages: int, status: str, eta_s: object) -> None:
        self._cur_page = page
        self._cur_total_pages = total_pages
        self._cur_eta_s = float(eta_s) if isinstance(eta_s, (int, float)) else None
        self._phase_started_at = time.monotonic()
        if page > 0:
            self._active_phase = "ocr"
        total_txt = format_elapsed(time.monotonic() - self._run_started_at)
        if total_pages <= 0:
            self.lbl_page_progress.setText("페이지 진행: 0 / 0쪽")
            self.bar_page.setValue(0)
        else:
            self.lbl_page_progress.setText(f"페이지 진행: {page} / {total_pages}쪽 ({status})")
            self.bar_page.setValue(int((page / total_pages) * 100))
        self.lbl_eta.setText(f"예상 남은 시간: {format_eta(self._cur_eta_s)} · 경과 {total_txt}")
        batch_prefix = f"{self._cur_batch_idx}/{self._cur_batch_total}권 · " if self._cur_batch_total else ""
        self._update_tray_tooltip(f"{batch_prefix}{page}/{total_pages}쪽 진행 중")

    def _on_item_status(self, src_str: str, status_text: str) -> None:
        item = self._item_map.get(src_str)
        if item is not None:
            p = Path(src_str)
            kind_tag = "폴더" if p.is_dir() else p.suffix.lstrip(".").upper()
            item.setText(f"[{kind_tag}] {p.name} — {status_text}")

    def _on_finished_batch(self, summaries: list[JobSummary]) -> None:
        self._stop_live_telemetry()
        total_txt = format_elapsed(time.monotonic() - self._run_started_at)
        was_cancelled = self._cancel_event.is_set() or any(s.cancelled for s in summaries)
        all_failed = bool(summaries) and all(s.error is not None for s in summaries)

        if was_cancelled:
            self.lbl_eta.setText(f"예상 남은 시간: 중단됨 (경과 {total_txt})")
        elif all_failed:
            self.lbl_eta.setText(f"예상 남은 시간: 오류 발생 (경과 {total_txt})")
        else:
            self.bar_batch.setValue(100)
            self.lbl_page_progress.setText(f"페이지 진행: 전체 완료 ({total_txt} 소요)")
            self.lbl_eta.setText(f"예상 남은 시간: 완료 (총 {total_txt})")

        for s in reversed(summaries):
            if s.output_md is not None and s.output_md.exists():
                self._last_output_dir = s.output_md.parent
                break
        if self._app_settings.ocr_backend == "vision_api":
            self._refresh_idle_badge()
        elif self.chk_auto_shutdown.isChecked():
            self.lbl_engine_badge.setText("엔진 대기 중 (VRAM 점유 0%)")
        else:
            self.lbl_engine_badge.setText("엔진 유지됨 (설정됨)")
        self.lbl_engine_badge.setObjectName("BadgeIdle")
        self.lbl_engine_badge.style().polish(self.lbl_engine_badge)
        self._update_tray_tooltip("변환 완료 (대기 중)")
        if self._explicitly_hidden_to_tray:
            self.restore_and_raise()
        self._refresh_cache_button(running=False)
        self._sync_action_buttons()

    def _on_failed_batch(self, error_msg: str) -> None:
        self._stop_live_telemetry()
        self.log_box.appendPlainText(f"치명적 오류: {error_msg}")
        self.lbl_eta.setText("예상 남은 시간: 오류 발생")
        self.lbl_engine_badge.setText("오류 종료")
        self.lbl_engine_badge.setObjectName("BadgeIdle")
        self.lbl_engine_badge.style().polish(self.lbl_engine_badge)
        self._update_tray_tooltip("오류 발생")
        if self._explicitly_hidden_to_tray:
            self.restore_and_raise()
        self._refresh_cache_button(running=False)
        self._sync_action_buttons()
        QtWidgets.QMessageBox.critical(self, "변환 오류", error_msg)

    def _on_open_result(self) -> None:
        if self._last_output_dir and self._last_output_dir.exists():
            os.startfile(str(self._last_output_dir))  # type: ignore[attr-defined]

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        worker = self._worker
        is_running = worker is not None and worker.isRunning()

        if is_running and self._confirm_on_close and not self._force_closing:
            box = QtWidgets.QMessageBox(self)
            box.setWindowTitle("변환 진행 중")
            box.setIcon(QtWidgets.QMessageBox.Icon.Question)
            box.setText("현재 문서 변환 작업이 진행 중입니다.\n어떻게 하시겠습니까?")
            btn_hide = None
            if self._tray is not None:
                btn_hide = box.addButton("창만 숨기고 계속 변환", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
            btn_stop = box.addButton("변환 중단 후 종료", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
            btn_keep = box.addButton("취소 (창 유지)", QtWidgets.QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_hide if btn_hide is not None else btn_keep)
            box.exec()
            clicked = box.clickedButton()
            if btn_hide is not None and clicked == btn_hide:
                self.hide_to_tray()
                event.ignore()
                return
            if clicked != btn_stop:
                event.ignore()
                return

        self._force_closing = True
        if self._tray is not None:
            self._tray.hide()
        self.hide()
        self._stop_live_telemetry()
        self._gpu_monitor.close()
        if is_running and worker is not None:
            self._cancel_event.set()
            if not worker.wait(1500):
                _RETIRING_WORKERS.append(worker)
                worker.finished.connect(
                    lambda w=worker: _RETIRING_WORKERS.remove(w) if w in _RETIRING_WORKERS else None
                )

        if self._engine_shutdown_fn is not None:
            try:
                self._engine_shutdown_fn()
            except Exception:
                pass
        elif self._has_started_conversion and (self.chk_auto_shutdown.isChecked() or is_running):
            threading.Thread(target=self._default_shutdown_engine, name="wsl-close-shutdown", daemon=False).start()
        event.accept()
        app = QtWidgets.QApplication.instance()
        if app is not None and not app.quitOnLastWindowClosed():
            app.quit()


def main(argv: list[str] | None = None) -> int:
    enforce_non_c_env()
    args = list(sys.argv[1:] if argv is None else argv)

    if "--self-test" in args:
        report_path: Path | None = None
        if "--self-test-out" in args:
            idx = args.index("--self-test-out")
            if idx + 1 < len(args):
                report_path = Path(args[idx + 1])
        res = run_self_test(report_out=report_path)
        return 0 if res["ok"] else 1

    if "--doctor" in args or "--setup-engine" in args:
        from pdf_to_md.cli import main as cli_main

        return cli_main(args)

    create_app_icon(DEFAULT_ICON_PATH)
    clear_jobs_cache(DEFAULT_CACHE_DIR, older_than_days=30)
    app = QtWidgets.QApplication(sys.argv)
    cli_paths = [a for a in args if a and not a.startswith("-")]
    if notify_existing_instance(paths=cli_paths):
        return 0

    # Safe to clean orphaned temp/job_* after confirming no existing GUI instance is running
    cleanup_stale_temp_artifacts(DEFAULT_TEMP_DIR)

    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(QtGui.QIcon(str(DEFAULT_ICON_PATH)))
    win = MainWindow(enable_tray=True, confirm_on_close=True)
    ipc_bridge = SingleInstanceBridge()
    ipc_bridge.show_requested.connect(win.restore_and_raise)
    ipc_bridge.start()
    if cli_paths:
        win.add_paths([Path(p) for p in cli_paths])
    win.show()
    win.ensure_within_screen()
    rc = app.exec()
    ipc_bridge.close()
    del win
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
