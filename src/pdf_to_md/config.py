from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

APP_ROOT = Path(r"D:\AI_Tools\pdf_to_markdown_app")
SHARED_MODELS_ROOT = Path(r"D:\AI_Tools\shared_models")
DEFAULT_CACHE_DIR = APP_ROOT / "cache"
DEFAULT_TEMP_DIR = APP_ROOT / "temp"
DEFAULT_SAFE_OUTPUT_ROOT = APP_ROOT / "output_md"

MIN_MAX_SIDE = 1400
MAX_MAX_SIDE = 2800
DEFAULT_MAX_SIDE = 2200

OutputDirMode = Literal["beside_source", "single_folder"]


def enforce_non_c_env(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    temp_dir: Path = DEFAULT_TEMP_DIR,
) -> None:
    """Force process TEMP/TMP and ML/uv cache environment variables onto D: drive."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    temp_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "uv_win").mkdir(parents=True, exist_ok=True)
    (cache_dir / "uv_python").mkdir(parents=True, exist_ok=True)

    os.environ["TEMP"] = str(temp_dir)
    os.environ["TMP"] = str(temp_dir)
    os.environ["TMPDIR"] = str(temp_dir)
    os.environ["UV_CACHE_DIR"] = str(cache_dir / "uv_win")
    os.environ["UV_PYTHON_INSTALL_DIR"] = str(cache_dir / "uv_python")
    os.environ["HF_HOME"] = str(SHARED_MODELS_ROOT / "hf")
    os.environ["PADDLE_PDX_CACHE_HOME"] = str(SHARED_MODELS_ROOT / "paddlex")
    os.environ["TORCH_HOME"] = str(SHARED_MODELS_ROOT / "torch")
    tempfile.tempdir = str(temp_dir)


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


def is_c_drive_path(path: Path | str) -> bool:
    """Return True if path resolves onto the C: drive."""
    raw = str(path).removeprefix("\\\\?\\")
    p = Path(raw)
    try:
        p = p.resolve()
    except Exception:
        pass
    return p.drive.rstrip(":").upper() == "C"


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
    redirect_c_drive_output: bool = True
    page_range: tuple[int, int] | None = None
    min_image_px: int = 80
    vl_rec_max_concurrency: int = 6
    page_timeout_s: float = 180.0
    vllm_url: str = "http://127.0.0.1:8000/v1"
    vllm_model: str = "PaddlePaddle/PaddleOCR-VL-1.6"
    wsl_distro: str = "pdf-ocr-vllm"
    cache_dir: Path = field(default_factory=lambda: DEFAULT_CACHE_DIR)
    temp_dir: Path = field(default_factory=lambda: DEFAULT_TEMP_DIR)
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
            out_dir = DEFAULT_SAFE_OUTPUT_ROOT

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
            out_dir = DEFAULT_SAFE_OUTPUT_ROOT / f"{stem}_md"
        md_path = out_dir / f"{stem}.md"
        images_dir = out_dir / "images"
        image_prefix = ""
    return out_dir, md_path, images_dir, image_prefix
