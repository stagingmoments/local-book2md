from __future__ import annotations

import json
import shlex
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import IO, Callable

from pdf_to_md.config import APP_ROOT, ConversionOptions, resolve_resource_path, win_to_wsl_path
from pdf_to_md.doctor import detect_local_vram_profile, select_vram_profile


def resolve_vllm_runtime_params(
    options: ConversionOptions,
    vram_total_gb: float | None = None,
) -> tuple[float, int, str, int]:
    """Compute (gpu_memory_utilization, max_num_batched_tokens, host, port) with VRAM auto-tuning."""
    parsed = urllib.parse.urlparse(options.vllm_url)
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port or (443 if parsed.scheme == "https" else 8000))

    if options.vllm_gpu_memory_utilization is not None and options.vllm_max_num_batched_tokens is not None:
        return (
            float(options.vllm_gpu_memory_utilization),
            int(options.vllm_max_num_batched_tokens),
            host,
            port,
        )

    if options.auto_tune_vram:
        profile = (
            select_vram_profile(vram_total_gb)
            if vram_total_gb is not None
            else detect_local_vram_profile(allow_cli_fallback=False)
        )
        util = (
            float(options.vllm_gpu_memory_utilization)
            if options.vllm_gpu_memory_utilization is not None
            else profile.gpu_memory_utilization
        )
        tokens = (
            int(options.vllm_max_num_batched_tokens)
            if options.vllm_max_num_batched_tokens is not None
            else profile.max_num_batched_tokens
        )
        return util, tokens, host, port

    return (
        float(options.vllm_gpu_memory_utilization if options.vllm_gpu_memory_utilization is not None else 0.40),
        int(options.vllm_max_num_batched_tokens if options.vllm_max_num_batched_tokens is not None else 8192),
        host,
        port,
    )


def summarize_vllm_log_stage(log_path: Path) -> str:
    """Translate the tail of vllm_daemon.log into a concise Korean startup status."""
    default_msg = "WSL2 리눅스 및 AI 엔진 시동 중..."
    if not log_path.exists():
        return default_msg
    try:
        size = log_path.stat().st_size
        if size == 0:
            return default_msg
        with log_path.open("rb") as fh:
            if size > 8192:
                fh.seek(-8192, 2)
            tail = fh.read().decode("utf-8", errors="replace").lower()
    except Exception:
        return default_msg

    if "application startup complete" in tail or "uvicorn running" in tail:
        return "AI 엔진 서버 최종 연결 확인 중..."
    if "capturing cuda" in tail or "cuda graph" in tail or "torch.compile" in tail or "compile" in tail:
        return "그래픽카드 고속 연산 최적화(그래프 구성) 중..."
    if "loading weights" in tail or "safetensors" in tail or "starting to load model" in tail or "checkpoint" in tail:
        return "글자 인식 AI 모델(1.8GB) 그래픽카드에 불러오는 중..."
    if "initializing" in tail or "api server" in tail or "vllm" in tail:
        return "AI 엔진 초기 환경 구성 중..."
    return default_msg


class WslEngineManager:
    """Manages on-demand startup and clean shutdown of vLLM inside the D: WSL2 instance."""

    def __init__(self, options: ConversionOptions) -> None:
        self.options = options
        self._daemon_proc: subprocess.Popen | None = None
        self._log_handle: IO[str] | None = None
        self._started_by_us = False

    def is_vllm_ready(self, timeout_s: float = 2.0) -> bool:
        """Return True iff vLLM responds 200 AND serves the exact configured model."""
        url = self.options.vllm_url.rstrip("/") + "/models"
        try:
            with urllib.request.urlopen(url, timeout=timeout_s) as resp:
                if resp.status != 200:
                    return False
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            return False

        models = [m.get("id") for m in data.get("data", []) if isinstance(m, dict)]
        if self.options.vllm_model in models:
            return True
        if models:
            raise RuntimeError(
                f"Port 8000 is occupied by incompatible model(s) {models}; expected '{self.options.vllm_model}'."
            )
        return False

    def _read_log_tail(self, max_chars: int = 800) -> str:
        log_path = Path(self.options.temp_dir) / "vllm_daemon.log"
        if not log_path.exists():
            return ""
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
            return text[-max_chars:].strip()
        except Exception:
            return ""

    def start_vllm(self) -> None:
        """Launch the vLLM server inside WSL2 with log capture and without opening a console."""
        if self._daemon_proc is not None and self._daemon_proc.poll() is None:
            return
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        Path(self.options.temp_dir).mkdir(parents=True, exist_ok=True)
        log_path = Path(self.options.temp_dir) / "vllm_daemon.log"
        self._log_handle = log_path.open("w", encoding="utf-8", errors="replace", buffering=1)

        repo_script = resolve_resource_path("scripts/wsl/run_vllm_fg.sh", app_root=APP_ROOT)
        stop_script = resolve_resource_path("scripts/wsl/stop_vllm.sh", app_root=APP_ROOT)
        gpu_util, max_tokens, host, port = resolve_vllm_runtime_params(self.options)
        models_q = shlex.quote(win_to_wsl_path(self.options.models_dir))
        model_id_q = shlex.quote(self.options.vllm_model)
        host_q = shlex.quote(host)
        if repo_script.exists():
            script_q = shlex.quote(win_to_wsl_path(repo_script))
            stop_sync = ""
            if stop_script.exists():
                stop_q = shlex.quote(win_to_wsl_path(stop_script))
                stop_sync = f"tr -d '\\r' < {stop_q} > /root/book_ocr_workspace/stop_vllm.sh && chmod +x /root/book_ocr_workspace/stop_vllm.sh && "
            run_cmd = (
                f"mkdir -p /root/book_ocr_workspace && {stop_sync}"
                f"tr -d '\\r' < {script_q} > /root/book_ocr_workspace/run_vllm_fg.sh && "
                "chmod +x /root/book_ocr_workspace/run_vllm_fg.sh && "
                f"export MODELS_ROOT={models_q} VLLM_MODEL={model_id_q} "
                f"VLLM_HOST={host_q} VLLM_PORT={port} "
                f"VLLM_GPU_MEM_UTIL={gpu_util:.2f} VLLM_MAX_BATCHED_TOKENS={max_tokens} && "
                "exec /root/book_ocr_workspace/run_vllm_fg.sh"
            )
            cmd = ["wsl", "-d", self.options.wsl_distro, "--", "bash", "-c", run_cmd]
        else:
            cmd = [
                "wsl",
                "-d",
                self.options.wsl_distro,
                "--",
                "/usr/bin/env",
                f"MODELS_ROOT={win_to_wsl_path(self.options.models_dir)}",
                f"VLLM_MODEL={self.options.vllm_model}",
                f"VLLM_HOST={host}",
                f"VLLM_PORT={port}",
                f"VLLM_GPU_MEM_UTIL={gpu_util:.2f}",
                f"VLLM_MAX_BATCHED_TOKENS={max_tokens}",
                "bash",
                "/root/book_ocr_workspace/run_vllm_fg.sh",
            ]

        self._started_by_us = True
        self._daemon_proc = subprocess.Popen(
            cmd,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            creationflags=creation_flags,
        )

    def wait_until_ready(
        self,
        timeout_s: float = 300.0,
        poll_interval_s: float = 1.0,
        cancel_event: threading.Event | None = None,
        status_cb: Callable[[str, float], None] | None = None,
    ) -> None:
        """Wait until vLLM responds with the expected model or raise on cancel/exit/timeout."""
        start_t = time.monotonic()
        deadline = start_t + timeout_s
        log_path = Path(self.options.temp_dir) / "vllm_daemon.log"
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("vLLM startup cancelled by user")
            if self.is_vllm_ready(timeout_s=2.0):
                return
            if self._daemon_proc is not None and self._daemon_proc.poll() is not None:
                tail = self._read_log_tail()
                raise RuntimeError(
                    f"vLLM WSL process exited early (code {self._daemon_proc.returncode}). {tail}".strip()
                )
            if status_cb is not None:
                try:
                    stage = summarize_vllm_log_stage(log_path)
                    status_cb(stage, max(0.0, time.monotonic() - start_t))
                except Exception:
                    pass
            time.sleep(min(poll_interval_s, max(0.05, deadline - time.monotonic())))

        tail = self._read_log_tail()
        raise TimeoutError(f"vLLM server did not become ready within {timeout_s:.0f}s. {tail}".strip())

    def ensure_ready(
        self,
        timeout_s: float = 300.0,
        cancel_event: threading.Event | None = None,
        status_cb: Callable[[str, float], None] | None = None,
    ) -> bool:
        """Ensure vLLM is ready; cleans up WSL/VRAM immediately if startup fails or is cancelled."""
        if self.is_vllm_ready():
            return False
        self.start_vllm()
        try:
            self.wait_until_ready(timeout_s=timeout_s, cancel_event=cancel_event, status_cb=status_cb)
            return True
        except BaseException:
            self.shutdown(terminate_wsl=True)
            raise

    def shutdown(self, terminate_wsl: bool = True) -> None:
        """Stop vLLM cleanly and optionally terminate the WSL2 distro to reclaim 100% VRAM/RAM."""
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                [
                    "wsl",
                    "-d",
                    self.options.wsl_distro,
                    "--",
                    "bash",
                    "/root/book_ocr_workspace/stop_vllm.sh",
                ],
                capture_output=True,
                creationflags=creation_flags,
                timeout=15,
            )
        except Exception:
            pass

        if self._daemon_proc is not None:
            try:
                self._daemon_proc.terminate()
                self._daemon_proc.wait(timeout=5)
            except Exception:
                try:
                    self._daemon_proc.kill()
                except Exception:
                    pass
            self._daemon_proc = None

        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except Exception:
                pass
            self._log_handle = None

        if terminate_wsl:
            try:
                subprocess.run(
                    ["wsl", "-t", self.options.wsl_distro],
                    capture_output=True,
                    creationflags=creation_flags,
                    timeout=20,
                )
            except Exception:
                pass
        self._started_by_us = False
