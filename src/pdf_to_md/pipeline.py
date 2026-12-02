from __future__ import annotations

import inspect
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

import pypdfium2 as pdfium
from PIL import Image

from pdf_to_md.checkpoint import (
    JobCheckpoint,
    append_failed_page,
    clear_failed_records_for_source,
    compute_job_fingerprint,
)
from pdf_to_md.config import (
    ConversionOptions,
    is_c_drive_path,
    record_single_folder_source,
    resolve_output_paths,
    safe_asset_prefix,
    sanitize_stem,
)
from pdf_to_md.input_router import (
    PageTask,
    classify_pdf_pages,
    convert_docx,
    prepare_image_folder_tasks,
    render_pdf_page,
)
from pdf_to_md.ocr_client import WslPaddleOcrClient
from pdf_to_md.postprocess import (
    PageRenderResult,
    assemble_document,
    blocks_to_page_result,
    clean_digital_pages,
)
from pdf_to_md.power_guard import SystemSleepGuard
from pdf_to_md.preprocess import preprocess_page_image
from pdf_to_md.wsl_engine import WslEngineManager

ProgressCallback = Callable[[str, dict[str, Any]], None]


class OcrBackend(Protocol):
    def process_page(self, image_path: Path, page_number: int, options: ConversionOptions) -> dict[str, Any]:
        ...


@dataclass
class JobSummary:
    """Execution summary for one input file or image folder."""

    source_path: Path
    output_md: Path | None = None
    total_pages: int = 0
    processed_pages: int = 0
    failed_pages: list[int] = field(default_factory=list)
    elapsed_s: float = 0.0
    error: str | None = None
    cancelled: bool = False
    redirected_from_c: bool = False


def _extract_preview_line(results: list[PageRenderResult], max_len: int = 44) -> str:
    """Extract a concise human-readable preview snippet from processed page results."""
    has_code = False
    has_image = False
    for res in results:
        for raw_line in (res.markdown or "").splitlines():
            s = raw_line.strip()
            if not s or s == "---" or s.startswith(("<!--", "</", "<table", "<tbody", "<tr")):
                continue
            if s.startswith("```"):
                has_code = True
                continue
            if s.startswith("!["):
                has_image = True
                continue
            clean = s.lstrip("#>*+-| ").rstrip("*_` ")
            clean = " ".join(clean.split())
            if not clean:
                continue
            if len(clean) > max_len:
                return clean[: max_len - 1].rstrip() + "…"
            return clean
    if has_code:
        return "(코드 블록)"
    if has_image:
        return "(그림 / 도표)"
    return "(빈 페이지)"


def _call_backend_process_page(
    backend: OcrBackend,
    image_path: Path,
    page_number: int,
    options: ConversionOptions,
    cancel_event: threading.Event | None,
) -> dict[str, Any]:
    sig = inspect.signature(backend.process_page)
    if "cancel_event" in sig.parameters:
        return backend.process_page(image_path, page_number, options, cancel_event=cancel_event)  # type: ignore[call-arg]
    return backend.process_page(image_path, page_number, options)


class ConversionJobRunner:
    """Coordinates routing, preprocessing, checkpointing, OCR, assembly, and batch error isolation."""

    def __init__(
        self,
        ocr_backend: OcrBackend | None = None,
        engine_manager: WslEngineManager | None = None,
    ) -> None:
        self._injected_backend = ocr_backend
        self._injected_engine = engine_manager

    def _emit(self, cb: ProgressCallback | None, event: str, **payload: Any) -> None:
        if cb is not None:
            cb(event, payload)

    def _process_scan_task(
        self,
        task: PageTask,
        pdf_doc: pdfium.PdfDocument | None,
        source_path: Path,
        options: ConversionOptions,
        backend: OcrBackend,
        images_dir: Path,
        image_prefix: str,
        job_temp_dir: Path,
        cancel_event: threading.Event | None,
    ) -> list[PageRenderResult]:
        if task.image_path is not None:
            raw_img_path = task.image_path
        else:
            raw_img_path = render_pdf_page(
                pdf_doc if pdf_doc is not None else source_path,
                task.page_number,
                job_temp_dir / f"raw_p{task.page_number:04d}.png",
                target_height_px=max(2600, options.max_side),
            )

        with Image.open(raw_img_path) as im:
            processed_halves = preprocess_page_image(
                im,
                max_side=options.max_side,
                auto_split_spreads=options.auto_split_spreads,
                right_to_left=options.right_to_left,
            )

        if not processed_halves:
            return [PageRenderResult(pdf_page=task.page_number, book_page=None, markdown="")]

        sub_results: list[PageRenderResult] = []
        base_prefix = f"{safe_asset_prefix(image_prefix)}_" if image_prefix else ""
        for sub_idx, (side_tag, half_img) in enumerate(processed_halves, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("OCR cancelled by user")

            pre_path = job_temp_dir / f"pre_p{task.page_number:04d}_{sub_idx}.png"
            pre_path.parent.mkdir(parents=True, exist_ok=True)
            half_img.save(pre_path)

            ocr_resp = _call_backend_process_page(backend, pre_path, task.page_number, options, cancel_event)
            blocks = ocr_resp.get("blocks", [])
            sub_prefix = f"{base_prefix}s{sub_idx}"
            sub_res = blocks_to_page_result(
                blocks=blocks,
                pdf_page=task.page_number,
                source_image_path=pre_path,
                images_dir=images_dir,
                image_prefix=sub_prefix,
                min_image_px=options.min_image_px,
                sub_page=side_tag,
            )
            sub_results.append(sub_res)

        return sub_results

    def _convert_single(
        self,
        source_path: Path,
        opts: ConversionOptions,
        progress_cb: ProgressCallback | None,
        ensure_gpu_backend: Callable[[], OcrBackend],
        cancel_event: threading.Event | None = None,
        recover_gpu_backend: Callable[[], OcrBackend | None] | None = None,
        reserved_names: set[str] | None = None,
    ) -> JobSummary:
        t0 = time.perf_counter()
        would_be_c = (
            is_c_drive_path(opts.output_dir)
            if (opts.output_dir_mode == "single_folder" and opts.output_dir is not None)
            else is_c_drive_path(source_path)
        )
        redirected = bool(opts.redirect_c_drive_output and would_be_c)
        out_dir, md_path, images_dir, image_prefix = resolve_output_paths(
            source_path, opts, reserved_names=reserved_names
        )
        failed_log = out_dir / "failed_pages.jsonl"
        clear_failed_records_for_source(failed_log, str(source_path))

        if redirected:
            self._emit(progress_cb, "c_drive_redirect", source=str(source_path), out_dir=str(out_dir))

        try:
            if not source_path.exists():
                raise FileNotFoundError(f"Input path does not exist: {source_path}")

            if source_path.is_file() and source_path.suffix.lower() == ".docx":
                self._emit(progress_cb, "file_start", source=str(source_path), total_pages=1)
                written = convert_docx(
                    source_path,
                    out_dir,
                    opts,
                    md_filename=md_path.name,
                    image_prefix=image_prefix,
                )
                if opts.output_dir_mode == "single_folder":
                    record_single_folder_source(out_dir, written.name, source_path)
                self._emit(progress_cb, "page_done", page=1, total_pages=1)
                return JobSummary(
                    source_path=source_path,
                    output_md=written,
                    total_pages=1,
                    processed_pages=1,
                    elapsed_s=round(time.perf_counter() - t0, 2),
                    redirected_from_c=redirected,
                )

            is_pdf = source_path.is_file() and source_path.suffix.lower() == ".pdf"
            if source_path.is_dir():
                tasks = prepare_image_folder_tasks(source_path, page_range=opts.page_range)
                if not tasks:
                    raise ValueError(f"No supported image files found in folder: {source_path}")
                title = sanitize_stem(source_path.name)
            elif is_pdf:
                tasks = classify_pdf_pages(
                    source_path,
                    min_digital_chars=opts.min_digital_chars,
                    page_range=opts.page_range,
                    force_ocr=opts.force_ocr,
                )
                title = sanitize_stem(source_path.stem)
            else:
                raise ValueError(f"Unsupported input type: {source_path}")

            total_pages = len(tasks)
            self._emit(progress_cb, "file_start", source=str(source_path), total_pages=total_pages)

            digital_cleaned_map: dict[int, PageRenderResult] = {}
            digital_raw = [(t.page_number, t.text) for t in tasks if t.kind == "digital"]
            if digital_raw:
                for dr in clean_digital_pages(digital_raw):
                    digital_cleaned_map[dr.pdf_page] = dr

            fingerprint = compute_job_fingerprint(source_path, opts, image_prefix=image_prefix)
            checkpoint = JobCheckpoint(opts.cache_dir, fingerprint)
            job_temp_dir = Path(opts.temp_dir) / f"job_{fingerprint}"
            job_temp_dir.mkdir(parents=True, exist_ok=True)

            page_results: list[PageRenderResult] = []
            failed_pages: list[int] = []
            processed = 0
            was_cancelled = False

            pdf_doc: pdfium.PdfDocument | None = None
            if is_pdf and any(t.kind == "scan" for t in tasks):
                pdf_doc = pdfium.PdfDocument(str(source_path))

            try:
                for idx, task in enumerate(tasks, start=1):
                    if cancel_event is not None and cancel_event.is_set():
                        was_cancelled = True
                        break

                    cached = checkpoint.load_page(task.page_number, images_dir=images_dir)
                    if cached is not None:
                        page_results.extend(cached)
                        processed += 1
                        self._emit(
                            progress_cb,
                            "page_done",
                            page=idx,
                            total_pages=total_pages,
                            cached=True,
                            preview=_extract_preview_line(cached),
                        )
                        continue

                    try:
                        page_t0 = time.perf_counter()
                        if task.kind == "digital":
                            sub_results = [digital_cleaned_map[task.page_number]]
                        else:
                            backend = ensure_gpu_backend()
                            self._emit(
                                progress_cb,
                                "status_update",
                                phase="ocr",
                                page=idx,
                                total_pages=total_pages,
                                message=f"{idx} / {total_pages}쪽 읽는 중...",
                            )
                            try:
                                sub_results = self._process_scan_task(
                                    task=task,
                                    pdf_doc=pdf_doc,
                                    source_path=source_path,
                                    options=opts,
                                    backend=backend,
                                    images_dir=images_dir,
                                    image_prefix=image_prefix,
                                    job_temp_dir=job_temp_dir,
                                    cancel_event=cancel_event,
                                )
                            except InterruptedError:
                                raise
                            except Exception:
                                if recover_gpu_backend is None or (
                                    cancel_event is not None and cancel_event.is_set()
                                ):
                                    raise
                                recovered = recover_gpu_backend()
                                if recovered is None:
                                    raise
                                sub_results = self._process_scan_task(
                                    task=task,
                                    pdf_doc=pdf_doc,
                                    source_path=source_path,
                                    options=opts,
                                    backend=recovered,
                                    images_dir=images_dir,
                                    image_prefix=image_prefix,
                                    job_temp_dir=job_temp_dir,
                                    cancel_event=cancel_event,
                                )
                        checkpoint.save_page(task.page_number, sub_results)
                        page_results.extend(sub_results)
                        processed += 1
                        page_dt = time.perf_counter() - page_t0
                        self._emit(
                            progress_cb,
                            "page_done",
                            page=idx,
                            total_pages=total_pages,
                            cached=False,
                            duration_s=page_dt,
                            preview=_extract_preview_line(sub_results),
                        )
                    except InterruptedError:
                        was_cancelled = True
                        break
                    except Exception as exc:
                        err_msg = f"{type(exc).__name__}: {exc}".replace("\r", " ").replace("\n", " ").replace("-->", "-- >")
                        failed_pages.append(task.page_number)
                        append_failed_page(
                            failed_log,
                            {
                                "source_file": str(source_path),
                                "page_number": task.page_number,
                                "error": err_msg,
                            },
                        )
                        page_results.append(
                            PageRenderResult(
                                pdf_page=task.page_number,
                                book_page=None,
                                markdown="",
                                error=err_msg,
                            )
                        )
                        self._emit(
                            progress_cb,
                            "page_done",
                            page=idx,
                            total_pages=total_pages,
                            cached=False,
                            preview=f"오류 ({task.page_number}쪽 건너뜀)",
                        )
            finally:
                if pdf_doc is not None:
                    pdf_doc.close()
                shutil.rmtree(job_temp_dir, ignore_errors=True)

            out_dir.mkdir(parents=True, exist_ok=True)
            self._emit(
                progress_cb,
                "status_update",
                phase="saving",
                message=f"{source_path.name} 마크다운 합본 저장 중...",
            )
            final_md = assemble_document(
                page_results,
                title=title,
                source_name=source_path.name,
                options=opts,
            )
            md_path.write_text(final_md, encoding="utf-8")
            if opts.output_dir_mode == "single_folder":
                record_single_folder_source(out_dir, md_path.name, source_path)

            return JobSummary(
                source_path=source_path,
                output_md=md_path,
                total_pages=total_pages,
                processed_pages=processed,
                failed_pages=failed_pages,
                elapsed_s=round(time.perf_counter() - t0, 2),
                cancelled=was_cancelled,
                redirected_from_c=redirected,
            )
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}".replace("\r", " ").replace("\n", " ")
            append_failed_page(
                failed_log,
                {
                    "source_file": str(source_path),
                    "page_number": None,
                    "error": err_msg,
                },
            )
            return JobSummary(
                source_path=source_path,
                output_md=None,
                elapsed_s=round(time.perf_counter() - t0, 2),
                error=err_msg,
                redirected_from_c=redirected,
            )

    def convert_file(
        self,
        source_path: Path,
        options: ConversionOptions | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> JobSummary:
        return self.convert_batch(
            [Path(source_path)],
            options=options,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )[0]

    def convert_batch(
        self,
        inputs: list[Path],
        options: ConversionOptions | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[JobSummary]:
        """Convert multiple queued PDFs, DOCX files, or image folders sequentially with lazy GPU startup."""
        opts = options or ConversionOptions()
        engine_mgr = self._injected_engine
        shared_backend = self._injected_backend
        owns_backend = False
        used_real_engine = False

        def ensure_gpu_backend() -> OcrBackend:
            nonlocal engine_mgr, shared_backend, owns_backend, used_real_engine
            if shared_backend is not None:
                return shared_backend
            engine_mgr = engine_mgr or WslEngineManager(opts)
            used_real_engine = True

            def _on_boot_status(msg: str, elapsed_s: float) -> None:
                self._emit(
                    progress_cb,
                    "status_update",
                    phase="engine_boot",
                    message=msg,
                    elapsed_s=elapsed_s,
                )

            sig_ensure = inspect.signature(engine_mgr.ensure_ready)
            if "status_cb" in sig_ensure.parameters:
                started_now = engine_mgr.ensure_ready(cancel_event=cancel_event, status_cb=_on_boot_status)
            else:
                started_now = engine_mgr.ensure_ready(cancel_event=cancel_event)
            if started_now:
                self._emit(
                    progress_cb,
                    "status_update",
                    phase="engine_ready",
                    message="AI 엔진 준비 완료! 본격적으로 페이지를 읽습니다.",
                )
            shared_backend = WslPaddleOcrClient(opts)
            owns_backend = True
            return shared_backend

        def recover_gpu_backend() -> OcrBackend | None:
            nonlocal engine_mgr, shared_backend, owns_backend
            if engine_mgr is None:
                return None
            if engine_mgr.is_vllm_ready(timeout_s=2.0):
                return None
            self._emit(
                progress_cb,
                "status_update",
                phase="engine_boot",
                message="AI 엔진 연결 끊김 감지 — 엔진을 자동으로 다시 켜는 중...",
            )
            if owns_backend and isinstance(shared_backend, WslPaddleOcrClient):
                shared_backend.close()
            if self._injected_backend is None:
                shared_backend = None
                owns_backend = False
                return ensure_gpu_backend()
            sig_ensure = inspect.signature(engine_mgr.ensure_ready)
            if "status_cb" in sig_ensure.parameters:
                engine_mgr.ensure_ready(cancel_event=cancel_event, status_cb=None)
            else:
                engine_mgr.ensure_ready(cancel_event=cancel_event)
            return shared_backend

        summaries: list[JobSummary] = []
        total_files = len(inputs)
        reserved_single_names: set[str] = set()

        with SystemSleepGuard(enabled=True):
            try:
                for file_idx, item in enumerate(inputs, start=1):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    src = Path(item)
                    self._emit(progress_cb, "batch_item", index=file_idx, total=total_files, source=str(src))
                    summaries.append(
                        self._convert_single(
                            src,
                            opts,
                            progress_cb,
                            ensure_gpu_backend,
                            cancel_event=cancel_event,
                            recover_gpu_backend=recover_gpu_backend,
                            reserved_names=reserved_single_names if opts.output_dir_mode == "single_folder" else None,
                        )
                    )
            finally:
                if owns_backend and isinstance(shared_backend, WslPaddleOcrClient):
                    shared_backend.close()
                if opts.auto_shutdown_engine and self._injected_backend is None:
                    if used_real_engine and engine_mgr is not None:
                        self._emit(
                            progress_cb,
                            "status_update",
                            phase="engine_shutdown",
                            message="GPU / WSL 엔진 자동 종료 및 메모리 회수 중...",
                        )
                        engine_mgr.shutdown(terminate_wsl=True)

        return summaries
