from pathlib import Path

from pdf_to_md.config import ConversionOptions
from pdf_to_md.ocr_client import WslPaddleOcrClient
from pdf_to_md.wsl_engine import WslEngineManager, summarize_vllm_log_stage


def test_wsl_engine_manager_commands_and_readiness(monkeypatch):
    calls: list[list[str]] = []

    class DummyProc:
        def poll(self):
            return None

        def terminate(self):
            pass

    def fake_popen(cmd, **kwargs):
        calls.append(cmd)
        return DummyProc()

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        class R:
            returncode = 0
            stdout = ""
        return R()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("subprocess.run", fake_run)

    mgr = WslEngineManager(ConversionOptions(wsl_distro="pdf-ocr-vllm"))
    mgr.start_vllm()
    assert any("pdf-ocr-vllm" in c and "/root/book_ocr_workspace/run_vllm_fg.sh" in " ".join(c) for c in calls)

    mgr.shutdown(terminate_wsl=True)
    assert any("wsl" in c[0].lower() and "-t" in c and "pdf-ocr-vllm" in c for c in calls)


def test_wsl_engine_manager_quotes_single_quotes_in_script_path(monkeypatch, tmp_path: Path):
    captured_cmds: list[list[str]] = []

    class DummyProc:
        def poll(self):
            return None

        def terminate(self):
            pass

    monkeypatch.setattr("subprocess.Popen", lambda cmd, **kw: (captured_cmds.append(cmd), DummyProc())[1])

    tricky_root = tmp_path / "User's Tools"
    wsl_dir = tricky_root / "scripts" / "wsl"
    wsl_dir.mkdir(parents=True)
    (wsl_dir / "run_vllm_fg.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    (wsl_dir / "stop_vllm.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    monkeypatch.setattr("pdf_to_md.wsl_engine.APP_ROOT", tricky_root)

    mgr = WslEngineManager(ConversionOptions(temp_dir=tmp_path / "temp"))
    mgr.start_vllm()
    assert len(captured_cmds) == 1
    bash_script = captured_cmds[0][-1]
    assert "User'\"'\"'s Tools" in bash_script


def test_wsl_paddle_ocr_client_uses_env_without_shell_path_expansion(monkeypatch, tmp_path: Path):
    import io

    captured_cmd: list[str] = []

    class DummyStreams:
        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO('{"ok": true, "blocks": []}\n')
            self.stderr = io.StringIO("")

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

        def terminate(self):
            pass

    def fake_popen(cmd, **kwargs):
        captured_cmd.extend(cmd)
        return DummyStreams()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    client = WslPaddleOcrClient(ConversionOptions())
    img = tmp_path / "p1.png"
    img.write_bytes(b"png")
    res = client.process_page(img, 1, ConversionOptions())
    client.close()

    assert res["ok"] is True
    assert "/usr/bin/env" in captured_cmd
    assert "bash" not in captured_cmd


def test_summarize_vllm_log_stage_and_status_callback(monkeypatch, tmp_path: Path):
    log_path = tmp_path / "vllm_daemon.log"
    assert "WSL2" in summarize_vllm_log_stage(log_path)

    log_path.write_text("INFO Initializing API server", encoding="utf-8")
    assert "초기 환경" in summarize_vllm_log_stage(log_path)

    log_path.write_text("Starting to load model safetensors weights: 50%", encoding="utf-8")
    assert "AI 모델(1.8GB)" in summarize_vllm_log_stage(log_path)

    log_path.write_text("Capturing CUDA graphs 100%", encoding="utf-8")
    assert "고속 연산 최적화" in summarize_vllm_log_stage(log_path)

    log_path.write_text("Application startup complete. Uvicorn running on 127.0.0.1:8000", encoding="utf-8")
    assert "최종 연결" in summarize_vllm_log_stage(log_path)

    mgr = WslEngineManager(ConversionOptions(temp_dir=tmp_path))
    checks = {"n": 0}

    def fake_ready(timeout_s=2.0):
        checks["n"] += 1
        return checks["n"] >= 3

    monkeypatch.setattr(mgr, "is_vllm_ready", fake_ready)
    stages: list[tuple[str, float]] = []
    mgr.wait_until_ready(timeout_s=5.0, poll_interval_s=0.05, status_cb=lambda m, e: stages.append((m, e)))
    assert len(stages) >= 2
    assert "최종 연결" in stages[-1][0]

