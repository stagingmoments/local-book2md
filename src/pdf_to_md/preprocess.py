from __future__ import annotations

import re
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


def natural_sort_key(path: Path | str) -> list[object]:
    """Return a natural-sort key splitting digits so page_2 sorts before page_10."""
    name = Path(path).name
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def collect_image_folder(folder: Path) -> list[Path]:
    """Collect image files from a folder in natural sort order."""
    items = [
        p
        for p in Path(folder).iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    ]
    return sorted(items, key=natural_sort_key)


def normalize_exif(img: Image.Image) -> Image.Image:
    """Apply EXIF orientation tags and return an RGB/L image."""
    transposed = ImageOps.exif_transpose(img)
    return transposed.convert("RGB") if transposed.mode not in ("RGB", "L") else transposed


def is_double_spread(img: Image.Image, ratio_threshold: float = 1.1) -> bool:
    """Determine if a page image is a two-page landscape spread."""
    w, h = img.size
    return h > 0 and (w > h * ratio_threshold)


def find_gutter_x(img: Image.Image) -> int:
    """Find the vertical split column with lowest ink density inside the 45%-55% central band."""
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    h, w = gray.shape
    x0 = max(0, int(w * 0.45))
    x1 = min(w, int(w * 0.55))
    if x1 <= x0:
        return w // 2

    y0 = int(h * 0.05)
    y1 = max(y0 + 1, int(h * 0.95))
    band = gray[y0:y1, x0:x1]

    ink = (band < 160).mean(axis=0)
    grad = np.abs(np.diff(band, axis=1, prepend=band[:, :1])).mean(axis=0) / 255.0
    score = ink * 3.0 + grad

    radius = max(15, int(w * 0.025))
    tri = np.concatenate([np.arange(1, radius + 2), np.arange(radius, 0, -1)]).astype(np.float32)
    tri /= tri.sum()
    smooth = np.convolve(score, tri, mode="same")
    center_offset = np.abs(np.arange(x1 - x0) - (x1 - x0) / 2.0) / max(1, (x1 - x0))
    return x0 + int(np.argmin(smooth + 0.002 * center_offset))


def split_spread(
    img: Image.Image,
    ratio_threshold: float = 1.1,
    overlap_ratio: float = 0.005,
    min_overlap_px: int = 12,
    right_to_left: bool = False,
) -> list[Image.Image]:
    """Split a landscape double-page spread into [left, right] (or [right, left] if RTL), or [img] for single pages."""
    if not is_double_spread(img, ratio_threshold=ratio_threshold):
        return [img]

    w, h = img.size
    gx = find_gutter_x(img)
    overlap = max(min_overlap_px, int(w * overlap_ratio))
    left = img.crop((0, 0, min(w, gx + overlap), h))
    right = img.crop((max(0, gx - overlap), 0, w, h))
    return [right, left] if right_to_left else [left, right]


def resize_long_side(img: Image.Image, max_side: int = 2200) -> Image.Image:
    """Downscale image so its longest side is at most max_side using LANCZOS (never upscales)."""
    w, h = img.size
    long_side = max(w, h)
    if long_side <= 0 or long_side <= max_side:
        return img
    scale = max_side / float(long_side)
    new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
    return img.resize(new_size, Image.Resampling.LANCZOS)


def is_blank_page(
    img: Image.Image,
    std_threshold: float = 3.0,
    dark_ratio_threshold: float = 0.001,
) -> bool:
    """Detect blank or uniform paper-only pages so empty scans can be skipped."""
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    h, w = gray.shape
    my, mx = max(1, int(h * 0.03)), max(1, int(w * 0.03))
    inner = gray[my : max(my + 1, h - my), mx : max(mx + 1, w - mx)]
    std = float(inner.std())
    dark_ratio = float((inner < 180).mean())
    return std < std_threshold and dark_ratio < dark_ratio_threshold


def preprocess_page_image(
    img: Image.Image,
    max_side: int = 2200,
    ratio_threshold: float = 1.1,
    auto_split_spreads: bool = True,
    right_to_left: bool = False,
) -> list[tuple[str | None, Image.Image]]:
    """Normalize EXIF, optionally split spreads (LTR/RTL), drop blank halves, and downscale."""
    normalized = normalize_exif(img)
    if auto_split_spreads:
        halves = split_spread(
            normalized,
            ratio_threshold=ratio_threshold,
            right_to_left=right_to_left,
        )
    else:
        halves = [normalized]
    is_spread = len(halves) == 2
    side_labels = ("R", "L") if right_to_left else ("L", "R")
    output: list[tuple[str | None, Image.Image]] = []
    for idx, half in enumerate(halves):
        if is_blank_page(half):
            continue
        side_tag = side_labels[idx] if is_spread else None
        output.append((side_tag, resize_long_side(half, max_side=max_side)))
    return output
