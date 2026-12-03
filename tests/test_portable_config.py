from pathlib import Path

from pdf_to_md.config import (
    APP_ROOT,
    AppSettings,
    ConversionOptions,
    SHARED_MODELS_ROOT,
    detect_app_paths,
    load_app_settings,
    resolve_default_models_dir,
    resolve_output_paths,
    resolve_resource_path,
    save_app_settings,
)
from pdf_to_md.ocr_client import WslPaddleOcrClient
from pdf_to_md.wsl_engine import WslEngineManager


def test_detect_app_paths_source_and_frozen(tmp_path: Path):
    fake_mod = tmp_path / "my_clone" / "src" / "pdf_to_md" / "config.py"
    fake_mod.parent.mkdir(parents=True)
    fake_mod.write_text("# stub", encoding="utf-8")

    src_app, src_res = detect_app_paths(frozen=False, module_file=fake_mod)
    assert src_app == (tmp_path / "my_clone").resolve()
    assert src_res == src_app

    fake_exe = tmp_path / "dist" / "LocalBook2MD" / "LocalBook2MD.exe"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_bytes(b"MZ")
    frz_app, frz_res = detect_app_paths(frozen=True, executable=fake_exe)
    assert frz_app == fake_exe.parent.resolve()
    assert frz_res == fake_exe.parent.resolve()


def test_resolve_resource_path_prefers_app_root_then_bundle(tmp_path: Path):
    app_dir = tmp_path / "app"
    bundle_dir = tmp_path / "app" / "_internal"
    (bundle_dir / "assets").mkdir(parents=True)
    bundled_svg = bundle_dir / "assets" / "check_white.svg"
    bundled_svg.write_text("<svg/>", encoding="utf-8")

    # Falls back to PyInstaller _internal resource root when not next to exe
    assert resolve_resource_path("assets/check_white.svg", app_root=app_dir, resource_root=bundle_dir) == bundled_svg

    # Prefers override file next to exe if present
    (app_dir / "assets").mkdir(parents=True)
    override_svg = app_dir / "assets" / "check_white.svg"
    override_svg.write_text("<svg id='custom'/>", encoding="utf-8")
    assert resolve_resource_path("assets/check_white.svg", app_root=app_dir, resource_root=bundle_dir) == override_svg


def test_resolve_default_models_dir_reuses_sibling_shared_models(tmp_path: Path):
    fresh_app = tmp_path / "fresh_user" / "LocalBook2MD"
    fresh_app.mkdir(parents=True)
    assert resolve_default_models_dir(fresh_app) == fresh_app / "models"

    existing_parent = tmp_path / "existing_setup"
    shared = existing_parent / "shared_models"
    app_with_shared = existing_parent / "pdf_to_markdown_app"
    shared.mkdir(parents=True)
    app_with_shared.mkdir(parents=True)
    assert resolve_default_models_dir(app_with_shared) == shared

    # Verify current workspace compatibility when ../shared_models exists on author's PC
    if (APP_ROOT.parent / "shared_models").is_dir():
        assert SHARED_MODELS_ROOT == APP_ROOT.parent / "shared_models"


def test_app_settings_roundtrip_malformed_safety_and_smart_c_drive_rule(tmp_path: Path):
    app_root = tmp_path / "portable_app"
    app_root.mkdir()
    settings_file = app_root / "settings.json"

    # 1. Missing file -> clean defaults
    s_default = load_app_settings(settings_file, app_root=app_root)
    assert s_default.ocr_backend == "local_wsl"
    assert s_default.effective_cache_dir(app_root) == app_root / "cache"

    # 2. Malformed JSON -> graceful fallback without crash
    settings_file.write_text("{broken json", encoding="utf-8")
    s_bad = load_app_settings(settings_file, app_root=app_root)
    assert s_bad.ocr_backend == "local_wsl"

    # 3. Round-trip with relative paths & vision_api backend
    custom = AppSettings(
        data_dir=Path("custom_data"),
        models_dir=Path("custom_models"),
        ocr_backend="vision_api",
        vision_api_base_url="http://127.0.0.1:1234/v1",
        vision_api_model="gemma3:12b",
        redirect_c_drive_output=False,
    )
    save_app_settings(custom, settings_file, app_root=app_root)
    loaded = load_app_settings(settings_file, app_root=app_root)
    assert loaded.ocr_backend == "vision_api"
    assert loaded.vision_api_base_url == "http://127.0.0.1:1234/v1"
    assert loaded.effective_data_dir(app_root) == app_root / "custom_data"
    assert loaded.effective_models_dir(app_root) == app_root / "custom_models"
    assert loaded.effective_redirect_c_drive(app_root) is False

    # 4. Smart C-drive rule: C-only laptop disables redirect automatically; non-C drive enables it
    auto_settings = AppSettings(redirect_c_drive_output=None)
    assert auto_settings.effective_redirect_c_drive(Path(r"C:\Users\kim\LocalBook2MD")) is False
    assert auto_settings.effective_redirect_c_drive(Path(r"D:\Tools\LocalBook2MD")) is True

    # Verify beside_source on C-only laptop stays right next to the user's PDF
    c_laptop_opts = ConversionOptions(
        output_dir_mode="beside_source",
        redirect_c_drive_output=auto_settings.effective_redirect_c_drive(Path(r"C:\Users\kim\LocalBook2MD")),
    )
    out_dir, md_path, _, _ = resolve_output_paths(Path(r"C:\Users\kim\Desktop\강의노트.pdf"), c_laptop_opts)
    assert out_dir == Path(r"C:\Users\kim\Desktop\강의노트_md")
    assert md_path == Path(r"C:\Users\kim\Desktop\강의노트_md\강의노트.md")


def test_dynamic_models_dir_propagates_to_wsl_client_and_engine(monkeypatch, tmp_path: Path):
    import io

    custom_models = tmp_path / "my_models"
    custom_models.mkdir()
    opts = ConversionOptions(models_dir=custom_models, temp_dir=tmp_path / "temp")

    popen_cmds: list[list[str]] = []

    class DummyStreams:
        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO('{"ok": true, "blocks": []}\n')
            self.stderr = io.StringIO("")

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    monkeypatch.setattr("subprocess.Popen", lambda cmd, **kw: (popen_cmds.append(list(cmd)), DummyStreams())[1])

    client = WslPaddleOcrClient(opts)
    img = tmp_path / "p.png"
    img.write_bytes(b"png")
    client.process_page(img, 1, opts)
    client.close()

    joined_client = " ".join(popen_cmds[0])
    assert "my_models/hf" in joined_client
    assert "my_models/paddlex" in joined_client
    assert "/mnt/d/AI_Tools/shared_models" not in joined_client

    popen_cmds.clear()
    mgr = WslEngineManager(opts)
    mgr.start_vllm()
    joined_engine = " ".join(popen_cmds[0])
    assert "MODELS_ROOT=" in joined_engine
    assert "my_models" in joined_engine


def test_no_hardcoded_author_paths_remain_in_python_or_launcher_sources():
    forbidden = "D:\\AI_Tools"
    targets = list((APP_ROOT / "src" / "pdf_to_md").glob("*.py")) + [
        APP_ROOT / "launch_gui.pyw",
        APP_ROOT / "scripts" / "create_shortcut.ps1",
    ]
    for path in targets:
        content = path.read_text(encoding="utf-8")
        assert forbidden not in content, f"Hardcoded path '{forbidden}' still present in {path.name}"
