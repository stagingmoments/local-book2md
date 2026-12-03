from __future__ import annotations

import json
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from pdf_to_md.config import APP_ROOT, ConversionOptions, resolve_resource_path
from pdf_to_md.doctor import SystemDoctor
from pdf_to_md.pipeline import ConversionJobRunner


def _write_tiny_digital_pdf(pdf_path: Path) -> None:
    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    c1 = add_obj(
        b"<< /Length 74 >>\nstream\nBT /F1 12 Tf 72 720 Td (Hello digital self test with enough characters for PDF.) Tj ET\nendstream"
    )
    pages_id = add_obj(b"")
    p1 = add_obj(
        f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {c1} 0 R >>".encode()
    )
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{p1} 0 R] /Count 1 >>".encode()
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode() + body + b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    )
    pdf_path.write_bytes(bytes(out))


def _write_tiny_docx(docx_path: Path) -> None:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>SelfTest DOCX OK</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml)


def run_self_test(report_out: Path | None = None) -> dict[str, Any]:
    """Run an offline headless smoke test verifying imports, bundled assets, PDF/DOCX conversion, and doctor."""
    checks: dict[str, Any] = {}
    errors: list[str] = []

    try:
        import numpy  # noqa: F401
        import pypdfium2  # noqa: F401
        from PIL import Image  # noqa: F401
        from PySide6 import QtCore, QtNetwork, QtWidgets  # noqa: F401

        checks["imports"] = "ok"
    except Exception as exc:
        checks["imports"] = f"error: {exc}"
        errors.append(f"imports: {exc}")

    required_resources = [
        "assets/app_icon.ico",
        "assets/check_white.svg",
        "scripts/wsl/run_vllm_fg.sh",
        "scripts/wsl/stop_vllm.sh",
        "scripts/wsl/provision_distro.sh",
    ]
    missing_res = [r for r in required_resources if not resolve_resource_path(r).exists()]
    worker_local = Path(__file__).resolve().parent / "wsl_worker.py"
    worker_bundled = resolve_resource_path("scripts/wsl/wsl_worker.py")
    if not (worker_local.exists() or worker_bundled.exists()):
        missing_res.append("wsl_worker.py")

    if missing_res:
        checks["resources"] = f"missing: {missing_res}"
        errors.append(f"resources missing: {missing_res}")
    else:
        checks["resources"] = "ok"

    tmp_root = Path(tempfile.mkdtemp(prefix="localbook2md_selftest_"))
    try:
        pdf_path = tmp_root / "smoke.pdf"
        docx_path = tmp_root / "smoke.docx"
        _write_tiny_digital_pdf(pdf_path)
        _write_tiny_docx(docx_path)

        opts = ConversionOptions(
            output_dir_mode="single_folder",
            output_dir=tmp_root / "out",
            redirect_c_drive_output=False,
            cache_dir=tmp_root / "cache",
            temp_dir=tmp_root / "temp",
            auto_shutdown_engine=False,
        )
        runner = ConversionJobRunner()
        summaries = runner.convert_batch([pdf_path, docx_path], options=opts)
        if len(summaries) != 2 or any(s.error is not None for s in summaries):
            msg = f"conversion errors: {[s.error for s in summaries]}"
            checks["conversion"] = msg
            errors.append(msg)
        else:
            pdf_md = summaries[0].output_md.read_text(encoding="utf-8") if summaries[0].output_md else ""
            docx_md = summaries[1].output_md.read_text(encoding="utf-8") if summaries[1].output_md else ""
            if "Hello digital self test" in pdf_md and "SelfTest DOCX OK" in docx_md:
                checks["conversion"] = "ok"
            else:
                msg = "conversion output missing expected text"
                checks["conversion"] = msg
                errors.append(msg)
    except Exception as exc:
        checks["conversion"] = f"error: {exc}"
        errors.append(f"conversion: {exc}")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    try:
        rep = SystemDoctor().diagnose(probe_wsl_internals=False)
        checks["doctor"] = {
            "os": rep.os_name,
            "gpu": rep.gpu_name,
            "vram_tier": rep.vram_profile.tier,
            "recommended_backend": rep.recommended_backend,
        }
    except Exception as exc:
        checks["doctor"] = f"error: {exc}"
        errors.append(f"doctor: {exc}")

    result = {
        "ok": len(errors) == 0,
        "app_root": str(APP_ROOT),
        "checks": checks,
        "errors": errors,
    }
    if report_out is not None:
        report_out.parent.mkdir(parents=True, exist_ok=True)
        report_out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
