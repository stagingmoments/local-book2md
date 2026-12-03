from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
import threading
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from pdf_to_md.config import (
    APP_ROOT,
    AppSettings,
    load_app_settings,
    resolve_resource_path,
    win_to_wsl_path,
)
from pdf_to_md.doctor import DoctorReport, SystemDoctor

UBUNTU_ROOTFS_FILENAME = "ubuntu-noble-wsl-amd64-24.04lts.rootfs.tar.gz"
UBUNTU_ROOTFS_URL = (
    f"https://cloud-images.ubuntu.com/wsl/releases/24.04/current/{UBUNTU_ROOTFS_FILENAME}"
)
UBUNTU_SHA256SUMS_URL = "https://cloud-images.ubuntu.com/wsl/releases/24.04/current/SHA256SUMS"
WSL_ENABLE_COMMAND = "wsl --install --no-distribution"

InstallProgressCallback = Callable[[int, str, str], None]


def parse_sha256sums(content: str, filename: str) -> str | None:
    """Extract lowercase SHA-256 hex digest for filename from an Ubuntu SHA256SUMS manifest."""
    for raw_line in (content or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            digest = parts[0].strip().lower()
            target = parts[-1].lstrip("*").strip()
            if target == filename and len(digest) == 64:
                return digest
    return None


def verify_file_sha256(file_path: Path, expected_hex: str) -> bool:
    """Verify a file's SHA-256 checksum via streaming reads."""
    if not file_path.exists() or not expected_hex:
        return False
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower() == expected_hex.strip().lower()


@dataclass
class InstallPlan:
    """Actionable pre-flight installation plan derived from SystemDoctor."""

    can_proceed: bool
    already_ready: bool = False
    needs_wsl_activation: bool = False
    blocking_reason: str | None = None
    wsl_enable_command: str = WSL_ENABLE_COMMAND
    distro_name: str = "pdf-ocr-vllm"
    wsl_install_dir: Path = field(default_factory=lambda: APP_ROOT / "wsl_ocr")
    models_dir: Path = field(default_factory=lambda: APP_ROOT / "models")
    steps: list[str] = field(default_factory=list)


@dataclass
class InstallResult:
    """Outcome of a LocalEngineInstaller run."""

    ok: bool
    cancelled: bool = False
    dry_run: bool = False
    message: str = ""
    plan: InstallPlan | None = None


def _default_fetch_text(url: str, timeout_s: float = 20.0) -> str:
    with urllib.request.urlopen(url, timeout=timeout_s) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _default_download_file(
    url: str,
    dst: Path,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    with urllib.request.urlopen(url, timeout=30.0) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        with tmp.open("wb") as fh:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("다운로드가 사용자에 의해 중단되었습니다.")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress_cb is not None:
                    progress_cb(done, total)
    tmp.replace(dst)
    return dst


def _default_stream_command(
    cmd: list[str],
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> int:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = {**os.environ, "WSL_UTF8": "1"}
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=creation_flags,
    )
    try:
        assert proc.stdout is not None
        while True:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except Exception:
                    proc.kill()
                raise InterruptedError("설치가 사용자에 의해 중단되었습니다.")
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                continue
            cleaned = line.rstrip("\r\n")
            if cleaned and on_line is not None:
                on_line(cleaned)
        return proc.wait()
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


class LocalEngineInstaller:
    """Idempotent isolated WSL2 + vLLM + PaddleOCR-VL installer."""

    def __init__(
        self,
        settings: AppSettings | None = None,
        app_root: Path | None = None,
        doctor: SystemDoctor | None = None,
        fetch_text_fn: Callable[[str], str] | None = None,
        download_file_fn: Callable[
            [str, Path, Callable[[int, int], None] | None, threading.Event | None], Path
        ]
        | None = None,
        stream_cmd_fn: Callable[[list[str], Callable[[str], None] | None, threading.Event | None], int] | None = None,
    ) -> None:
        self.app_root = Path(app_root) if app_root is not None else APP_ROOT
        self.settings = settings or load_app_settings(app_root=self.app_root)
        self.doctor = doctor or SystemDoctor(settings=self.settings, app_root=self.app_root)
        self._fetch_text = fetch_text_fn or _default_fetch_text
        self._download_file = download_file_fn or _default_download_file
        self._stream_cmd = stream_cmd_fn or _default_stream_command

    def build_plan(self, report: DoctorReport | None = None, force: bool = False) -> InstallPlan:
        rep = report or self.doctor.diagnose(probe_wsl_internals=True)
        data_dir = self.settings.effective_data_dir(self.app_root)
        models_dir = self.settings.effective_models_dir(self.app_root)
        wsl_dir = data_dir / "wsl_ocr"

        if rep.os_name.lower() != "windows":
            return InstallPlan(
                can_proceed=False,
                blocking_reason="로컬 WSL2 AI 엔진은 Windows 전용입니다. Vision API 모드를 사용해 주세요.",
                distro_name=self.settings.wsl_distro,
                wsl_install_dir=wsl_dir,
                models_dir=models_dir,
            )

        if not rep.vram_profile.supported_local and not force:
            return InstallPlan(
                can_proceed=False,
                blocking_reason=(
                    f"로컬 GPU 엔진은 VRAM 8GB 이상 NVIDIA 그래픽카드를 권장합니다 ({rep.vram_profile.reason}). "
                    "Vision API 모드를 사용하거나 --force 옵션으로 진행하세요."
                ),
                distro_name=self.settings.wsl_distro,
                wsl_install_dir=wsl_dir,
                models_dir=models_dir,
            )

        if not rep.wsl_available:
            return InstallPlan(
                can_proceed=False,
                needs_wsl_activation=True,
                blocking_reason=(
                    "Windows에 WSL2 기능이 아직 활성화되지 않았습니다. "
                    f"관리자 PowerShell에서 `{WSL_ENABLE_COMMAND}` 를 실행하고 PC를 1회 재부팅한 뒤 다시 시도해 주세요."
                ),
                distro_name=self.settings.wsl_distro,
                wsl_install_dir=wsl_dir,
                models_dir=models_dir,
            )

        if rep.local_engine_ready and not force:
            return InstallPlan(
                can_proceed=True,
                already_ready=True,
                distro_name=self.settings.wsl_distro,
                wsl_install_dir=wsl_dir,
                models_dir=models_dir,
                steps=["이미 전용 로컬 AI 엔진이 정상 설치되어 있습니다."],
            )

        steps: list[str] = []
        if not rep.distro_exists:
            steps.append(f"Ubuntu 24.04 WSL 최소 이미지 다운로드 및 SHA-256 무결성 검증")
            steps.append(f"지정 폴더({wsl_dir})에 독립 WSL2 배포판({self.settings.wsl_distro}) 생성 (기존 WSL 불변)")
        steps.append("배포판 내부에 uv · vLLM · PaddleOCR-VL 가상환경 자동 구성")
        steps.append(f"AI 모델 가중치({self.settings.vllm_model})를 {models_dir}에 저장")
        steps.append("최종 환경 진단 검증")

        return InstallPlan(
            can_proceed=True,
            already_ready=False,
            distro_name=self.settings.wsl_distro,
            wsl_install_dir=wsl_dir,
            models_dir=models_dir,
            steps=steps,
        )

    def install(
        self,
        progress_cb: InstallProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        dry_run: bool = False,
        force: bool = False,
    ) -> InstallResult:
        def emit(pct: int, stage: str, msg: str) -> None:
            if progress_cb is not None:
                progress_cb(pct, stage, msg)

        emit(2, "diagnose", "PC 하드웨어 및 WSL2 환경을 진단하는 중...")
        report = self.doctor.diagnose(probe_wsl_internals=True)
        plan = self.build_plan(report=report, force=force)

        if not plan.can_proceed:
            return InstallResult(ok=False, message=plan.blocking_reason or "설치 조건을 충족하지 않습니다.", plan=plan)

        if plan.already_ready and not force:
            emit(100, "done", "로컬 AI 엔진이 이미 모두 준비되어 있습니다.")
            return InstallResult(ok=True, message="로컬 AI 엔진이 이미 준비되어 있습니다.", plan=plan)

        if dry_run:
            summary = "\n".join(f"  {i}. {s}" for i, s in enumerate(plan.steps, start=1))
            emit(100, "dry_run", f"[미리보기] 실행 예정 단계:\n{summary}")
            return InstallResult(ok=True, dry_run=True, message=f"설치 미리보기:\n{summary}", plan=plan)

        try:
            temp_dir = self.settings.effective_temp_dir(self.app_root)
            plan.wsl_install_dir.mkdir(parents=True, exist_ok=True)
            plan.models_dir.mkdir(parents=True, exist_ok=True)

            if not report.distro_exists:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("설치가 취소되었습니다.")
                rootfs_dir = temp_dir / "wsl_rootfs"
                rootfs_path = rootfs_dir / UBUNTU_ROOTFS_FILENAME

                emit(8, "checksum", "공식 Ubuntu 24.04 WSL SHA-256 체크섬을 확인하는 중...")
                sums_txt = self._fetch_text(UBUNTU_SHA256SUMS_URL)
                expected_sha = parse_sha256sums(sums_txt, UBUNTU_ROOTFS_FILENAME)
                if not expected_sha:
                    raise RuntimeError("Ubuntu 공식 SHA256SUMS에서 대상 이미지 해시를 찾지 못했습니다.")

                if rootfs_path.exists() and verify_file_sha256(rootfs_path, expected_sha):
                    emit(25, "download", "이미 검증된 Ubuntu 24.04 WSL 이미지를 재사용합니다.")
                else:
                    emit(10, "download", "Ubuntu 24.04 WSL 최소 이미지를 다운로드하는 중...")

                    def _on_dl(done: int, total: int) -> None:
                        pct = 10 + int(15 * (done / total)) if total > 0 else 15
                        mb_done = done / (1024 * 1024)
                        mb_tot = total / (1024 * 1024) if total > 0 else 0.0
                        txt = f"Ubuntu 이미지 다운로드 중... ({mb_done:.1f} / {mb_tot:.1f} MB)" if total > 0 else f"다운로드 중... ({mb_done:.1f} MB)"
                        emit(pct, "download", txt)

                    self._download_file(UBUNTU_ROOTFS_URL, rootfs_path, _on_dl, cancel_event)
                    emit(26, "checksum", "다운로드된 이미지의 SHA-256 무결성을 검증하는 중...")
                    if not verify_file_sha256(rootfs_path, expected_sha):
                        rootfs_path.unlink(missing_ok=True)
                        raise ValueError("Ubuntu WSL 이미지 SHA-256 무결성 검증에 실패했습니다. 손상된 파일을 삭제했습니다.")

                emit(30, "import", f"독립 WSL2 배포판({plan.distro_name})을 {plan.wsl_install_dir}에 생성하는 중...")
                rc_imp = self._stream_cmd(
                    [
                        "wsl",
                        "--import",
                        plan.distro_name,
                        str(plan.wsl_install_dir),
                        str(rootfs_path),
                        "--version",
                        "2",
                    ],
                    lambda ln: emit(35, "import", ln),
                    cancel_event,
                )
                if rc_imp != 0:
                    raise RuntimeError(f"wsl --import 실패 (종료 코드 {rc_imp})")

            # Step 3 & 4: Run idempotent provision_distro.sh inside WSL distro
            prov_script = resolve_resource_path("scripts/wsl/provision_distro.sh", app_root=self.app_root)
            if not prov_script.exists():
                raise FileNotFoundError(f"프로비저닝 스크립트를 찾을 수 없습니다: {prov_script}")

            prov_q = shlex.quote(win_to_wsl_path(prov_script))
            models_q = shlex.quote(win_to_wsl_path(plan.models_dir))
            model_q = shlex.quote(self.settings.vllm_model)
            run_prov = (
                "mkdir -p /root/book_ocr_workspace && "
                f"tr -d '\\r' < {prov_q} > /root/book_ocr_workspace/provision_distro.sh && "
                "chmod +x /root/book_ocr_workspace/provision_distro.sh && "
                f"export MODELS_ROOT={models_q} VLLM_MODEL={model_q} && "
                "bash /root/book_ocr_workspace/provision_distro.sh"
            )

            emit(45, "provision", "WSL 내부 AI 엔진(vLLM · PaddleOCR-VL · 모델)을 구성하는 중...")

            def _on_prov_line(line: str) -> None:
                pct = 55
                if "[STEP 1/4]" in line:
                    pct = 48
                elif "[STEP 2/4]" in line:
                    pct = 60
                elif "[STEP 3/4]" in line:
                    pct = 75
                elif "[STEP 4/4]" in line:
                    pct = 88
                elif "[DONE]" in line:
                    pct = 95
                emit(pct, "provision", line)

            rc_prov = self._stream_cmd(
                ["wsl", "-d", plan.distro_name, "--", "bash", "-c", run_prov],
                _on_prov_line,
                cancel_event,
            )
            if rc_prov != 0:
                raise RuntimeError(f"WSL 내부 AI 엔진 설치 실패 (종료 코드 {rc_prov})")

            # Sync run_vllm_fg.sh & stop_vllm.sh as well
            run_sh = resolve_resource_path("scripts/wsl/run_vllm_fg.sh", app_root=self.app_root)
            stop_sh = resolve_resource_path("scripts/wsl/stop_vllm.sh", app_root=self.app_root)
            if run_sh.exists() and stop_sh.exists():
                sync_cmd = (
                    f"tr -d '\\r' < {shlex.quote(win_to_wsl_path(run_sh))} > /root/book_ocr_workspace/run_vllm_fg.sh && "
                    f"tr -d '\\r' < {shlex.quote(win_to_wsl_path(stop_sh))} > /root/book_ocr_workspace/stop_vllm.sh && "
                    "chmod +x /root/book_ocr_workspace/run_vllm_fg.sh /root/book_ocr_workspace/stop_vllm.sh"
                )
                self._stream_cmd(["wsl", "-d", plan.distro_name, "--", "bash", "-c", sync_cmd], None, cancel_event)

            emit(100, "done", "로컬 AI 엔진 설치가 성공적으로 완료되었습니다!")
            return InstallResult(ok=True, message="로컬 AI 엔진 설치 완료!", plan=plan)
        except InterruptedError as exc:
            return InstallResult(ok=False, cancelled=True, message=str(exc), plan=plan)
        except Exception as exc:
            return InstallResult(ok=False, message=f"설치 오류: {exc}", plan=plan)
