from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from pdf_to_md.config import APP_ROOT, AppSettings, load_app_settings
from pdf_to_md.gpu_monitor import GpuMonitor

VramTier = Literal["high_16gb", "mid_12gb", "entry_8gb", "insufficient"]
CheckStatus = Literal["ok", "warn", "error"]
PortStatus = Literal["free", "vllm_ready", "occupied_other"]

MIN_RECOMMENDED_DISK_GB = 12.0


@dataclass(frozen=True)
class VramTuningProfile:
    """Safe vLLM memory and concurrency parameters matched to detected NVIDIA VRAM capacity."""

    tier: VramTier
    supported_local: bool
    gpu_memory_utilization: float
    vl_rec_max_concurrency: int
    max_num_batched_tokens: int
    reason: str


def select_vram_profile(vram_total_gb: float | None) -> VramTuningProfile:
    """Choose VRAM-safe vLLM/PaddleOCR runtime parameters based on total GPU VRAM in GB."""
    if vram_total_gb is None or vram_total_gb < 7.5:
        vram_txt = "미감지" if vram_total_gb is None else f"{vram_total_gb:.1f}GB"
        return VramTuningProfile(
            tier="insufficient",
            supported_local=False,
            gpu_memory_utilization=0.40,
            vl_rec_max_concurrency=2,
            max_num_batched_tokens=4096,
            reason=f"NVIDIA GPU VRAM {vram_txt} (로컬 vLLM 권장 8GB 이상) — Vision API 모드를 권장합니다.",
        )
    if vram_total_gb < 10.5:
        return VramTuningProfile(
            tier="entry_8gb",
            supported_local=True,
            gpu_memory_utilization=0.65,
            vl_rec_max_concurrency=2,
            max_num_batched_tokens=4096,
            reason=f"{vram_total_gb:.0f}GB급 GPU 자동 최적화 (VRAM 65%, 동시성 2, 토큰 버퍼 4096)",
        )
    if vram_total_gb < 15.5:
        return VramTuningProfile(
            tier="mid_12gb",
            supported_local=True,
            gpu_memory_utilization=0.55,
            vl_rec_max_concurrency=4,
            max_num_batched_tokens=8192,
            reason=f"{vram_total_gb:.0f}GB급 GPU 자동 최적화 (VRAM 55%, 동시성 4, 토큰 버퍼 8192)",
        )
    return VramTuningProfile(
        tier="high_16gb",
        supported_local=True,
        gpu_memory_utilization=0.40,
        vl_rec_max_concurrency=6,
        max_num_batched_tokens=8192,
        reason=f"{vram_total_gb:.0f}GB+ 고사양 GPU 기본 프로필 (VRAM 40%, 동시성 6, 토큰 버퍼 8192)",
    )


def detect_local_gpu_info(allow_cli_fallback: bool = True) -> tuple[str | None, float | None]:
    """Read primary NVIDIA GPU model name and total VRAM in GB without spawning a console window."""
    mon = GpuMonitor(allow_cli_fallback=allow_cli_fallback)
    try:
        stats = mon.read_stats()
        name = mon.read_device_name()
        if stats is None:
            return name, None
        return name, round(float(stats.mem_total_gb), 2)
    finally:
        mon.close()


def detect_local_vram_profile(allow_cli_fallback: bool = False) -> VramTuningProfile:
    """Return the auto-tuned VRAM profile for the current PC's primary GPU."""
    _, vram_gb = detect_local_gpu_info(allow_cli_fallback=allow_cli_fallback)
    return select_vram_profile(vram_gb)


@dataclass(frozen=True)
class CheckItem:
    key: str
    label: str
    status: CheckStatus
    detail: str


@dataclass
class DoctorReport:
    """Comprehensive hardware, WSL2, storage, and port diagnostic snapshot."""

    os_name: str
    arch: str
    gpu_name: str | None
    vram_total_gb: float | None
    vram_profile: VramTuningProfile
    disk_free_gb: float
    data_dir: Path
    models_dir: Path
    wsl_available: bool
    distro_exists: bool
    engine_venvs_ready: bool | None
    port_status: PortStatus
    recommended_backend: Literal["local_wsl", "vision_api"]
    can_install_local_engine: bool
    local_engine_ready: bool
    checks: list[CheckItem]

    def to_dict(self) -> dict[str, Any]:
        return {
            "os_name": self.os_name,
            "arch": self.arch,
            "gpu_name": self.gpu_name,
            "vram_total_gb": self.vram_total_gb,
            "vram_profile": {
                "tier": self.vram_profile.tier,
                "supported_local": self.vram_profile.supported_local,
                "gpu_memory_utilization": self.vram_profile.gpu_memory_utilization,
                "vl_rec_max_concurrency": self.vram_profile.vl_rec_max_concurrency,
                "max_num_batched_tokens": self.vram_profile.max_num_batched_tokens,
                "reason": self.vram_profile.reason,
            },
            "disk_free_gb": round(self.disk_free_gb, 2),
            "data_dir": str(self.data_dir),
            "models_dir": str(self.models_dir),
            "wsl_available": self.wsl_available,
            "distro_exists": self.distro_exists,
            "engine_venvs_ready": self.engine_venvs_ready,
            "port_status": self.port_status,
            "recommended_backend": self.recommended_backend,
            "can_install_local_engine": self.can_install_local_engine,
            "local_engine_ready": self.local_engine_ready,
            "checks": [
                {"key": c.key, "label": c.label, "status": c.status, "detail": c.detail}
                for c in self.checks
            ],
        }

    def format_human(self) -> str:
        icons = {"ok": "[OK]", "warn": "[주의]", "error": "[미충족]"}
        lines = [
            "=== LocalBook2MD 환경 진단 결과 ===",
            f"OS: {self.os_name} ({self.arch})",
            f"데이터 폴더: {self.data_dir}",
            f"모델 폴더: {self.models_dir}",
            "",
        ]
        for item in self.checks:
            lines.append(f"  {icons[item.status]} {item.label}: {item.detail}")
        lines.append("")
        rec_txt = (
            "로컬 GPU 엔진 (WSL2 + vLLM · 무제한 무료)"
            if self.recommended_backend == "local_wsl"
            else "Vision API 모드 (Ollama / LM Studio / OpenAI / Gemini)"
        )
        lines.append(f"권장 OCR 모드: {rec_txt}")
        return "\n".join(lines)


def _decode_wsl_output(raw: bytes) -> str:
    """Decode WSL CLI output safely across both UTF-16LE and UTF-8 locales."""
    if not raw:
        return ""
    if b"\x00" in raw:
        try:
            return raw.decode("utf-16-le", errors="replace").lstrip("\ufeff")
        except Exception:
            return raw.replace(b"\x00", b"").decode("utf-8", errors="replace")
    return raw.decode("utf-8", errors="replace").lstrip("\ufeff")


def _default_wsl_runner(args: list[str], timeout_s: float = 5.0) -> tuple[int, str, str]:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = {**os.environ, "WSL_UTF8": "1"}
    try:
        proc = subprocess.run(
            ["wsl", *args],
            capture_output=True,
            env=env,
            creationflags=creation_flags,
            timeout=timeout_s,
        )
        return proc.returncode, _decode_wsl_output(proc.stdout), _decode_wsl_output(proc.stderr)
    except FileNotFoundError:
        return -1, "", "wsl.exe not found"
    except subprocess.TimeoutExpired:
        return -2, "", "wsl command timed out"
    except Exception as exc:
        return -3, "", str(exc)


def _default_port_probe(vllm_url: str, expected_model: str) -> PortStatus:
    parsed = urllib.parse.urlparse(vllm_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 8000)

    try:
        with socket.create_connection((host, port), timeout=0.35):
            pass
    except OSError:
        return "free"

    models_url = vllm_url.rstrip("/") + "/models"
    try:
        with urllib.request.urlopen(models_url, timeout=1.0) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                ids = [m.get("id") for m in data.get("data", []) if isinstance(m, dict)]
                if expected_model in ids:
                    return "vllm_ready"
    except Exception:
        pass
    return "occupied_other"


def _default_disk_free_gb(target_path: Path) -> float:
    probe = target_path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return usage.free / (1024.0 ** 3)
    except OSError:
        return 0.0


class SystemDoctor:
    """Probes host hardware, storage, WSL2 engine readiness, and port status."""

    def __init__(
        self,
        settings: AppSettings | None = None,
        app_root: Path | None = None,
        gpu_probe: Callable[[], tuple[str | None, float | None]] | None = None,
        wsl_runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
        disk_free_probe: Callable[[Path], float] | None = None,
        port_probe: Callable[[str, str], PortStatus] | None = None,
        os_probe: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self.app_root = Path(app_root) if app_root is not None else APP_ROOT
        self.settings = settings or load_app_settings(app_root=self.app_root)
        self._gpu_probe = gpu_probe or (lambda: detect_local_gpu_info(allow_cli_fallback=True))
        self._wsl_runner = wsl_runner or _default_wsl_runner
        self._disk_free_probe = disk_free_probe or _default_disk_free_gb
        self._port_probe = port_probe or _default_port_probe
        self._os_probe = os_probe or (lambda: (platform.system(), platform.machine()))

    def diagnose(self, probe_wsl_internals: bool = True) -> DoctorReport:
        os_name, arch = self._os_probe()
        is_windows = os_name.lower() == "windows"
        data_dir = self.settings.effective_data_dir(self.app_root)
        models_dir = self.settings.effective_models_dir(self.app_root)

        gpu_name, vram_gb = self._gpu_probe()
        vram_profile = select_vram_profile(vram_gb)
        disk_free_gb = self._disk_free_probe(data_dir)

        wsl_available = False
        distro_exists = False
        engine_venvs_ready: bool | None = None

        if is_windows:
            rc_list, out_list, _ = self._wsl_runner(["--list", "--quiet"], 4.0)
            if rc_list == 0:
                wsl_available = True
                distros = {ln.strip() for ln in out_list.splitlines() if ln.strip()}
                distro_exists = self.settings.wsl_distro in distros
            else:
                rc_status, _, _ = self._wsl_runner(["--status"], 4.0)
                wsl_available = rc_status == 0

            if distro_exists and probe_wsl_internals:
                rc_venv, _, _ = self._wsl_runner(
                    [
                        "-d",
                        self.settings.wsl_distro,
                        "--",
                        "bash",
                        "-c",
                        "test -x /root/book_ocr_workspace/vllm_server/.venv/bin/vllm && "
                        "test -x /root/book_ocr_workspace/paddle_client/.venv/bin/python",
                    ],
                    8.0,
                )
                engine_venvs_ready = rc_venv == 0
            elif not distro_exists:
                engine_venvs_ready = False

        port_status = self._port_probe(self.settings.vllm_url, self.settings.vllm_model)

        checks: list[CheckItem] = []
        checks.append(
            CheckItem(
                key="os",
                label="운영체제",
                status="ok" if is_windows else "warn",
                detail=(
                    f"{os_name} ({arch})"
                    if is_windows
                    else f"{os_name} ({arch}) — 로컬 WSL2 엔진은 Windows 전용이며, Vision API 모드를 사용할 수 있습니다."
                ),
            )
        )

        if vram_profile.supported_local:
            gpu_label = gpu_name or "NVIDIA GPU"
            checks.append(
                CheckItem(
                    key="gpu",
                    label="그래픽카드 (VRAM)",
                    status="ok",
                    detail=f"{gpu_label} · {vram_profile.reason}",
                )
            )
        else:
            gpu_label = gpu_name or "NVIDIA GPU 없음"
            checks.append(
                CheckItem(
                    key="gpu",
                    label="그래픽카드 (VRAM)",
                    status="warn",
                    detail=f"{gpu_label} — {vram_profile.reason}",
                )
            )

        checks.append(
            CheckItem(
                key="disk",
                label="저장 공간",
                status="ok" if disk_free_gb >= MIN_RECOMMENDED_DISK_GB else "warn",
                detail=(
                    f"{data_dir.drive or str(data_dir)} 여유 {disk_free_gb:.1f} GB"
                    if disk_free_gb >= MIN_RECOMMENDED_DISK_GB
                    else f"{data_dir.drive or str(data_dir)} 여유 {disk_free_gb:.1f} GB (로컬 엔진 최초 설치 시 12GB 이상 권장)"
                ),
            )
        )

        if is_windows:
            checks.append(
                CheckItem(
                    key="wsl",
                    label="WSL2 가상화",
                    status="ok" if wsl_available else "error",
                    detail=(
                        "사용 가능"
                        if wsl_available
                        else "WSL2 미설치/비활성화 — 관리자 PowerShell에서 `wsl --install --no-distribution` 실행 후 1회 재부팅 필요"
                    ),
                )
            )
            if distro_exists and engine_venvs_ready is True:
                eng_status: CheckStatus = "ok"
                eng_detail = f"전용 배포판({self.settings.wsl_distro}) 및 vLLM/PaddleOCR 환경 준비 완료"
            elif distro_exists and engine_venvs_ready is None:
                eng_status = "ok"
                eng_detail = f"전용 배포판({self.settings.wsl_distro}) 확인됨"
            elif distro_exists and engine_venvs_ready is False:
                eng_status = "warn"
                eng_detail = f"배포판({self.settings.wsl_distro})은 있으나 내부 AI 엔진 패키지가 미완료 상태 — 원클릭 재설치로 이어서 완료 가능"
            else:
                eng_status = "warn"
                eng_detail = f"전용 AI 엔진({self.settings.wsl_distro}) 미설치 — 원클릭 자동 설치 또는 Vision API 모드 사용 가능"
            checks.append(CheckItem(key="engine", label="로컬 AI 엔진", status=eng_status, detail=eng_detail))

        if port_status == "vllm_ready":
            port_item = CheckItem(key="port", label="엔진 포트", status="ok", detail=f"{self.settings.vllm_url} 정상 응답 중")
        elif port_status == "free":
            port_item = CheckItem(key="port", label="엔진 포트", status="ok", detail=f"{self.settings.vllm_url} 대기 중 (충돌 없음)")
        else:
            port_item = CheckItem(
                key="port",
                label="엔진 포트",
                status="warn",
                detail=f"{self.settings.vllm_url} 포트를 다른 프로그램이 사용 중입니다.",
            )
        checks.append(port_item)

        can_install_local = is_windows and vram_profile.supported_local
        local_engine_ready = (
            can_install_local
            and wsl_available
            and distro_exists
            and (engine_venvs_ready is not False)
        )
        recommended_backend: Literal["local_wsl", "vision_api"] = (
            "local_wsl" if can_install_local else "vision_api"
        )

        return DoctorReport(
            os_name=os_name,
            arch=arch,
            gpu_name=gpu_name,
            vram_total_gb=vram_gb,
            vram_profile=vram_profile,
            disk_free_gb=disk_free_gb,
            data_dir=data_dir,
            models_dir=models_dir,
            wsl_available=wsl_available,
            distro_exists=distro_exists,
            engine_venvs_ready=engine_venvs_ready,
            port_status=port_status,
            recommended_backend=recommended_backend,
            can_install_local_engine=can_install_local,
            local_engine_ready=local_engine_ready,
            checks=checks,
        )
