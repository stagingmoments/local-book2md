from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from pdf_to_md.config import ConversionOptions
from pdf_to_md.postprocess import PageRenderResult
from pdf_to_md.preprocess import collect_image_folder

IMAGE_REF_RE = re.compile(r"(?:\./)?images/([^\s)\"'>]+)")


def compute_job_fingerprint(
    source_path: Path,
    options: ConversionOptions,
    image_prefix: str = "",
) -> str:
    """Create a deterministic cache key reflecting source content, image folder state, and options."""
    resolved = source_path.resolve()
    if source_path.exists() and source_path.is_dir():
        imgs = collect_image_folder(source_path)
        folder_sig = [
            (p.name, p.stat().st_size, p.stat().st_mtime_ns)
            for p in imgs
        ]
        size_or_sig: Any = folder_sig
        mtime_ns = len(imgs)
    elif source_path.exists():
        st = source_path.stat()
        size_or_sig = st.st_size
        mtime_ns = st.st_mtime_ns
    else:
        size_or_sig = 0
        mtime_ns = 0

    payload = {
        "path": str(resolved),
        "sig": size_or_sig,
        "mtime_ns": mtime_ns,
        "image_prefix": image_prefix,
        "max_side": options.max_side,
        "use_doc_unwarping": options.use_doc_unwarping,
        "min_digital_chars": options.min_digital_chars,
        "min_image_px": options.min_image_px,
    }
    # Only include new edge-case options when non-default so existing checkpoint caches stay 100% valid
    if not options.auto_split_spreads:
        payload["auto_split_spreads"] = False
    if options.force_ocr:
        payload["force_ocr"] = True
    if options.right_to_left:
        payload["right_to_left"] = True
    if options.ocr_backend != "local_wsl":
        payload["ocr_backend"] = options.ocr_backend
        payload["vision_api_model"] = options.vision_api_model
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def extract_referenced_images(markdown: str) -> list[str]:
    """Return image filenames referenced under ./images/ or images/ in a markdown snippet."""
    return IMAGE_REF_RE.findall(markdown or "")


class JobCheckpoint:
    """Stores per-page conversion results on D: and verifies referenced images exist on resume."""

    def __init__(self, cache_root: Path, fingerprint: str) -> None:
        self.job_dir = Path(cache_root) / "jobs" / fingerprint
        self.job_dir.mkdir(parents=True, exist_ok=True)

    def _page_file(self, page_number: int) -> Path:
        return self.job_dir / f"page_{page_number:04d}.json"

    def load_page(
        self,
        page_number: int,
        images_dir: Path | None = None,
    ) -> list[PageRenderResult] | None:
        p = self._page_file(page_number)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("error"):
                return None
            if "sub_results" in data:
                results = [
                    PageRenderResult(
                        pdf_page=int(item["pdf_page"]),
                        book_page=item.get("book_page"),
                        markdown=item.get("markdown", ""),
                        error=None,
                        sub_page=item.get("sub_page"),
                    )
                    for item in data["sub_results"]
                ]
            else:
                results = [
                    PageRenderResult(
                        pdf_page=int(data["pdf_page"]),
                        book_page=data.get("book_page"),
                        markdown=data.get("markdown", ""),
                        error=None,
                    )
                ]

            if images_dir is not None:
                for res in results:
                    for img_name in extract_referenced_images(res.markdown):
                        if not (images_dir / img_name).exists():
                            return None
            return results
        except Exception:
            return None

    def save_page(self, page_number: int, results: list[PageRenderResult]) -> None:
        if not results or any(r.error for r in results):
            return
        target = self._page_file(page_number)
        tmp = target.with_suffix(".tmp")
        payload = {
            "pdf_page": page_number,
            "sub_results": [
                {
                    "pdf_page": r.pdf_page,
                    "book_page": r.book_page,
                    "markdown": r.markdown,
                    "sub_page": r.sub_page,
                }
                for r in results
            ],
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)


def clear_failed_records_for_source(jsonl_path: Path, source_file: str) -> None:
    """Remove prior failure entries for source_file before a fresh/retry run; delete file if empty."""
    if not jsonl_path.exists():
        return
    try:
        kept: list[str] = []
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("source_file") != source_file:
                kept.append(line)
        if kept:
            jsonl_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
        else:
            jsonl_path.unlink(missing_ok=True)
    except Exception:
        jsonl_path.unlink(missing_ok=True)


def append_failed_page(jsonl_path: Path, record: dict[str, Any]) -> None:
    """Append a structured failure record to failed_pages.jsonl without interrupting batch flow."""
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        **record,
    }
    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                    elif entry.is_dir(follow_symlinks=False):
                        total += _dir_size_bytes(Path(entry.path))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def format_bytes_human(num_bytes: int) -> str:
    """Format byte count into a short Korean-friendly size string (0 MB / KB / MB / GB)."""
    if num_bytes <= 0:
        return "0 MB"
    if num_bytes < 1024 * 1024:
        return f"{max(1, round(num_bytes / 1024))} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 ** 2):.1f} MB"
    return f"{num_bytes / (1024 ** 3):.2f} GB"


def get_jobs_cache_stats(cache_root: Path) -> tuple[int, int]:
    """Return (job_folder_count, total_bytes) under cache_root/jobs."""
    jobs_root = Path(cache_root) / "jobs"
    if not jobs_root.exists():
        return 0, 0
    job_dirs = [d for d in jobs_root.iterdir() if d.is_dir()]
    total_bytes = sum(_dir_size_bytes(d) for d in job_dirs)
    return len(job_dirs), total_bytes


def clear_jobs_cache(cache_root: Path, older_than_days: int | None = None) -> tuple[int, int]:
    """Delete all or expired job cache folders and return (removed_jobs, freed_bytes)."""
    jobs_root = Path(cache_root) / "jobs"
    if not jobs_root.exists():
        return 0, 0
    cutoff_ts: float | None = None
    if older_than_days is not None:
        cutoff_ts = time.time() - (max(0, older_than_days) * 86400)

    removed = 0
    freed = 0
    for d in list(jobs_root.iterdir()):
        if not d.is_dir():
            continue
        try:
            if cutoff_ts is not None:
                latest_mtime = d.stat().st_mtime
                for f in d.iterdir():
                    try:
                        latest_mtime = max(latest_mtime, f.stat().st_mtime)
                    except OSError:
                        pass
                if latest_mtime > cutoff_ts:
                    continue
            sz = _dir_size_bytes(d)
            shutil.rmtree(d)
            removed += 1
            freed += sz
        except OSError:
            pass
    return removed, freed


def cleanup_stale_temp_artifacts(
    temp_root: Path,
    max_log_bytes: int = 5 * 1024 * 1024,
    min_age_seconds: float = 0.0,
) -> tuple[int, int]:
    """Clean orphaned temp/job_* & docx_media_* folders and trim oversized vllm_daemon.log without touching cache/jobs."""
    root = Path(temp_root)
    if not root.exists():
        return 0, 0

    now = time.time()
    removed_dirs = 0
    freed_bytes = 0

    for entry in list(root.iterdir()):
        if not entry.is_dir():
            continue
        if not (entry.name.startswith("job_") or entry.name.startswith("docx_media_")):
            continue
        try:
            if min_age_seconds > 0 and (now - entry.stat().st_mtime) < min_age_seconds:
                continue
            sz = _dir_size_bytes(entry)
            shutil.rmtree(entry)
            removed_dirs += 1
            freed_bytes += sz
        except OSError:
            pass

    daemon_log = root / "vllm_daemon.log"
    if daemon_log.is_file():
        try:
            sz = daemon_log.stat().st_size
            if sz > max_log_bytes and (min_age_seconds <= 0 or (now - daemon_log.stat().st_mtime) >= min_age_seconds):
                tail_bytes = b""
                with daemon_log.open("rb") as fh:
                    fh.seek(max(0, sz - 65536))
                    tail_bytes = fh.read()
                daemon_log.write_bytes(tail_bytes)
                freed_bytes += max(0, sz - len(tail_bytes))
        except OSError:
            pass

    return removed_dirs, freed_bytes
