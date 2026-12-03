from __future__ import annotations

import ctypes
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GpuStats:
    """Snapshot of primary GPU compute utilization and VRAM memory usage."""

    util_pct: int
    mem_used_gb: float
    mem_total_gb: float

    def format_badge_suffix(self) -> str:
        return f"GPU {self.util_pct}% · VRAM {self.mem_used_gb:.1f}/{self.mem_total_gb:.0f}GB"


class _NvmlUtilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlMemoryInfo(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


class GpuMonitor:
    """Reads live GPU stats via Windows NVML DLL without spawning console processes."""

    NVML_DLL_PATH = Path(r"C:\Windows\System32\nvml.dll")

    def __init__(self, allow_cli_fallback: bool = False) -> None:
        self._allow_cli_fallback = allow_cli_fallback
        self._nvml: ctypes.WinDLL | None = None
        self._initialized = False
        self._device = ctypes.c_void_p()

    def _ensure_nvml(self) -> bool:
        if self._initialized and self._nvml is not None and self._device.value:
            return True
        if not hasattr(ctypes, "WinDLL"):
            return False
        try:
            dll_target = str(self.NVML_DLL_PATH) if self.NVML_DLL_PATH.exists() else "nvml.dll"
            nvml = ctypes.WinDLL(dll_target)
            if nvml.nvmlInit_v2() != 0:
                return False
            dev = ctypes.c_void_p()
            if nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev)) != 0:
                try:
                    nvml.nvmlShutdown()
                except Exception:
                    pass
                return False
            self._nvml = nvml
            self._device = dev
            self._initialized = True
            return True
        except Exception:
            self._nvml = None
            self._initialized = False
            self._device = ctypes.c_void_p()
            return False

    def read_stats(self) -> GpuStats | None:
        """Return primary GPU utilization and VRAM usage in GB, or None if unavailable."""
        if self._ensure_nvml():
            assert self._nvml is not None
            try:
                util = _NvmlUtilization()
                mem = _NvmlMemoryInfo()
                rc_u = self._nvml.nvmlDeviceGetUtilizationRates(self._device, ctypes.byref(util))
                rc_m = self._nvml.nvmlDeviceGetMemoryInfo(self._device, ctypes.byref(mem))
                if rc_u == 0 and rc_m == 0 and mem.total > 0:
                    gb = 1024.0 ** 3
                    return GpuStats(
                        util_pct=int(util.gpu),
                        mem_used_gb=mem.used / gb,
                        mem_total_gb=mem.total / gb,
                    )
            except Exception:
                pass
            self.close()

        if self._allow_cli_fallback:
            return self._read_via_nvidia_smi()
        return None

    def read_device_name(self) -> str | None:
        """Return primary NVIDIA GPU model name, or None if unavailable."""
        if self._ensure_nvml():
            assert self._nvml is not None
            try:
                buf = ctypes.create_string_buffer(128)
                rc = self._nvml.nvmlDeviceGetName(self._device, buf, ctypes.c_uint(len(buf)))
                if rc == 0:
                    name = buf.value.decode("utf-8", errors="replace").strip()
                    if name:
                        return name
            except Exception:
                pass
        if self._allow_cli_fallback:
            return self._read_name_via_nvidia_smi()
        return None

    @staticmethod
    def _read_name_via_nvidia_smi() -> str | None:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
                timeout=1.5,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return None
            return proc.stdout.strip().splitlines()[0].strip() or None
        except Exception:
            return None

    @staticmethod
    def _read_via_nvidia_smi() -> GpuStats | None:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=utilization.gpu,memory.used,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
                timeout=1.5,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return None
            first_line = proc.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in first_line.split(",")]
            if len(parts) < 3:
                return None
            util_pct = int(float(parts[0]))
            mem_used_gb = float(parts[1]) / 1024.0
            mem_total_gb = float(parts[2]) / 1024.0
            return GpuStats(util_pct=util_pct, mem_used_gb=mem_used_gb, mem_total_gb=mem_total_gb)
        except Exception:
            return None

    def close(self) -> None:
        if self._initialized and self._nvml is not None:
            try:
                self._nvml.nvmlShutdown()
            except Exception:
                pass
        self._nvml = None
        self._initialized = False
        self._device = ctypes.c_void_p()
