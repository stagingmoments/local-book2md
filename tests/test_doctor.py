import io
import json
from pathlib import Path

from pdf_to_md.cli import main as cli_main
from pdf_to_md.config import AppSettings, ConversionOptions
from pdf_to_md.doctor import (
    SystemDoctor,
    _decode_wsl_output,
    select_vram_profile,
)
from pdf_to_md.ocr_client import WslPaddleOcrClient
from pdf_to_md.wsl_engine import WslEngineManager, resolve_vllm_runtime_params


def test_select_vram_profile_covers_all_hardware_tiers():
    p_none = select_vram_profile(None)
    assert p_none.tier == "insufficient" and p_none.supported_local is False

    p_6gb = select_vram_profile(6.0)
    assert p_6gb.tier == "insufficient" and p_6gb.supported_local is False

    p_8gb = select_vram_profile(8.0)
    assert p_8gb.tier == "entry_8gb" and p_8gb.supported_local is True
    assert p_8gb.gpu_memory_utilization == 0.65
    assert p_8gb.vl_rec_max_concurrency == 2
    assert p_8gb.max_num_batched_tokens == 4096

    p_12gb = select_vram_profile(12.0)
    assert p_12gb.tier == "mid_12gb" and p_12gb.supported_local is True
    assert p_12gb.gpu_memory_utilization == 0.55
    assert p_12gb.vl_rec_max_concurrency == 4
    assert p_12gb.max_num_batched_tokens == 8192

    p_16gb = select_vram_profile(16.0)
    assert p_16gb.tier == "high_16gb" and p_16gb.supported_local is True
    assert p_16gb.gpu_memory_utilization == 0.40
    assert p_16gb.vl_rec_max_concurrency == 6
    assert p_16gb.max_num_batched_tokens == 8192


def test_decode_wsl_output_handles_utf16le_and_utf8():
    raw_utf16 = "\ufeffUbuntu\r\npdf-ocr-vllm\r\n".encode("utf-16-le")
    decoded16 = _decode_wsl_output(raw_utf16)
    assert "pdf-ocr-vllm" in decoded16
    assert "\x00" not in decoded16

    raw_utf8 = "Ubuntu\npdf-ocr-vllm\n".encode("utf-8")
    assert "pdf-ocr-vllm" in _decode_wsl_output(raw_utf8)


def test_system_doctor_scenarios_ready_missing_wsl_low_vram_and_macos(tmp_path: Path):
    settings = AppSettings(data_dir=tmp_path, models_dir=tmp_path / "models", wsl_distro="pdf-ocr-vllm")

    # 1. Fully ready Windows + 16GB GPU
    def fake_wsl_ready(args, timeout):
        if args[:2] == ["--list", "--quiet"]:
            return 0, "Ubuntu\npdf-ocr-vllm\n", ""
        return 0, "", ""

    rep_ok = SystemDoctor(
        settings=settings,
        app_root=tmp_path,
        gpu_probe=lambda: ("NVIDIA GeForce RTX 4080", 16.0),
        wsl_runner=fake_wsl_ready,
        disk_free_probe=lambda p: 120.0,
        port_probe=lambda u, m: "free",
        os_probe=lambda: ("Windows", "AMD64"),
    ).diagnose(probe_wsl_internals=True)

    assert rep_ok.local_engine_ready is True
    assert rep_ok.can_install_local_engine is True
    assert rep_ok.recommended_backend == "local_wsl"
    assert rep_ok.vram_profile.tier == "high_16gb"
    assert "[OK] 로컬 AI 엔진" in rep_ok.format_human()
    assert rep_ok.to_dict()["local_engine_ready"] is True

    # 2. Windows + 8GB GPU + WSL ready but distro not installed yet
    rep_8gb = SystemDoctor(
        settings=settings,
        app_root=tmp_path,
        gpu_probe=lambda: ("NVIDIA GeForce RTX 4060", 8.0),
        wsl_runner=lambda args, t: (0, "Ubuntu\n", "") if args[:2] == ["--list", "--quiet"] else (1, "", ""),
        disk_free_probe=lambda p: 50.0,
        port_probe=lambda u, m: "occupied_other",
        os_probe=lambda: ("Windows", "AMD64"),
    ).diagnose(probe_wsl_internals=True)

    assert rep_8gb.can_install_local_engine is True
    assert rep_8gb.local_engine_ready is False
    assert rep_8gb.vram_profile.tier == "entry_8gb"
    assert any(c.key == "port" and c.status == "warn" for c in rep_8gb.checks)

    # 3. Windows + no GPU / WSL disabled -> recommends Vision API
    rep_nogpu = SystemDoctor(
        settings=settings,
        app_root=tmp_path,
        gpu_probe=lambda: (None, None),
        wsl_runner=lambda args, t: (-1, "", "wsl.exe not found"),
        disk_free_probe=lambda p: 8.0,
        port_probe=lambda u, m: "free",
        os_probe=lambda: ("Windows", "AMD64"),
    ).diagnose(probe_wsl_internals=False)

    assert rep_nogpu.can_install_local_engine is False
    assert rep_nogpu.recommended_backend == "vision_api"
    assert any(c.key == "wsl" and c.status == "error" for c in rep_nogpu.checks)
    assert any(c.key == "disk" and c.status == "warn" for c in rep_nogpu.checks)

    # 4. macOS -> recommends Vision API without WSL error
    rep_mac = SystemDoctor(
        settings=settings,
        app_root=tmp_path,
        gpu_probe=lambda: (None, None),
        wsl_runner=lambda args, t: (-1, "", ""),
        disk_free_probe=lambda p: 200.0,
        port_probe=lambda u, m: "free",
        os_probe=lambda: ("Darwin", "arm64"),
    ).diagnose(probe_wsl_internals=False)

    assert rep_mac.recommended_backend == "vision_api"
    assert not any(c.key == "wsl" for c in rep_mac.checks)


def test_vram_auto_tuning_injects_into_wsl_engine_and_ocr_client(monkeypatch, tmp_path: Path):
    opts = ConversionOptions(temp_dir=tmp_path / "temp", models_dir=tmp_path / "models", auto_tune_vram=True)
    util, tokens, host, port = resolve_vllm_runtime_params(opts, vram_total_gb=8.0)
    assert (util, tokens, host, port) == (0.65, 4096, "127.0.0.1", 8000)

    # Explicit override beats auto-tune
    manual_opts = ConversionOptions(
        vllm_gpu_memory_utilization=0.72,
        vllm_max_num_batched_tokens=6144,
        vllm_url="http://127.0.0.1:8123/v1",
    )
    assert resolve_vllm_runtime_params(manual_opts, vram_total_gb=8.0) == (0.72, 6144, "127.0.0.1", 8123)

    # Simulate an 8GB GPU during start_vllm and WslPaddleOcrClient.process_page
    monkeypatch.setattr("pdf_to_md.wsl_engine.detect_local_vram_profile", lambda allow_cli_fallback=False: select_vram_profile(8.0))
    monkeypatch.setattr("pdf_to_md.ocr_client.detect_local_vram_profile", lambda allow_cli_fallback=False: select_vram_profile(8.0))

    captured_cmds: list[list[str]] = []
    sent_payloads: list[str] = []

    class DummyProc:
        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO('{"ok": true, "blocks": []}\n')
            self.stderr = io.StringIO("")
            orig_write = self.stdin.write

            def spy_write(s):
                sent_payloads.append(s)
                return orig_write(s)

            self.stdin.write = spy_write  # type: ignore[method-assign]

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    monkeypatch.setattr("subprocess.Popen", lambda cmd, **kw: (captured_cmds.append(list(cmd)), DummyProc())[1])

    mgr = WslEngineManager(opts)
    mgr.start_vllm()
    assert "VLLM_GPU_MEM_UTIL=0.65" in " ".join(captured_cmds[0])
    assert "VLLM_MAX_BATCHED_TOKENS=4096" in " ".join(captured_cmds[0])

    client = WslPaddleOcrClient(opts)
    img = tmp_path / "p1.png"
    img.write_bytes(b"png")
    client.process_page(img, 1, opts)
    client.close()
    req = json.loads(sent_payloads[0])
    assert req["vl_rec_max_concurrency"] == 2


def test_cli_doctor_json_outputs_valid_report(monkeypatch, capsys, tmp_path: Path):
    fake_rep = SystemDoctor(
        settings=AppSettings(data_dir=tmp_path),
        app_root=tmp_path,
        gpu_probe=lambda: ("NVIDIA Test GPU", 12.0),
        wsl_runner=lambda args, t: (0, "pdf-ocr-vllm\n", ""),
        disk_free_probe=lambda p: 80.0,
        port_probe=lambda u, m: "free",
        os_probe=lambda: ("Windows", "AMD64"),
    ).diagnose(probe_wsl_internals=True)

    monkeypatch.setattr("pdf_to_md.cli.SystemDoctor.diagnose", lambda self, probe_wsl_internals=True: fake_rep)
    rc = cli_main(["--doctor", "--json"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["gpu_name"] == "NVIDIA Test GPU"
    assert parsed["vram_profile"]["tier"] == "mid_12gb"
