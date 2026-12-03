from __future__ import annotations

import collections
import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from pdf_to_md.config import ConversionOptions, resolve_resource_path, win_to_wsl_path
from pdf_to_md.doctor import detect_local_vram_profile


class WslPaddleOcrClient:
    """Persistent Windows-to-WSL2 client wrapping wsl_worker.py with non-blocking pipe readers."""

    def __init__(self, options: ConversionOptions) -> None:
        self.options = options
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=80)
        self._tuned_max_concurrency: int | None = None

    def _start_reader_threads(self, proc: subprocess.Popen[str]) -> None:
        self._stdout_queue = queue.Queue()
        self._stderr_tail.clear()

        def drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for line in proc.stderr:
                    self._stderr_tail.append(line.rstrip("\r\n"))
            except Exception:
                pass

        def read_stdout() -> None:
            if proc.stdout is None:
                self._stdout_queue.put(None)
                return
            try:
                for line in proc.stdout:
                    self._stdout_queue.put(line)
            except Exception:
                pass
            finally:
                self._stdout_queue.put(None)

        threading.Thread(target=drain_stderr, name="wsl-ocr-stderr", daemon=True).start()
        threading.Thread(target=read_stdout, name="wsl-ocr-stdout", daemon=True).start()

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self.close()
        worker_win = Path(__file__).resolve().parent / "wsl_worker.py"
        if not worker_win.exists():
            worker_win = resolve_resource_path("scripts/wsl/wsl_worker.py")
        worker_wsl = win_to_wsl_path(worker_win)
        models_wsl = win_to_wsl_path(self.options.models_dir)
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = [
            "wsl",
            "-d",
            self.options.wsl_distro,
            "--",
            "/usr/bin/env",
            f"HF_HOME={models_wsl}/hf",
            f"PADDLE_PDX_CACHE_HOME={models_wsl}/paddlex",
            f"TORCH_HOME={models_wsl}/torch",
            "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True",
            "OMP_NUM_THREADS=1",
            "OMP_THREAD_LIMIT=1",
            "/root/book_ocr_workspace/paddle_client/.venv/bin/python",
            worker_wsl,
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creation_flags,
        )
        self._start_reader_threads(self._proc)

    def process_page(
        self,
        image_path: Path,
        page_number: int,
        options: ConversionOptions,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Send one preprocessed image to the WSL worker with per-page timeout and cancel support."""
        self._ensure_started()
        assert self._proc is not None and self._proc.stdin is not None

        effective_concurrency = options.vl_rec_max_concurrency
        if options.auto_tune_vram:
            if self._tuned_max_concurrency is None:
                profile = detect_local_vram_profile(allow_cli_fallback=False)
                self._tuned_max_concurrency = (
                    profile.vl_rec_max_concurrency if profile.supported_local else options.vl_rec_max_concurrency
                )
            effective_concurrency = min(options.vl_rec_max_concurrency, self._tuned_max_concurrency)

        req = {
            "image_path": win_to_wsl_path(image_path),
            "page_number": page_number,
            "use_doc_unwarping": options.use_doc_unwarping,
            "vllm_url": options.vllm_url,
            "vllm_model": options.vllm_model,
            "vl_rec_max_concurrency": effective_concurrency,
        }
        try:
            self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except Exception as exc:
            self.close()
            raise RuntimeError(f"Failed writing request to WSL OCR worker: {exc}") from exc

        timeout_s = max(5.0, float(options.page_timeout_s))
        deadline = time.monotonic() + timeout_s
        resp_line: str | None = None

        while True:
            if cancel_event is not None and cancel_event.is_set():
                self.close()
                raise InterruptedError("OCR cancelled by user")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                tail = " | ".join(list(self._stderr_tail)[-8:])
                self.close()
                raise TimeoutError(f"OCR timed out after {timeout_s:.0f}s on page {page_number}. {tail}".strip())
            try:
                item = self._stdout_queue.get(timeout=min(0.25, remaining))
            except queue.Empty:
                continue
            resp_line = item
            break

        if not resp_line:
            tail = " | ".join(list(self._stderr_tail)[-15:])
            self.close()
            raise RuntimeError(f"WSL OCR worker closed unexpectedly: {tail}".strip())

        data = json.loads(resp_line)
        if not data.get("ok"):
            raise RuntimeError(data.get("error", "Unknown WSL OCR worker error"))
        return data

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None and proc.poll() is None:
                    proc.stdin.write("__QUIT__\n")
                    proc.stdin.flush()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
