import io
import json
import zipfile
from pathlib import Path

from PIL import Image

from pdf_to_md.checkpoint import JobCheckpoint
from pdf_to_md.config import ConversionOptions
from pdf_to_md.pipeline import ConversionJobRunner


def _make_mixed_pdf(pdf_path: Path) -> None:
    objects = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    c1 = add_obj(b"<< /Length 74 >>\nstream\nBT /F1 12 Tf 72 720 Td (Hello digital world with enough characters for routing.) Tj ET\nendstream")
    c2 = add_obj(b"<< /Length 36 >>\nstream\n0 0 0 rg\n100 200 350 400 re\nf\nendstream")
    c3 = add_obj(b"<< /Length 68 >>\nstream\nBT /F1 12 Tf 72 720 Td (Third page digital content exceeding twenty chars.) Tj ET\nendstream")
    pages_id = add_obj(b"")
    p1 = add_obj(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {c1} 0 R >>".encode())
    p2 = add_obj(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] /Contents {c2} 0 R >>".encode())
    p3 = add_obj(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {c3} 0 R >>".encode())
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{p1} 0 R {p2} 0 R {p3} 0 R] /Count 3 >>".encode()
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode() + body + b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Size {len(objects)+1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    pdf_path.write_bytes(bytes(out))


def _make_sample_docx(docx_path: Path) -> None:
    doc_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>테스트 제목</w:t></w:r></w:p>
    <w:p><w:r><w:t>본문 내용입니다.</w:t></w:r></w:p>
  </w:body>
</w:document>"""
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml)


class FakeOcrBackend:
    def __init__(self, fail_pages: set[int] | None = None):
        self.fail_pages = fail_pages or set()
        self.called_pages: list[int] = []

    def process_page(self, image_path: Path, page_number: int, options: ConversionOptions):
        self.called_pages.append(page_number)
        if page_number in self.fail_pages:
            raise RuntimeError(f"Simulated OCR failure on page {page_number}")
        return {
            "blocks": [
                {"block_label": "text", "block_content": f"OCR result for page {page_number}.", "block_bbox": [10, 200, 500, 300]},
                {"block_label": "number", "block_content": str(100 + page_number), "block_bbox": [10, 20, 80, 60]},
            ]
        }


def test_checkpoint_idempotency_and_error_isolation(tmp_path: Path):
    pdf_path = tmp_path / "샘플 문서.pdf"
    _make_mixed_pdf(pdf_path)

    cache_root = tmp_path / "cache"
    opts = ConversionOptions(
        output_dir_mode="beside_source",
        include_frontmatter=False,
        cache_dir=cache_root,
        temp_dir=tmp_path / "temp",
    )

    # First run: page 2 (scan) fails, p1 & p3 (digital) succeed
    backend1 = FakeOcrBackend(fail_pages={2})
    runner1 = ConversionJobRunner(ocr_backend=backend1)
    summary1 = runner1.convert_file(pdf_path, opts)

    out_dir = tmp_path / "샘플 문서_md"
    out_md = out_dir / "샘플 문서.md"
    failed_log = out_dir / "failed_pages.jsonl"

    assert out_md.exists()
    assert failed_log.exists()
    failed_records = [json.loads(line) for line in failed_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(failed_records) == 1
    assert failed_records[0]["page_number"] == 2
    assert summary1.failed_pages == [2]

    # Second run: fix backend, verify checkpoint skips p1/p3 and retries only p2
    backend2 = FakeOcrBackend(fail_pages=set())
    runner2 = ConversionJobRunner(ocr_backend=backend2)
    summary2 = runner2.convert_file(pdf_path, opts)

    assert backend2.called_pages == [2]
    assert summary2.failed_pages == []
    final_text = out_md.read_text(encoding="utf-8")
    assert "Hello digital world" in final_text
    assert "OCR result for page 2." in final_text
    assert "<!-- page: 2 | book_page: 102 -->" in final_text


def test_batch_queue_isolates_corrupt_file_and_supports_single_folder_mode(tmp_path: Path):
    bad_pdf = tmp_path / "broken.pdf"
    bad_pdf.write_bytes(b"NOT_A_VALID_PDF")

    docx_path = tmp_path / "정상 문서.docx"
    _make_sample_docx(docx_path)

    single_out = tmp_path / "collected_md"
    opts = ConversionOptions(
        output_dir_mode="single_folder",
        output_dir=single_out,
        cache_dir=tmp_path / "cache",
        temp_dir=tmp_path / "temp",
    )

    runner = ConversionJobRunner(ocr_backend=FakeOcrBackend())
    results = runner.convert_batch([bad_pdf, docx_path], opts)

    assert len(results) == 2
    assert results[0].error is not None
    assert results[1].error is None
    assert (single_out / "정상 문서.md").exists()
    assert (single_out / "failed_pages.jsonl").exists()


def test_image_folder_conversion_natural_order(tmp_path: Path):
    img_dir = tmp_path / "스캔 폴더"
    img_dir.mkdir()
    for name in ("p10.png", "p2.png", "p1.png"):
        im = Image.new("RGB", (600, 900), "white")
        # Draw a dark block so it's not detected as blank
        for x in range(100, 400):
            for y in range(100, 300):
                im.putpixel((x, y), (20, 20, 20))
        im.save(img_dir / name)

    opts = ConversionOptions(
        output_dir_mode="beside_source",
        include_frontmatter=False,
        cache_dir=tmp_path / "cache",
        temp_dir=tmp_path / "temp",
    )
    backend = FakeOcrBackend()
    runner = ConversionJobRunner(ocr_backend=backend)
    events: list[tuple[str, dict]] = []
    summary = runner.convert_file(img_dir, opts, progress_cb=lambda ev, pl: events.append((ev, pl)))
    assert summary.error is None
    assert summary.total_pages == 3
    assert summary.output_md is not None and summary.output_md.exists()
    page_events = [pl for ev, pl in events if ev == "page_done"]
    assert len(page_events) == 3
    assert "OCR result for page" in page_events[0]["preview"]
    status_events = [pl for ev, pl in events if ev == "status_update"]
    assert any(pl["phase"] == "saving" for pl in status_events)
    md = summary.output_md.read_text(encoding="utf-8")
    assert "<!-- page: 1 | book_page: 101 -->" in md
    assert "<!-- page: 3 | book_page: 103 -->" in md


def test_cancel_event_stops_mid_batch_and_saves_checkpoint(tmp_path: Path):
    import threading

    img_dir = tmp_path / "imgs"
    img_dir.mkdir()
    for name in ("p1.png", "p2.png", "p3.png"):
        im = Image.new("RGB", (600, 900), "white")
        for x in range(100, 300):
            for y in range(100, 300):
                im.putpixel((x, y), (10, 10, 10))
        im.save(img_dir / name)

    cancel_ev = threading.Event()

    class CancellingBackend(FakeOcrBackend):
        def process_page(self, image_path: Path, page_number: int, options: ConversionOptions):
            res = super().process_page(image_path, page_number, options)
            if page_number == 1:
                cancel_ev.set()
            return res

    opts = ConversionOptions(
        include_frontmatter=False,
        cache_dir=tmp_path / "cache",
        temp_dir=tmp_path / "temp",
    )
    runner = ConversionJobRunner(ocr_backend=CancellingBackend())
    summary = runner.convert_file(img_dir, opts, cancel_event=cancel_ev)

    assert summary.cancelled is True
    assert summary.processed_pages == 1
    assert summary.output_md is not None and summary.output_md.exists()


def test_pipeline_self_heals_when_vllm_disconnects_mid_batch(tmp_path: Path):
    img_dir = tmp_path / "scan_self_heal"
    img_dir.mkdir()
    for name in ("p1.png", "p2.png"):
        im = Image.new("RGB", (600, 900), "white")
        for x in range(100, 300):
            for y in range(100, 300):
                im.putpixel((x, y), (10, 10, 10))
        im.save(img_dir / name)

    state = {"vllm_up": True, "restarts": 0, "p2_attempts": 0}

    class FlakyEngineMgr:
        def is_vllm_ready(self, timeout_s: float = 2.0) -> bool:
            return state["vllm_up"]

        def ensure_ready(self, cancel_event=None, status_cb=None) -> bool:
            state["restarts"] += 1
            state["vllm_up"] = True
            return True

        def shutdown(self, terminate_wsl: bool = True) -> None:
            state["vllm_up"] = False

    class DisconnectingBackend(FakeOcrBackend):
        def process_page(self, image_path: Path, page_number: int, options: ConversionOptions):
            if page_number == 2:
                state["p2_attempts"] += 1
                if state["p2_attempts"] == 1:
                    state["vllm_up"] = False
                    raise RuntimeError("Connection refused to 127.0.0.1:8000")
            return super().process_page(image_path, page_number, options)

    opts = ConversionOptions(
        include_frontmatter=False,
        cache_dir=tmp_path / "cache",
        temp_dir=tmp_path / "temp",
    )
    runner = ConversionJobRunner(
        ocr_backend=DisconnectingBackend(),
        engine_manager=FlakyEngineMgr(),  # type: ignore[arg-type]
    )
    summary = runner.convert_file(img_dir, opts)
    assert summary.failed_pages == []
    assert summary.processed_pages == 2
    assert state["restarts"] == 1
    assert state["p2_attempts"] == 2

