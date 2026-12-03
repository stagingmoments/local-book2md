from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import threading
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pypdfium2 as pdfium
from PIL import Image

from pdf_to_md.config import ConversionOptions, safe_asset_prefix, sanitize_stem
from pdf_to_md.postprocess import (
    escape_generics_outside_code,
    prune_unreferenced_images,
    sanitize_html_outside_code,
)
from pdf_to_md.preprocess import collect_image_folder

MAX_DOCX_XML_BYTES = 50 * 1024 * 1024
MAX_DOCX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_DOCX_TOTAL_BYTES = 250 * 1024 * 1024

PageKind = Literal["digital", "scan"]


@dataclass
class PageTask:
    """Represents one logical input page or image queued for conversion."""

    page_number: int
    kind: PageKind
    text: str = ""
    image_path: Path | None = None
    source_name: str = ""


def slice_page_range(total_pages: int, page_range: tuple[int, int] | None) -> list[int]:
    """Return 1-based page numbers clipped to [1, total_pages], normalizing reversed bounds."""
    if total_pages <= 0:
        return []
    if page_range is None:
        return list(range(1, total_pages + 1))
    a, b = page_range
    low, high = min(a, b), max(a, b)
    start_clamped = max(1, low)
    end_clamped = min(total_pages, high)
    if start_clamped > end_clamped:
        return []
    return list(range(start_clamped, end_clamped + 1))


def _open_pdf_document(pdf_path: Path) -> pdfium.PdfDocument:
    """Open a PDF via pypdfium2 and translate password-protected PDF errors into clear Korean."""
    try:
        return pdfium.PdfDocument(str(pdf_path))
    except Exception as exc:
        msg = str(exc).lower()
        if "password" in msg:
            raise ValueError(
                f"암호가 설정된 PDF 파일입니다. 암호를 해제한 뒤 다시 시도해 주세요: {pdf_path.name}"
            ) from exc
        raise


def _has_full_page_image(page: pdfium.PdfPage, min_area_ratio: float = 0.60) -> bool:
    """Return True if the page contains an embedded bitmap image covering most of the page area."""
    try:
        pw, ph = page.get_size()
        page_area = float(pw) * float(ph)
        if page_area <= 0:
            return False
        for obj in page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,)):
            left, bottom, right, top = obj.get_bounds()
            obj_area = max(0.0, float(right) - float(left)) * max(0.0, float(top) - float(bottom))
            if (obj_area / page_area) >= min_area_ratio:
                return True
    except Exception:
        return False
    return False


def classify_pdf_pages(
    pdf_path: Path,
    min_digital_chars: int = 20,
    page_range: tuple[int, int] | None = None,
    force_ocr: bool = False,
    cancel_event: threading.Event | None = None,
) -> list[PageTask]:
    """Inspect each PDF page via pypdfium2 and route digital text vs scanned image pages."""
    doc = _open_pdf_document(pdf_path)
    try:
        total = len(doc)
        selected = slice_page_range(total, page_range)
        tasks: list[PageTask] = []
        for pno in selected:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("PDF classification cancelled by user")
            if force_ocr:
                tasks.append(PageTask(page_number=pno, kind="scan", source_name=pdf_path.name))
                continue
            page = doc[pno - 1]
            textpage = page.get_textpage()
            try:
                raw_text = textpage.get_text_range() or ""
                cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
                is_watermarked_scan = (
                    min_digital_chars <= len(cleaned) < 120 and _has_full_page_image(page)
                )
            finally:
                textpage.close()
                page.close()
            if len(cleaned) >= min_digital_chars and not is_watermarked_scan:
                tasks.append(PageTask(page_number=pno, kind="digital", text=cleaned, source_name=pdf_path.name))
            else:
                tasks.append(PageTask(page_number=pno, kind="scan", source_name=pdf_path.name))
        return tasks
    finally:
        doc.close()


def render_pdf_page_image(
    pdf_source: Path | pdfium.PdfDocument,
    page_number: int,
    target_height_px: int = 2600,
) -> Image.Image:
    """Render a single 1-based PDF page via pypdfium2 directly to an in-memory RGB PIL Image."""
    owns_doc = not isinstance(pdf_source, pdfium.PdfDocument)
    doc = pdfium.PdfDocument(str(pdf_source)) if owns_doc else pdf_source
    try:
        page = doc[page_number - 1]
        try:
            _, h_pt = page.get_size()
            scale = min(3.0, max(0.25, float(target_height_px) / max(1.0, float(h_pt))))
            bmp = page.render(scale=scale)
            return bmp.to_pil().convert("RGB")
        finally:
            page.close()
    finally:
        if owns_doc:
            doc.close()


def render_pdf_page(
    pdf_source: Path | pdfium.PdfDocument,
    page_number: int,
    out_path: Path,
    target_height_px: int = 2600,
) -> Path:
    """Render a single 1-based PDF page via pypdfium2 and save to out_path."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    im = render_pdf_page_image(pdf_source, page_number, target_height_px=target_height_px)
    try:
        im.save(out_path)
        return out_path
    finally:
        im.close()


def prepare_image_folder_tasks(
    folder_path: Path,
    page_range: tuple[int, int] | None = None,
) -> list[PageTask]:
    """Build scan PageTask entries from an image directory in natural sort order."""
    imgs = collect_image_folder(folder_path)
    selected = slice_page_range(len(imgs), page_range)
    return [
        PageTask(
            page_number=pno,
            kind="scan",
            image_path=imgs[pno - 1],
            source_name=imgs[pno - 1].name,
        )
        for pno in selected
    ]


def find_pandoc_executable() -> Path | None:
    """Locate pandoc executable on PATH or standard Windows install path."""
    found = shutil.which("pandoc")
    if found:
        return Path(found)
    win_default = Path(r"C:\Program Files\Pandoc\pandoc.exe")
    if win_default.exists():
        return win_default
    return None


def _is_large_enough_image(img_path: Path, min_image_px: int) -> bool:
    try:
        with Image.open(img_path) as im:
            w, h = im.size
            return w >= min_image_px and h >= min_image_px
    except Exception:
        return False


def _format_docx_run(run_elem: ET.Element, w_ns: str) -> str:
    texts = [t.text for t in run_elem.findall(f".//{{{w_ns}}}t") if t.text]
    raw = "".join(texts)
    if not raw:
        return ""
    rpr = run_elem.find(f"./{{{w_ns}}}rPr")
    if rpr is None:
        return raw

    rfonts = rpr.find(f"./{{{w_ns}}}rFonts")
    font_name = (rfonts.attrib.get(f"{{{w_ns}}}ascii", "") if rfonts is not None else "").lower()
    rstyle = rpr.find(f"./{{{w_ns}}}rStyle")
    style_val = (rstyle.attrib.get(f"{{{w_ns}}}val", "") if rstyle is not None else "").lower()
    if any(k in font_name for k in ("consolas", "courier", "mono", "menlo")) or "code" in style_val:
        return f"`{raw}`"

    bold = rpr.find(f"./{{{w_ns}}}b") is not None
    italic = rpr.find(f"./{{{w_ns}}}i") is not None
    stripped = raw.strip()
    if not stripped:
        return raw
    lead = raw[: len(raw) - len(raw.lstrip())]
    trail = raw[len(raw.rstrip()) :]
    if bold and italic:
        return f"{lead}***{stripped}***{trail}"
    if bold:
        return f"{lead}**{stripped}**{trail}"
    if italic:
        return f"{lead}*{stripped}*{trail}"
    return raw


def _read_zip_member_limited(
    zf: zipfile.ZipFile,
    member: str,
    max_bytes: int,
    remaining_budget: list[int],
) -> bytes:
    """Read a ZIP member while enforcing per-entry and cumulative uncompressed byte caps."""
    info = zf.getinfo(member)
    if info.file_size > max_bytes or info.file_size > remaining_budget[0]:
        raise ValueError(f".docx 내부 항목 크기가 안전 한도를 초과했습니다 ({member}).")

    chunks: list[bytes] = []
    total_read = 0
    with zf.open(info, "r") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total_read += len(chunk)
            if total_read > max_bytes or total_read > remaining_budget[0]:
                raise ValueError(f".docx 압축 해제 크기가 안전 한도를 초과했습니다 ({member}).")
            chunks.append(chunk)
    remaining_budget[0] -= total_read
    return b"".join(chunks)


def _validate_docx_zip_header_budget(docx_path: Path, max_total_bytes: int = MAX_DOCX_TOTAL_BYTES) -> None:
    """Reject .docx archives whose declared uncompressed contents exceed max_total_bytes."""
    with zipfile.ZipFile(docx_path, "r") as zf:
        total_declared = 0
        for info in zf.infolist():
            if info.file_size > MAX_DOCX_XML_BYTES and info.filename.lower().endswith((".xml", ".rels")):
                raise ValueError(f".docx 내부 XML 크기가 안전 한도를 초과했습니다 ({info.filename}).")
            total_declared += max(0, info.file_size)
            if total_declared > max_total_bytes:
                raise ValueError(".docx 전체 압축 해제 크기가 안전 한도(250MB)를 초과했습니다.")


def parse_docx_xml(
    docx_path: Path,
    images_dir: Path,
    min_image_px: int = 80,
    image_prefix: str = "",
) -> tuple[str, list[Path]]:
    """Pure-Python XML fallback parser for .docx files (headings, lists, formatting, links, tables, images)."""
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    a_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"

    lines: list[str] = []
    saved_images: list[Path] = []
    images_dir.mkdir(parents=True, exist_ok=True)
    safe_prefix = f"{safe_asset_prefix(image_prefix)}_" if image_prefix else ""
    remaining_budget = [MAX_DOCX_TOTAL_BYTES]

    with zipfile.ZipFile(docx_path, "r") as zf:
        zip_names = set(zf.namelist())
        rels_map: dict[str, str] = {}
        if "word/_rels/document.xml.rels" in zip_names:
            rels_bytes = _read_zip_member_limited(
                zf, "word/_rels/document.xml.rels", MAX_DOCX_XML_BYTES, remaining_budget
            )
            rels_root = ET.fromstring(rels_bytes)
            for rel in rels_root:
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    rels_map[rid] = target

        doc_bytes = _read_zip_member_limited(
            zf, "word/document.xml", MAX_DOCX_XML_BYTES, remaining_budget
        )
        doc_root = ET.fromstring(doc_bytes)
        body = doc_root.find(f"{{{w_ns}}}body")
        if body is None:
            return "", []

        img_counter = 0
        for child in body:
            tag = child.tag.split("}")[-1]
            if tag == "p":
                pstyle = child.find(f".//{{{w_ns}}}pPr/{{{w_ns}}}pStyle")
                style_val = pstyle.attrib.get(f"{{{w_ns}}}val", "") if pstyle is not None else ""
                is_list = child.find(f".//{{{w_ns}}}pPr/{{{w_ns}}}numPr") is not None

                for blip in child.findall(f".//{{{a_ns}}}blip"):
                    rid = blip.attrib.get(f"{{{r_ns}}}embed")
                    if not rid or rid not in rels_map:
                        continue
                    rel_target = rels_map[rid].replace("\\", "/").lstrip("/")
                    raw_member = rel_target if rel_target.startswith("word/") else f"word/{rel_target}"
                    zip_member = posixpath.normpath(raw_member)
                    if zip_member.startswith("..") or zip_member not in zip_names:
                        continue
                    img_bytes = _read_zip_member_limited(
                        zf, zip_member, MAX_DOCX_IMAGE_BYTES, remaining_budget
                    )
                    img_counter += 1
                    raw_ext = Path(zip_member).suffix.lower()
                    ext = raw_ext if re.fullmatch(r"\.[a-z0-9]{1,8}", raw_ext) else ".png"
                    dst = images_dir / f"{safe_prefix}docx_img_{img_counter:03d}{ext}"
                    dst.write_bytes(img_bytes)
                    if _is_large_enough_image(dst, min_image_px):
                        saved_images.append(dst)
                        lines.append(f"![Image](./images/{dst.name})")
                    else:
                        dst.unlink(missing_ok=True)

                inline_parts: list[str] = []
                for elem in child:
                    etag = elem.tag.split("}")[-1]
                    if etag == "r":
                        inline_parts.append(_format_docx_run(elem, w_ns))
                    elif etag == "hyperlink":
                        link_txt = "".join(_format_docx_run(r, w_ns) for r in elem.findall(f".//{{{w_ns}}}r")).strip()
                        rid = elem.attrib.get(f"{{{r_ns}}}id", "")
                        href = rels_map.get(rid, "")
                        if link_txt and href:
                            inline_parts.append(f"[{link_txt}]({href})")
                        elif link_txt:
                            inline_parts.append(link_txt)

                para_text = "".join(inline_parts).strip()
                if para_text:
                    if "code" in style_val.lower():
                        lines.append(f"```\n{para_text}\n```")
                    else:
                        escaped_para = escape_generics_outside_code(para_text)
                        m = re.match(r"Heading(\d+)", style_val, re.IGNORECASE)
                        if m:
                            level = min(6, max(1, int(m.group(1))))
                            lines.append(f"{'#' * level} {escaped_para}")
                        elif is_list or "list" in style_val.lower():
                            lines.append(f"- {escaped_para}")
                        else:
                            lines.append(escaped_para)

            elif tag == "tbl":
                rows: list[list[str]] = []
                for tr in child.findall(f"./{{{w_ns}}}tr"):
                    cells = []
                    for tc in tr.findall(f"./{{{w_ns}}}tc"):
                        cell_txt = " ".join(
                            t.text.strip() for t in tc.findall(f".//{{{w_ns}}}t") if t.text and t.text.strip()
                        )
                        cells.append(escape_generics_outside_code(cell_txt).replace("|", "\\|"))
                    if cells:
                        rows.append(cells)
                if rows:
                    col_n = max(len(r) for r in rows)
                    norm_rows = [r + [""] * (col_n - len(r)) for r in rows]
                    table_lines = [
                        "| " + " | ".join(norm_rows[0]) + " |",
                        "| " + " | ".join(["---"] * col_n) + " |",
                    ]
                    for r in norm_rows[1:]:
                        table_lines.append("| " + " | ".join(r) + " |")
                    lines.append("\n".join(table_lines))

    return "\n\n".join(lines).strip(), saved_images


def _rewrite_pandoc_media(
    md_text: str,
    media_extract_root: Path,
    images_dir: Path,
    min_image_px: int,
    image_prefix: str,
) -> str:
    """Copy valid images extracted by Pandoc into images_dir and rewrite links to ./images/<safe_name>."""
    images_dir.mkdir(parents=True, exist_ok=True)
    safe_prefix = f"{safe_asset_prefix(image_prefix)}_" if image_prefix else ""
    media_files: dict[str, Path] = {}
    if media_extract_root.exists():
        for src in sorted(media_extract_root.rglob("*")):
            if not src.is_file():
                continue
            key_rel = src.relative_to(media_extract_root).as_posix()
            media_files[key_rel] = src
            media_files[src.as_posix()] = src
            media_files[src.name] = src

    copied_map: dict[str, str | None] = {}
    counter = 0

    def resolve_link(raw_target: str) -> str | None:
        nonlocal counter
        cleaned = raw_target.strip().strip("<>").replace("\\", "/")
        src = media_files.get(cleaned) or media_files.get(Path(cleaned).name)
        if src is None:
            for k, v in media_files.items():
                if cleaned.endswith(k) or k.endswith(cleaned):
                    src = v
                    break
        if src is None:
            return cleaned

        cache_key = str(src)
        if cache_key in copied_map:
            return copied_map[cache_key]

        if not _is_large_enough_image(src, min_image_px):
            copied_map[cache_key] = None
            return None

        counter += 1
        dst_name = f"{safe_prefix}docx_{counter:03d}{src.suffix.lower()}"
        dst = images_dir / dst_name
        shutil.copy2(src, dst)
        rel = f"./images/{dst_name}"
        copied_map[cache_key] = rel
        return rel

    def repl_md_img(match: re.Match[str]) -> str:
        alt, path = match.group(1), match.group(2)
        new_rel = resolve_link(path)
        if new_rel is None:
            return ""
        return f"![{alt}]({new_rel})"

    # Supports balanced single-level parentheses inside file paths
    out = re.sub(r"!\[([^\]]*)\]\(((?:[^()]|\([^()]*\))+)\)(?:\{[^}]*\})?", repl_md_img, md_text)

    def repl_html_img(match: re.Match[str]) -> str:
        prefix, src_path, suffix = match.group(1), match.group(2), match.group(3)
        new_rel = resolve_link(src_path)
        if new_rel is None:
            return ""
        return f"{prefix}{new_rel}{suffix}"

    out = re.sub(r'(<img\b[^>]*\bsrc=["\'])([^"\']+)(["\'][^>]*>)', repl_html_img, out, flags=re.IGNORECASE)
    out = escape_generics_outside_code(out)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def convert_docx(
    docx_path: Path,
    out_dir: Path,
    options: ConversionOptions,
    md_filename: str | None = None,
    image_prefix: str = "",
) -> Path:
    """Convert a .docx file to Markdown via Pandoc (with XML fallback) and ./images/ links."""
    out_dir.mkdir(parents=True, exist_ok=True)
    images_dir = out_dir / "images"
    stem = sanitize_stem(docx_path.stem)
    md_path = out_dir / (md_filename or f"{stem}.md")

    _validate_docx_zip_header_budget(docx_path)
    pandoc = find_pandoc_executable()
    body_md = ""
    used_fallback = False

    if pandoc is not None:
        path_hash = hashlib.md5(str(docx_path.resolve()).encode("utf-8")).hexdigest()[:10]
        stage_root = Path(options.temp_dir) / f"docx_media_{os.getpid()}_{path_hash}"
        shutil.rmtree(stage_root, ignore_errors=True)
        stage_root.mkdir(parents=True, exist_ok=True)
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                [
                    str(pandoc),
                    str(docx_path),
                    "-t",
                    "gfm",
                    "--wrap=none",
                    f"--extract-media={stage_root}",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
                timeout=120,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                body_md = _rewrite_pandoc_media(
                    proc.stdout,
                    stage_root,
                    images_dir,
                    options.min_image_px,
                    image_prefix,
                )
            else:
                used_fallback = True
        except Exception:
            used_fallback = True
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)
    else:
        used_fallback = True

    if used_fallback or not body_md:
        body_md, _ = parse_docx_xml(
            docx_path,
            images_dir,
            min_image_px=options.min_image_px,
            image_prefix=image_prefix,
        )

    body_md = sanitize_html_outside_code(body_md)
    if options.include_frontmatter:
        fm = (
            "---\n"
            f"title: {json.dumps(stem, ensure_ascii=False)}\n"
            f"source: {json.dumps(docx_path.name, ensure_ascii=False)}\n"
            "format: docx\n"
            "---\n\n"
        )
        full_md = fm + body_md + "\n"
    else:
        full_md = body_md + "\n"

    md_path.write_text(full_md, encoding="utf-8")
    prune_unreferenced_images(
        images_dir,
        full_md,
        image_prefix=image_prefix,
        out_dir=out_dir,
        current_md_path=md_path,
    )
    return md_path
