from pathlib import Path

from pdf_to_md.gpu_monitor import GpuMonitor, GpuStats


def test_gpu_stats_badge_format():
    stats = GpuStats(util_pct=64, mem_used_gb=9.68, mem_total_gb=16.0)
    assert stats.format_badge_suffix() == "GPU 64% · VRAM 9.7/16GB"


def test_gpu_monitor_reads_real_nvml_and_handles_missing_gracefully(monkeypatch, tmp_path: Path):
    mon = GpuMonitor(allow_cli_fallback=False)
    try:
        stats = mon.read_stats()
        if mon.NVML_DLL_PATH.exists():
            assert stats is not None
            assert 0 <= stats.util_pct <= 100
            assert stats.mem_total_gb >= 1.0
    finally:
        mon.close()

    # Simulate missing DLL without spawning CLI fallback
    mon_missing = GpuMonitor(allow_cli_fallback=False)
    monkeypatch.setattr(mon_missing, "NVML_DLL_PATH", tmp_path / "nonexistent_nvml.dll")
    monkeypatch.setattr("ctypes.WinDLL", lambda *a, **kw: (_ for _ in ()).throw(OSError("no dll")))
    assert mon_missing.read_stats() is None
