"""Persistent WSL2 worker running inside paddle_client .venv.

Reads JSON-line requests from stdin and writes JSON-line OCR block results to stdout.
All Paddle/PaddleX diagnostic output is routed to stderr to keep the stdout protocol clean.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, TextIO


def _default_pipeline_factory(req: dict[str, Any]) -> Any:
    from paddleocr import PaddleOCRVL

    return PaddleOCRVL(
        pipeline_version="v1.6",
        vl_rec_backend="vllm-server",
        vl_rec_server_url=req.get("vllm_url", "http://127.0.0.1:8000/v1"),
        vl_rec_api_model_name=req.get("vllm_model", "PaddlePaddle/PaddleOCR-VL-1.6"),
        vl_rec_max_concurrency=int(req.get("vl_rec_max_concurrency", 6)),
        use_doc_orientation_classify=False,
        use_doc_unwarping=bool(req.get("use_doc_unwarping", False)),
    )


def _stage_to_ramdisk(image_path: str, stage_root: Path, seq: int) -> Path | None:
    """Copy /mnt/... image once into Linux tmpfs (/dev/shm) to avoid repeated 9P reads."""
    src = Path(image_path)
    if not stage_root.exists() or not src.exists():
        return None
    try:
        staged = stage_root / f"pdf_ocr_{os.getpid()}_{seq}{src.suffix or '.png'}"
        shutil.copyfile(src, staged)
        return staged
    except Exception:
        return None


def run_worker_loop(
    in_stream: TextIO,
    proto_out: TextIO,
    pipeline_factory: Callable[[dict[str, Any]], Any] = _default_pipeline_factory,
    stage_dir: Path = Path("/dev/shm"),
) -> None:
    """Process JSON-line OCR requests until EOF or quit command."""
    pipeline: Any | None = None
    loaded_with_unwarp: bool | None = None
    seq = 0

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        if line == "__QUIT__":
            break

        staged_file: Path | None = None
        try:
            req = json.loads(line)
            if req.get("cmd") == "quit":
                break

            use_unwarp = bool(req.get("use_doc_unwarping", False))
            if pipeline is None or (use_unwarp and not loaded_with_unwarp):
                pipeline = pipeline_factory(req)
                loaded_with_unwarp = use_unwarp

            seq += 1
            raw_img_path = str(req["image_path"])
            staged_file = _stage_to_ramdisk(raw_img_path, stage_dir, seq)
            target_path = str(staged_file) if staged_file is not None else raw_img_path

            t0 = time.perf_counter()
            results = list(pipeline.predict(target_path, use_doc_unwarping=use_unwarp))
            elapsed = time.perf_counter() - t0

            blocks = []
            page_width = None
            page_height = None
            for res in results:
                payload = res.json.get("res", res.json)
                page_width = payload.get("width", page_width)
                page_height = payload.get("height", page_height)
                for blk in payload.get("parsing_res_list", []):
                    blocks.append(
                        {
                            "block_label": blk.get("block_label", "text"),
                            "block_content": blk.get("block_content", ""),
                            "block_bbox": blk.get("block_bbox"),
                        }
                    )

            proto_out.write(
                json.dumps(
                    {
                        "ok": True,
                        "blocks": blocks,
                        "width": page_width,
                        "height": page_height,
                        "elapsed_s": round(elapsed, 3),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            proto_out.flush()
        except Exception as exc:
            proto_out.write(
                json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
                + "\n"
            )
            proto_out.flush()
        finally:
            if staged_file is not None:
                staged_file.unlink(missing_ok=True)


def main() -> None:
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    proto_out = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)
    run_worker_loop(sys.stdin, proto_out)


if __name__ == "__main__":
    main()
