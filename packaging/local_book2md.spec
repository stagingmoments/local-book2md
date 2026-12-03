# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir build specification for LocalBook2MD portable Windows distribution."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_dynamic_libs

REPO_ROOT = Path(SPECPATH).resolve().parent

datas = [
    (str(REPO_ROOT / "assets" / "app_icon.ico"), "assets"),
    (str(REPO_ROOT / "assets" / "check_white.svg"), "assets"),
    (str(REPO_ROOT / "scripts" / "wsl" / "run_vllm_fg.sh"), "scripts/wsl"),
    (str(REPO_ROOT / "scripts" / "wsl" / "stop_vllm.sh"), "scripts/wsl"),
    (str(REPO_ROOT / "scripts" / "wsl" / "provision_distro.sh"), "scripts/wsl"),
    (str(REPO_ROOT / "src" / "pdf_to_md" / "wsl_worker.py"), "scripts/wsl"),
    (str(REPO_ROOT / "scripts" / "setup_engine.ps1"), "scripts"),
    (str(REPO_ROOT / "scripts" / "create_shortcut.ps1"), "scripts"),
    (str(REPO_ROOT / "README.md"), "."),
]

binaries = collect_dynamic_libs("pypdfium2_raw")

hiddenimports = [
    "pdf_to_md",
    "pdf_to_md.cli",
    "pdf_to_md.config",
    "pdf_to_md.checkpoint",
    "pdf_to_md.doctor",
    "pdf_to_md.engine_installer",
    "pdf_to_md.gpu_monitor",
    "pdf_to_md.gui",
    "pdf_to_md.input_router",
    "pdf_to_md.ocr_client",
    "pdf_to_md.pipeline",
    "pdf_to_md.postprocess",
    "pdf_to_md.power_guard",
    "pdf_to_md.preprocess",
    "pdf_to_md.secret_store",
    "pdf_to_md.self_test",
    "pdf_to_md.vision_api_backend",
    "pdf_to_md.wsl_engine",
]

excludes = [
    "tkinter",
    "pytest",
    "matplotlib",
    "scipy",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.QtMultimedia",
    "PySide6.QtQml",
    "PySide6.QtQuick",
]

a = Analysis(
    [str(REPO_ROOT / "launch_gui.pyw")],
    pathex=[str(REPO_ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

# Never bundle foreign icu*.dll picked up from unrelated PATH apps; Qt6Core uses Windows System32 icuuc.dll.
a.binaries = [
    b for b in a.binaries if not Path(b[0]).name.lower().startswith(("icuuc", "icudt", "icuin"))
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LocalBook2MD",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(REPO_ROOT / "assets" / "app_icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="LocalBook2MD",
)
