from __future__ import annotations

import argparse
import json
from pathlib import Path

from pdf_to_md.config import ConversionOptions, clamp_max_side, enforce_non_c_env
from pdf_to_md.doctor import SystemDoctor
from pdf_to_md.pipeline import ConversionJobRunner


def parse_page_range(spec: str | None) -> tuple[int, int] | None:
    if not spec:
        return None
    if "-" in spec:
        a_str, b_str = spec.split("-", 1)
        a, b = int(a_str.strip()), int(b_str.strip())
        return (min(a, b), max(a, b))
    n = int(spec.strip())
    return (n, n)


def main(argv: list[str] | None = None) -> int:
    enforce_non_c_env()
    parser = argparse.ArgumentParser(description="Convert PDFs, image folders, and DOCX files to Markdown.")
    parser.add_argument("inputs", nargs="*", type=Path, help="Input files (.pdf, .docx) or image folders")
    parser.add_argument("--doctor", action="store_true", help="Inspect OS, GPU/VRAM, WSL2, and engine readiness")
    parser.add_argument("--json", action="store_true", help="Output --doctor diagnostics as JSON")
    parser.add_argument("--max-side", type=int, default=2200, help="Long-side resize pixels (1400-2800)")
    parser.add_argument("--unwarp", action="store_true", help="Enable UVDoc page unwarping")
    parser.add_argument("--no-split-spreads", action="store_true", help="Disable auto half-splitting for landscape slides/tables")
    parser.add_argument("--force-ocr", action="store_true", help="Force OCR on all PDF pages (ignores embedded watermark text)")
    parser.add_argument("--rtl", action="store_true", help="Read split spreads right-to-left (for manga/vertical books)")
    parser.add_argument("--page-range", type=str, default=None, help="1-based page range, e.g. 1-5 or 4")
    parser.add_argument("--dividers", action="store_true", help="Insert visible --- page dividers")
    parser.add_argument("--no-frontmatter", action="store_true", help="Disable YAML frontmatter")
    parser.add_argument("--output-dir", type=Path, default=None, help="Collect outputs into a single folder")
    parser.add_argument("--keep-engine", action="store_true", help="Keep WSL/vLLM running after completion")
    args = parser.parse_args(argv)

    if args.doctor:
        report = SystemDoctor().diagnose(probe_wsl_internals=True)
        if args.json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(report.format_human())
        return 0

    if not args.inputs:
        parser.error("the following arguments are required: inputs (or use --doctor)")

    opts = ConversionOptions(
        use_doc_unwarping=args.unwarp,
        auto_split_spreads=not args.no_split_spreads,
        force_ocr=args.force_ocr,
        right_to_left=args.rtl,
        max_side=clamp_max_side(args.max_side),
        include_page_dividers=args.dividers,
        include_frontmatter=not args.no_frontmatter,
        output_dir_mode="single_folder" if args.output_dir else "beside_source",
        output_dir=args.output_dir,
        page_range=parse_page_range(args.page_range),
        auto_shutdown_engine=not args.keep_engine,
    )

    def on_progress(event: str, payload: dict) -> None:
        if event == "batch_item":
            print(f"[{payload['index']}/{payload['total']}] Processing {payload['source']}")
        elif event == "page_done":
            tag = "cached" if payload.get("cached") else "ok"
            print(f"  Page {payload['page']}/{payload['total_pages']} ({tag})")

    runner = ConversionJobRunner()
    summaries = runner.convert_batch(args.inputs, options=opts, progress_cb=on_progress)
    exit_code = 0
    for s in summaries:
        if s.error:
            print(f"FAILED: {s.source_path} -> {s.error}")
            exit_code = 1
        else:
            print(f"DONE: {s.source_path} -> {s.output_md} ({s.processed_pages}/{s.total_pages} pages, {s.elapsed_s}s)")
            if s.failed_pages:
                print(f"  Partial failed pages: {s.failed_pages}")
                exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
