import io
import zipfile
from pathlib import Path

from PIL import Image

from pdf_to_md.config import ConversionOptions
from pdf_to_md.input_router import (
    classify_pdf_pages,
    convert_docx,
    parse_docx_xml,
)


def _write_minimal_mixed_pdf(pdf_path: Path) -> None:
    objects = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    c1 = add_obj(
        b"<< /Length 74 >>\nstream\nBT /F1 12 Tf 72 720 Td (Hello digital world with enough characters for routing.) Tj ET\nendstream"
    )
    c2 = add_obj(b"<< /Length 12 >>\nstream\n0 0 0 rg\nendstream")
    c3 = add_obj(
        b"<< /Length 68 >>\nstream\nBT /F1 12 Tf 72 720 Td (Third page digital content exceeding twenty chars.) Tj ET\nendstream"
    )
    pages_id = add_obj(b"")
    p1 = add_obj(
        f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {c1} 0 R >>".encode()
    )
    p2 = add_obj(
        f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] /Contents {c2} 0 R >>".encode()
    )
    p3 = add_obj(
        f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {c3} 0 R >>".encode()
    )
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
    out.extend(
        f"trailer\n<< /Size {len(objects)+1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    )
    pdf_path.write_bytes(bytes(out))


def _write_sample_docx(docx_path: Path) -> None:
    doc_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
            xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
  <w:body>
    <w:p>
      <w:pPr><w:pStyle w:val="Heading1"/></w:pPr>
      <w:r><w:t>도메인 설계 가이드</w:t></w:r>
    </w:p>
    <w:p>
      <w:r><w:rPr><w:b/></w:rPr><w:t>중요</w:t></w:r>
      <w:r><w:t>: Map&lt;String, List&lt;OrderLine&gt;&gt; 설명입니다.</w:t></w:r>
    </w:p>
    <w:p>
      <w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>
      <w:r><w:t>목록 항목 1</w:t></w:r>
    </w:p>
    <w:p>
      <w:hyperlink r:id="rIdLink"><w:r><w:t>공식 문서</w:t></w:r></w:hyperlink>
    </w:p>
    <w:p>
      <w:r><w:drawing><a:blip r:embed="rId1"/></w:drawing></w:r>
    </w:p>
    <w:p>
      <w:r><w:drawing><a:blip r:embed="rId2"/></w:drawing></w:r>
    </w:p>
  </w:body>
</w:document>"""

    rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/diagram.png"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/icon.png"/>
  <Relationship Id="rIdLink" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://example.com" TargetMode="External"/>
</Relationships>"""

    big_buf = io.BytesIO()
    Image.new("RGB", (240, 160), (40, 100, 180)).save(big_buf, format="PNG")
    tiny_buf = io.BytesIO()
    Image.new("RGB", (32, 32), (200, 50, 50)).save(tiny_buf, format="PNG")

    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr("word/_rels/document.xml.rels", rels_xml)
        zf.writestr("word/media/diagram.png", big_buf.getvalue())
        zf.writestr("word/media/icon.png", tiny_buf.getvalue())


def test_classify_pdf_pages_digital_and_scan_with_range(tmp_path: Path):
    pdf_path = tmp_path / "mixed.pdf"
    _write_minimal_mixed_pdf(pdf_path)

    tasks = classify_pdf_pages(pdf_path, min_digital_chars=20)
    assert len(tasks) == 3
    assert tasks[0].kind == "digital"
    assert "Hello digital world" in tasks[0].text
    assert tasks[1].kind == "scan"
    assert tasks[2].kind == "digital"

    # Reversed range (3, 2) must normalize cleanly to [2, 3]
    sliced = classify_pdf_pages(pdf_path, min_digital_chars=20, page_range=(3, 2))
    assert [t.page_number for t in sliced] == [2, 3]


def test_docx_xml_and_convert_with_parens_korean_and_generics(tmp_path: Path):
    docx_path = tmp_path / "한글 테스트 (초판).docx"
    _write_sample_docx(docx_path)

    out_dir = tmp_path / "한글 테스트 (초판)_md"
    md_text, extracted_imgs = parse_docx_xml(
        docx_path,
        out_dir / "images",
        min_image_px=80,
        image_prefix="한글 테스트 (초판)",
    )
    assert "# 도메인 설계 가이드" in md_text
    assert "**중요**" in md_text
    assert r"Map\<String, List\<OrderLine\>\>" in md_text
    assert "- 목록 항목 1" in md_text
    assert "[공식 문서](https://example.com)" in md_text
    assert len(extracted_imgs) == 1
    assert "./images/한글_테스트_초판_docx_img_001.png" in md_text

    opts = ConversionOptions(include_frontmatter=True, min_image_px=80, temp_dir=tmp_path / "temp")
    md_file = convert_docx(docx_path, out_dir, opts, image_prefix="한글 테스트 (초판)")
    assert md_file.exists()
    content = md_file.read_text(encoding="utf-8")
    assert r"\<OrderLine\>" in content
    assert "./images/" in content


def test_classify_pdf_force_ocr_watermark_and_password_error(monkeypatch, tmp_path: Path):
    import pytest
    from pdf_to_md.config import sanitize_stem
    from pdf_to_md.checkpoint import compute_job_fingerprint

    pdf_path = tmp_path / "mixed.pdf"
    _write_minimal_mixed_pdf(pdf_path)

    # force_ocr=True routes every page to scan
    forced = classify_pdf_pages(pdf_path, force_ocr=True)
    assert [t.kind for t in forced] == ["scan", "scan", "scan"]

    # Watermarked scan heuristic: short text (<120 chars) + full-page image routes to scan
    monkeypatch.setattr("pdf_to_md.input_router._has_full_page_image", lambda page: True)
    wm_tasks = classify_pdf_pages(pdf_path, min_digital_chars=20, force_ocr=False)
    assert [t.kind for t in wm_tasks] == ["scan", "scan", "scan"]

    # Password-protected PDF raises a friendly Korean ValueError
    def fake_pdf_doc(path_str: str):
        raise RuntimeError("Failed to load document (error code 4: Incorrect password)")

    monkeypatch.setattr("pdf_to_md.input_router.pdfium.PdfDocument", fake_pdf_doc)
    with pytest.raises(ValueError, match="암호가 설정된 PDF"):
        classify_pdf_pages(pdf_path)

    # Long stem (>80 chars) is capped safely with a unique hash while short stems stay unchanged
    assert sanitize_stem("짧은파일이름") == "짧은파일이름"
    long_a = "가" * 110 + "_버전A"
    long_b = "가" * 110 + "_버전B"
    sa, sb = sanitize_stem(long_a), sanitize_stem(long_b)
    assert len(sa) <= 80 and len(sb) <= 80 and sa != sb

    # Checkpoint fingerprint stays identical for default options, changes when new options flip
    fp_default = compute_job_fingerprint(pdf_path, ConversionOptions())
    fp_no_split = compute_job_fingerprint(pdf_path, ConversionOptions(auto_split_spreads=False))
    fp_rtl = compute_job_fingerprint(pdf_path, ConversionOptions(right_to_left=True))
    fp_force = compute_job_fingerprint(pdf_path, ConversionOptions(force_ocr=True))
    assert len({fp_default, fp_no_split, fp_rtl, fp_force}) == 4


def test_docx_zip_bomb_defense_blocks_oversized_and_spoofed_entries(monkeypatch, tmp_path: Path):
    import pytest

    docx_path = tmp_path / "bomb.docx"
    _write_sample_docx(docx_path)

    # 1. Per-member XML cap
    monkeypatch.setattr("pdf_to_md.input_router.MAX_DOCX_XML_BYTES", 200)
    with pytest.raises(ValueError, match="안전 한도를 초과"):
        parse_docx_xml(docx_path, tmp_path / "imgs")

    # 2. Cumulative total uncompressed budget across rels + document.xml + embedded image
    monkeypatch.setattr("pdf_to_md.input_router.MAX_DOCX_XML_BYTES", 50000)
    monkeypatch.setattr("pdf_to_md.input_router.MAX_DOCX_IMAGE_BYTES", 50000)
    monkeypatch.setattr("pdf_to_md.input_router.MAX_DOCX_TOTAL_BYTES", 2000)
    with pytest.raises(ValueError, match="안전 한도를 초과"):
        parse_docx_xml(docx_path, tmp_path / "imgs2")


def test_classify_pdf_pages_cancel_event_and_in_memory_render(tmp_path: Path):
    import threading
    import pytest
    from pdf_to_md.input_router import render_pdf_page_image

    pdf_path = tmp_path / "mixed.pdf"
    _write_minimal_mixed_pdf(pdf_path)

    # render_pdf_page_image returns an RGB PIL image directly in memory
    im = render_pdf_page_image(pdf_path, 1, target_height_px=1200)
    try:
        assert im.mode == "RGB"
        assert im.height > 0
    finally:
        im.close()

    # Cancel event triggers immediate InterruptedError mid-classification
    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(InterruptedError):
        classify_pdf_pages(pdf_path, cancel_event=cancel_ev)
