import hashlib
import threading
from pathlib import Path

from PySide6 import QtWidgets

from pdf_to_md.cli import main as cli_main
from pdf_to_md.config import AppSettings
from pdf_to_md.doctor import SystemDoctor
from pdf_to_md.engine_installer import (
    UBUNTU_ROOTFS_FILENAME,
    LocalEngineInstaller,
    parse_sha256sums,
    verify_file_sha256,
)
from pdf_to_md.gui import EngineSettingsDialog


def test_parse_sha256sums_and_verify_file(tmp_path: Path):
    sample = tmp_path / UBUNTU_ROOTFS_FILENAME
    sample.write_bytes(b"ubuntu-rootfs-payload")
    digest = hashlib.sha256(b"ubuntu-rootfs-payload").hexdigest()

    manifest = f"{digest} *{UBUNTU_ROOTFS_FILENAME}\n{'0'*64} *other.tar.gz\n"
    assert parse_sha256sums(manifest, UBUNTU_ROOTFS_FILENAME) == digest
    assert parse_sha256sums(manifest, "missing.tar.gz") is None
    assert verify_file_sha256(sample, digest) is True
    assert verify_file_sha256(sample, "f" * 64) is False


def _make_doctor(
    tmp_path: Path,
    *,
    vram_gb: float | None = 12.0,
    wsl_ok: bool = True,
    distro_exists: bool = False,
    venvs_ready: bool = False,
    os_name: str = "Windows",
) -> SystemDoctor:
    settings = AppSettings(data_dir=tmp_path, models_dir=tmp_path / "models", wsl_distro="pdf-ocr-vllm")

    def fake_wsl(args, timeout):
        if not wsl_ok:
            return -1, "", "wsl disabled"
        if args[:2] == ["--list", "--quiet"]:
            return 0, ("Ubuntu\npdf-ocr-vllm\n" if distro_exists else "Ubuntu\n"), ""
        if args[:2] == ["-d", "pdf-ocr-vllm"]:
            return (0, "", "") if venvs_ready else (1, "", "")
        return 0, "", ""

    return SystemDoctor(
        settings=settings,
        app_root=tmp_path,
        gpu_probe=lambda: ("NVIDIA RTX", vram_gb),
        wsl_runner=fake_wsl,
        disk_free_probe=lambda p: 100.0,
        port_probe=lambda u, m: "free",
        os_probe=lambda: (os_name, "AMD64"),
    )


def test_installer_plan_blocking_idempotent_resume_and_dry_run(tmp_path: Path):
    # 1. WSL disabled -> needs activation + admin command
    doc_nowsl = _make_doctor(tmp_path, wsl_ok=False)
    inst_nowsl = LocalEngineInstaller(settings=doc_nowsl.settings, app_root=tmp_path, doctor=doc_nowsl)
    plan_nowsl = inst_nowsl.build_plan()
    assert plan_nowsl.can_proceed is False
    assert plan_nowsl.needs_wsl_activation is True
    assert "wsl --install --no-distribution" in (plan_nowsl.blocking_reason or "")

    # 2. Low VRAM (6GB) -> blocked unless force=True
    doc_low = _make_doctor(tmp_path, vram_gb=6.0)
    inst_low = LocalEngineInstaller(settings=doc_low.settings, app_root=tmp_path, doctor=doc_low)
    assert inst_low.build_plan(force=False).can_proceed is False
    assert inst_low.build_plan(force=True).can_proceed is True

    # 3. Distro exists but venvs incomplete -> skips rootfs download & --import (idempotent resume!)
    doc_partial = _make_doctor(tmp_path, distro_exists=True, venvs_ready=False)
    inst_partial = LocalEngineInstaller(settings=doc_partial.settings, app_root=tmp_path, doctor=doc_partial)
    plan_partial = inst_partial.build_plan()
    assert plan_partial.can_proceed is True
    assert not any("다운로드" in s for s in plan_partial.steps)
    assert any("vLLM" in s for s in plan_partial.steps)

    # 4. Dry-run returns preview without running any download or wsl commands
    doc_fresh = _make_doctor(tmp_path, distro_exists=False)
    inst_fresh = LocalEngineInstaller(
        settings=doc_fresh.settings,
        app_root=tmp_path,
        doctor=doc_fresh,
        download_file_fn=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Must not download on dry-run")),
        stream_cmd_fn=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Must not run wsl on dry-run")),
    )
    res_dry = inst_fresh.install(dry_run=True)
    assert res_dry.ok is True and res_dry.dry_run is True
    assert "Ubuntu 24.04" in res_dry.message


def test_installer_checksum_mismatch_cancel_and_full_flow(tmp_path: Path):
    # Create dummy scripts/wsl files under tmp_path
    wsl_scripts = tmp_path / "scripts" / "wsl"
    wsl_scripts.mkdir(parents=True)
    (wsl_scripts / "provision_distro.sh").write_text("#!/usr/bin/env bash\necho '[DONE]'\n", encoding="utf-8")
    (wsl_scripts / "run_vllm_fg.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (wsl_scripts / "stop_vllm.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    payload = b"valid-ubuntu-rootfs-bytes"
    valid_sha = hashlib.sha256(payload).hexdigest()
    manifest = f"{valid_sha} *{UBUNTU_ROOTFS_FILENAME}\n"

    # 1. Corrupted download fails SHA-256 check and unlinks bad tarball
    doc = _make_doctor(tmp_path, distro_exists=False)

    def bad_download(url, dst, cb, cancel_ev):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"corrupted-bytes")
        return dst

    inst_bad = LocalEngineInstaller(
        settings=doc.settings,
        app_root=tmp_path,
        doctor=doc,
        fetch_text_fn=lambda url: manifest,
        download_file_fn=bad_download,
    )
    res_bad = inst_bad.install()
    assert res_bad.ok is False
    assert "SHA-256" in res_bad.message
    assert not (tmp_path / "temp" / "wsl_rootfs" / UBUNTU_ROOTFS_FILENAME).exists()

    # 2. Cancel event aborts cleanly
    cancel_ev = threading.Event()
    cancel_ev.set()
    res_cancel = inst_bad.install(cancel_event=cancel_ev)
    assert res_cancel.ok is False and res_cancel.cancelled is True

    # 3. Full valid flow: download -> verify -> wsl --import -> provision_distro.sh -> sync scripts
    ran_cmds: list[list[str]] = []
    dl_calls = {"n": 0}

    def good_download(url, dst, cb, cancel_ev):
        dl_calls["n"] += 1
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(payload)
        if cb:
            cb(len(payload), len(payload))
        return dst

    def fake_stream(cmd, on_line, cancel_ev):
        ran_cmds.append(list(cmd))
        if on_line:
            on_line("[STEP 1/4] ok")
            on_line("[DONE] ok")
        return 0

    inst_ok = LocalEngineInstaller(
        settings=doc.settings,
        app_root=tmp_path,
        doctor=doc,
        fetch_text_fn=lambda url: manifest,
        download_file_fn=good_download,
        stream_cmd_fn=fake_stream,
    )
    progress_events: list[tuple[int, str, str]] = []
    res_ok = inst_ok.install(progress_cb=lambda p, s, m: progress_events.append((p, s, m)))
    assert res_ok.ok is True
    assert dl_calls["n"] == 1
    assert any("--import" in c and str(tmp_path / "wsl_ocr") in c for c in ran_cmds)
    assert any("provision_distro.sh" in " ".join(c) for c in ran_cmds)
    assert progress_events[-1][0] == 100

    # 4. Re-running with cached verified tarball skips download!
    res_cached = inst_ok.install()
    assert res_cached.ok is True
    assert dl_calls["n"] == 1


def test_gui_diagnostics_tab_and_cli_setup_dry_run(monkeypatch, capsys, tmp_path: Path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    doc_nowsl = _make_doctor(tmp_path, wsl_ok=False)
    dlg = EngineSettingsDialog(doc_nowsl.settings, settings_path=tmp_path / "settings.json", doctor=doc_nowsl)
    assert dlg.wsl_help_row.isHidden() is False
    assert dlg.btn_install_engine.isEnabled() is False
    assert "WSL2" in dlg.diag_box.toPlainText()
    dlg.deleteLater()
    app.processEvents()

    doc_ready = _make_doctor(tmp_path, wsl_ok=True, distro_exists=True, venvs_ready=True)
    monkeypatch.setattr("pdf_to_md.cli.LocalEngineInstaller", lambda: LocalEngineInstaller(settings=doc_ready.settings, app_root=tmp_path, doctor=doc_ready))
    rc = cli_main(["--setup-engine", "--dry-run"])
    assert rc == 0
    assert "준비" in capsys.readouterr().out
