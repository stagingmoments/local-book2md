from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

MIN_MAX_SIDE = 1400
MAX_MAX_SIDE = 2800
DEFAULT_MAX_SIDE = 2200
SETTINGS_FILENAME = "settings.json"

OutputDirMode = Literal["beside_source", "single_folder"]
OcrBackendKind = Literal["local_wsl", "vision_api"]


def detect_app_paths(
    frozen: bool | None = None,
    executable: Path | str | None = None,
    module_file: Path | str | None = None,
) -> tuple[Path, Path]:
    """Return (app_root, resource_root) supporting both source execution and PyInstaller frozen builds."""
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if is_frozen:
        exe_path = Path(executable or sys.executable).resolve()
        app_root = exe_path.parent
        meipass = getattr(sys, "_MEIPASS", None) if frozen is None else None
        resource_root = Path(meipass).resolve() if meipass else app_root
        return app_root, resource_root

    mod_path = Path(module_file or __file__).resolve()
    app_root = mod_path.parents[2]
    return app_root, app_root


APP_ROOT, RESOURCE_ROOT = detect_app_paths()


def resolve_resource_path(
    rel_path: Path | str,
    app_root: Path | None = None,
    resource_root: Path | None = None,
) -> Path:
    """Resolve bundled asset/script path checking app_root first, then PyInstaller resource_root."""
    rel = Path(rel_path)
    base_app = Path(app_root) if app_root is not None else APP_ROOT
    cand_app = base_app / rel
    if cand_app.exists():
        return cand_app
    base_res = Path(resource_root) if resource_root is not None else RESOURCE_ROOT
    cand_res = base_res / rel
    if cand_res.exists():
        return cand_res
    return cand_app


def is_c_drive_path(path: Path | str) -> bool:
    """Return True if path resolves onto the C: drive."""
    raw = str(path).removeprefix("\\\\?\\")
    p = Path(raw)
    try:
        p = p.resolve()
    except Exception:
        pass
    return p.drive.rstrip(":").upper() == "C"


def resolve_default_models_dir(app_root: Path | None = None) -> Path:
    """Reuse ../shared_models when already present (preserving existing setup), else default to <app_root>/models."""
    base = Path(app_root) if app_root is not None else APP_ROOT
    sibling_shared = base.parent / "shared_models"
    if sibling_shared.exists() and sibling_shared.is_dir():
        return sibling_shared
    return base / "models"


def _resolve_optional_dir(raw: str | Path | None, base_root: Path) -> Path | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    p = Path(s)
    return p if p.is_absolute() else (base_root / p)


@dataclass
class AppSettings:
    """User-configurable paths and backend preferences stored in <APP_ROOT>/settings.json."""

    data_dir: Path | None = None
    models_dir: Path | None = None
    ocr_backend: OcrBackendKind = "local_wsl"
    wsl_distro: str = "pdf-ocr-vllm"
    vllm_url: str = "http://127.0.0.1:8000/v1"
    vllm_model: str = "PaddlePaddle/PaddleOCR-VL-1.6"
    vision_api_base_url: str = "http://127.0.0.1:11434/v1"
    vision_api_model: str = "qwen2.5vl:7b"
    vision_api_key_dpapi: str = ""
    redirect_c_drive_output: bool | None = None

    def effective_data_dir(self, app_root: Path | None = None) -> Path:
        root = Path(app_root) if app_root is not None else APP_ROOT
        resolved = _resolve_optional_dir(self.data_dir, root)
        return resolved if resolved is not None else root

    def effective_models_dir(self, app_root: Path | None = None) -> Path:
        root = Path(app_root) if app_root is not None else APP_ROOT
        resolved = _resolve_optional_dir(self.models_dir, root)
        if resolved is not None:
            return resolved
        return resolve_default_models_dir(self.effective_data_dir(root))

    def effective_cache_dir(self, app_root: Path | None = None) -> Path:
        return self.effective_data_dir(app_root) / "cache"

    def effective_temp_dir(self, app_root: Path | None = None) -> Path:
        return self.effective_data_dir(app_root) / "temp"

    def effective_safe_output_root(self, app_root: Path | None = None) -> Path:
        return self.effective_data_dir(app_root) / "output_md"

    def effective_redirect_c_drive(self, app_root: Path | None = None) -> bool:
        """Redirect C: input outputs only when data_dir lives on a non-C drive (unless explicitly overridden)."""
        if self.redirect_c_drive_output is not None:
            return bool(self.redirect_c_drive_output)
        return not is_c_drive_path(self.effective_data_dir(app_root))


def load_app_settings(
    settings_path: Path | None = None,
    app_root: Path | None = None,
) -> AppSettings:
    """Load AppSettings from settings.json, falling back to portable defaults if absent or malformed."""
    root = Path(app_root) if app_root is not None else APP_ROOT
    target = Path(settings_path) if settings_path is not None else (root / SETTINGS_FILENAME)
    if not target.exists():
        return AppSettings()
    try:
        raw: dict[str, Any] = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return AppSettings()
    except Exception:
        return AppSettings()

    backend_val = raw.get("ocr_backend", "local_wsl")
    ocr_backend: OcrBackendKind = "vision_api" if backend_val == "vision_api" else "local_wsl"
    redir_raw = raw.get("redirect_c_drive_output", None)
    redir_val = bool(redir_raw) if isinstance(redir_raw, bool) else None

    return AppSettings(
        data_dir=_resolve_optional_dir(raw.get("data_dir"), root),
        models_dir=_resolve_optional_dir(raw.get("models_dir"), root),
        ocr_backend=ocr_backend,
        wsl_distro=str(raw.get("wsl_distro") or "pdf-ocr-vllm"),
        vllm_url=str(raw.get("vllm_url") or "http://127.0.0.1:8000/v1"),
        vllm_model=str(raw.get("vllm_model") or "PaddlePaddle/PaddleOCR-VL-1.6"),
        vision_api_base_url=str(raw.get("vision_api_base_url") or "http://127.0.0.1:11434/v1"),
        vision_api_model=str(raw.get("vision_api_model") or "qwen2.5vl:7b"),
        vision_api_key_dpapi=str(raw.get("vision_api_key_dpapi") or ""),
        redirect_c_drive_output=redir_val,
    )


def save_app_settings(
    settings: AppSettings,
    settings_path: Path | None = None,
    app_root: Path | None = None,
) -> Path:
    """Atomically write AppSettings to settings.json."""
    root = Path(app_root) if app_root is not None else APP_ROOT
    target = Path(settings_path) if settings_path is not None else (root / SETTINGS_FILENAME)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "data_dir": str(settings.data_dir) if settings.data_dir is not None else None,
        "models_dir": str(settings.models_dir) if settings.models_dir is not None else None,
        "ocr_backend": settings.ocr_backend,
        "wsl_distro": settings.wsl_distro,
        "vllm_url": settings.vllm_url,
        "vllm_model": settings.vllm_model,
        "vision_api_base_url": settings.vision_api_base_url,
        "vision_api_model": settings.vision_api_model,
        "vision_api_key_dpapi": settings.vision_api_key_dpapi,
        "redirect_c_drive_output": settings.redirect_c_drive_output,
    }
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
    return target


_BOOT_SETTINGS = load_app_settings()
SHARED_MODELS_ROOT = _BOOT_SETTINGS.effective_models_dir(APP_ROOT)
DEFAULT_CACHE_DIR = _BOOT_SETTINGS.effective_cache_dir(APP_ROOT)
DEFAULT_TEMP_DIR = _BOOT_SETTINGS.effective_temp_dir(APP_ROOT)
DEFAULT_SAFE_OUTPUT_ROOT = _BOOT_SETTINGS.effective_safe_output_root(APP_ROOT)


def enforce_non_c_env(
    cache_dir: Path | None = None,
    temp_dir: Path | None = None,
    models_dir: Path | None = None,
) -> None:
    """Isolate process TEMP/TMP and ML/uv cache environment variables into configured app directories."""
    settings = load_app_settings()
    eff_cache = Path(cache_dir) if cache_dir is not None else settings.effective_cache_dir(APP_ROOT)
    eff_temp = Path(temp_dir) if temp_dir is not None else settings.effective_temp_dir(APP_ROOT)
    eff_models = Path(models_dir) if models_dir is not None else settings.effective_models_dir(APP_ROOT)

    eff_cache.mkdir(parents=True, exist_ok=True)
    eff_temp.mkdir(parents=True, exist_ok=True)
    (eff_cache / "uv_win").mkdir(parents=True, exist_ok=True)
    (eff_cache / "uv_python").mkdir(parents=True, exist_ok=True)

    os.environ["TEMP"] = str(eff_temp)
    os.environ["TMP"] = str(eff_temp)
    os.environ["TMPDIR"] = str(eff_temp)
    os.environ["UV_CACHE_DIR"] = str(eff_cache / "uv_win")
    os.environ["UV_PYTHON_INSTALL_DIR"] = str(eff_cache / "uv_python")
    os.environ["HF_HOME"] = str(eff_models / "hf")
    os.environ["PADDLE_PDX_CACHE_HOME"] = str(eff_models / "paddlex")
    os.environ["TORCH_HOME"] = str(eff_models / "torch")
    tempfile.tempdir = str(eff_temp)


def clamp_max_side(value: int) -> int:
    """Clamp image long-side resolution to the safe VRAM/quality range."""
    return max(MIN_MAX_SIDE, min(MAX_MAX_SIDE, int(value)))


def sanitize_stem(name: str, max_len: int = 80) -> str:
    """Sanitize a stem for folder/file names while preserving Korean, stripping trailing dots, and capping length."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    if not cleaned:
        return "document"
    if max_len > 16 and len(cleaned) > max_len:
        digest = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:8]
        head = cleaned[: max_len - 9].rstrip(" ._-")
        return f"{head or 'doc'}_{digest}"
    return cleaned


def safe_asset_prefix(name: str) -> str:
    """Create a URL-safe prefix for Markdown image filenames (no spaces, parens, or URL specials)."""
    base = sanitize_stem(name)
    safe = re.sub(r"[\s()\[\]{}%#?&'\"`+,;=!@$^~]+", "_", base)
    safe = re.sub(r"_+", "_", safe).strip("_.")
    return safe or "doc"


def win_to_wsl_path(path: Path | str) -> str:
    """Convert a Windows local drive path (including \\\\?\\ extended paths) to WSL /mnt/<drive>/..."""
    raw_str = str(path)
    if raw_str.startswith("\\\\?\\UNC\\") or (raw_str.startswith("\\\\") and not raw_str.startswith("\\\\?\\")):
        raise ValueError(f"UNC network paths are not supported for WSL direct mount: {path}")
    cleaned = raw_str.removeprefix("\\\\?\\")
    p = Path(cleaned).resolve()
    cleaned_resolved = str(p).removeprefix("\\\\?\\")
    p_clean = Path(cleaned_resolved)
    drive = p_clean.drive.rstrip(":").lower()
    if not drive:
        return p_clean.as_posix()
    rest = p_clean.as_posix().split(":", 1)[1].lstrip("/")
    return f"/mnt/{drive}/{rest}"


@dataclass
class ConversionOptions:
    """Configuration options controlling OCR, preprocessing, and markdown output."""

    use_doc_unwarping: bool = False
    auto_split_spreads: bool = True
    force_ocr: bool = False
    right_to_left: bool = False
    max_side: int = DEFAULT_MAX_SIDE
    min_digital_chars: int = 20
    include_page_dividers: bool = False
    include_frontmatter: bool = True
    output_dir_mode: OutputDirMode = "beside_source"
    output_dir: Path | None = None
    redirect_c_drive_output: bool = field(
        default_factory=lambda: load_app_settings().effective_redirect_c_drive(APP_ROOT)
    )
    page_range: tuple[int, int] | None = None
    min_image_px: int = 80
    vl_rec_max_concurrency: int = 6
    vllm_gpu_memory_utilization: float | None = None
    vllm_max_num_batched_tokens: int | None = None
    auto_tune_vram: bool = True
    page_timeout_s: float = 180.0
    ocr_backend: OcrBackendKind = field(default_factory=lambda: load_app_settings().ocr_backend)
    vllm_url: str = field(default_factory=lambda: load_app_settings().vllm_url)
    vllm_model: str = field(default_factory=lambda: load_app_settings().vllm_model)
    vision_api_base_url: str = field(default_factory=lambda: load_app_settings().vision_api_base_url)
    vision_api_model: str = field(default_factory=lambda: load_app_settings().vision_api_model)
    vision_api_key: str = ""
    wsl_distro: str = field(default_factory=lambda: load_app_settings().wsl_distro)
    models_dir: Path = field(default_factory=lambda: load_app_settings().effective_models_dir(APP_ROOT))
    cache_dir: Path = field(default_factory=lambda: load_app_settings().effective_cache_dir(APP_ROOT))
    temp_dir: Path = field(default_factory=lambda: load_app_settings().effective_temp_dir(APP_ROOT))
    safe_output_root: Path = field(
        default_factory=lambda: load_app_settings().effective_safe_output_root(APP_ROOT)
    )
    auto_shutdown_engine: bool = True


_SOURCES_INDEX_NAME = ".sources.json"


def _load_sources_index(out_dir: Path) -> dict[str, str]:
    idx_path = out_dir / _SOURCES_INDEX_NAME
    if not idx_path.exists():
        return {}
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def record_single_folder_source(out_dir: Path, md_filename: str, source_path: Path) -> None:
    """Remember which source_path owns md_filename in single_folder mode so re-runs overwrite safely."""
    out_dir.mkdir(parents=True, exist_ok=True)
    idx_path = out_dir / _SOURCES_INDEX_NAME
    mapping = _load_sources_index(out_dir)
    mapping[md_filename] = str(source_path.resolve())
    tmp = idx_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(idx_path)


def resolve_output_paths(
    source_path: Path,
    options: ConversionOptions,
    reserved_names: set[str] | None = None,
) -> tuple[Path, Path, Path, str]:
    """Return (out_dir, md_path, images_dir, image_prefix), avoiding collisions in single_folder mode."""
    stem = sanitize_stem(source_path.name if source_path.is_dir() else source_path.stem)

    if options.output_dir_mode == "single_folder":
        if options.output_dir is None:
            raise ValueError("output_dir must be set when output_dir_mode='single_folder'")
        out_dir = Path(options.output_dir)
        if options.redirect_c_drive_output and is_c_drive_path(out_dir):
            out_dir = Path(options.safe_output_root)

        src_resolved = str(source_path.resolve())
        sources_map = _load_sources_index(out_dir)
        chosen_stem = stem
        suffix_num = 1
        while True:
            candidate_name = f"{chosen_stem}.md"
            candidate_path = out_dir / candidate_name
            in_batch_conflict = reserved_names is not None and candidate_name in reserved_names
            owner = sources_map.get(candidate_name)
            disk_conflict = candidate_path.exists() and (owner != src_resolved)
            if not in_batch_conflict and not disk_conflict:
                break
            suffix_num += 1
            chosen_stem = f"{stem} ({suffix_num})"

        if reserved_names is not None:
            reserved_names.add(f"{chosen_stem}.md")
        md_path = out_dir / f"{chosen_stem}.md"
        images_dir = out_dir / "images"
        image_prefix = f"{safe_asset_prefix(chosen_stem)}_"
    else:
        out_dir = source_path.parent / f"{stem}_md"
        if options.redirect_c_drive_output and is_c_drive_path(out_dir):
            out_dir = Path(options.safe_output_root) / f"{stem}_md"
        md_path = out_dir / f"{stem}.md"
        images_dir = out_dir / "images"
        image_prefix = ""
    return out_dir, md_path, images_dir, image_prefix
