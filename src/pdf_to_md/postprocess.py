from __future__ import annotations

import collections
import html as html_lib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from PIL import Image

from pdf_to_md.config import ConversionOptions, safe_asset_prefix

IGNORED_LABELS = {
    "header",
    "header_image",
    "footer",
    "footer_image",
    "aside_text",
}

ALLOWED_HTML_TAG_NAMES = {
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "td",
    "th",
    "caption",
    "colgroup",
    "col",
    "br",
    "div",
    "span",
    "u",
    "strong",
    "em",
    "img",
    "sup",
    "sub",
    "details",
    "summary",
}

SENTENCE_END_RE = re.compile(r"[.!?:…。][\"'”’)\]}]*$")


@dataclass
class PageRenderResult:
    """Processed markdown output and metadata for a single logical page."""

    pdf_page: int
    book_page: str | None = None
    markdown: str = ""
    error: str | None = None
    sub_page: str | None = None


class _SimpleHtmlTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._in_cell = False
        self._cur_row: list[str] = []
        self._cur_cell: list[str] = []
        self.has_merged_cells = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._cur_row = []
        elif t in ("td", "th"):
            attr_dict = {k.lower(): v for k, v in attrs}
            for span_key in ("colspan", "rowspan"):
                val = attr_dict.get(span_key)
                if val and val.isdigit() and int(val) > 1:
                    self.has_merged_cells = True
            self._in_cell = True
            self._cur_cell = []
        elif t == "br" and self._in_cell:
            self._cur_cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._in_cell = False
            cell_text = " ".join("".join(self._cur_cell).split())
            self._cur_row.append(cell_text.replace("|", "\\|"))
        elif t == "tr" and self._cur_row:
            self.rows.append(self._cur_row)
            self._cur_row = []

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cur_cell.append(data)


def html_table_to_markdown(html: str) -> str:
    """Convert simple HTML tables to GFM pipe tables, keeping HTML <table> if cells are merged."""
    safe_html = sanitize_html_outside_code(html)
    parser = _SimpleHtmlTableParser()
    parser.feed(safe_html)
    parser.close()

    if parser.has_merged_cells or not parser.rows:
        return safe_html.strip()

    col_count = max(len(r) for r in parser.rows)
    if col_count == 0:
        return safe_html.strip()

    norm_rows = [r + [""] * (col_count - len(r)) for r in parser.rows]
    out = [
        "| " + " | ".join(norm_rows[0]) + " |",
        "| " + " | ".join(["---"] * col_count) + " |",
    ]
    for row in norm_rows[1:]:
        out.append("| " + " | ".join(row) + " |")
    return sanitize_html_outside_code("\n".join(out))


def collapse_vlm_repetition(text: str, max_consecutive: int = 3) -> str:
    """Detect and truncate runaway repetitive line or phrase loops produced by VLMs."""
    if not text:
        return text

    lines = text.splitlines()
    filtered: list[str] = []
    last_norm: str | None = None
    repeat_count = 0

    for line in lines:
        norm = line.strip()
        if len(norm) >= 60:
            line = re.sub(r"(.{12,}?)\1{4,}", r"\1 [반복 출력 차단됨]", line)
            norm = line.strip()

        if norm and norm == last_norm:
            repeat_count += 1
            effective_max = (
                max_consecutive
                if (len(norm) >= 10 and re.search(r"\w", norm))
                else max(12, max_consecutive * 4)
            )
            if repeat_count == effective_max:
                filtered.append("[반복 출력 감지 및 차단됨]")
            if repeat_count >= effective_max:
                continue
        else:
            last_norm = norm
            repeat_count = 1
        filtered.append(line)

    return "\n".join(filtered)


def _escape_generics_in_prose(segment: str) -> str:
    """Escape nested, array, and wildcard generics while keeping allowed HTML tags and comments."""
    placeholders: list[str] = []
    allowed_re = re.compile(
        r"(<!--[\s\S]*?-->|</?(?:"
        + "|".join(sorted(ALLOWED_HTML_TAG_NAMES))
        + r")(?:\s+[^<>]*)?/?>)",
        re.IGNORECASE,
    )

    def stash(m: re.Match[str]) -> str:
        idx = len(placeholders)
        placeholders.append(m.group(0))
        return f"\x00HTML{idx}\x00"

    work = allowed_re.sub(stash, segment)

    # Iteratively replace innermost <...> generic expressions using sentinel tokens so outer generics match cleanly
    inner_generic_re = re.compile(r"<([a-zA-Z?][a-zA-Z0-9_,\s.\[\]?&\\\x00-]*)>")
    for _ in range(8):
        new_work = inner_generic_re.sub("\x00LT\x00\\1\x00GT\x00", work)
        if new_work == work:
            break
        work = new_work

    work = work.replace("\x00LT\x00", r"\<").replace("\x00GT\x00", r"\>")
    for idx, original in enumerate(placeholders):
        work = work.replace(f"\x00HTML{idx}\x00", original)
    return work


_CODE_SPAN_RE = re.compile(
    r"(?P<fence>`{3,})[^\n]*\n[\s\S]*?\n(?P=fence)(?=\s*(?:\n|$))"
    r"|``(?:(?!``)[^\n])+``"
    r"|`[^`\n]+`"
)


def wrap_fenced_code(code: str, info: str = "") -> str:
    """Wrap code in a backtick fence strictly longer than any backtick run inside code."""
    runs = re.findall(r"`{3,}", code)
    fence_len = max(3, max((len(r) for r in runs), default=2) + 1)
    fence = "`" * fence_len
    return f"{fence}{info}\n{code}\n{fence}"


_DANGEROUS_HTML_TAGS = {"script", "iframe", "object", "embed", "applet", "base", "meta", "link", "form"}
_URI_ATTR_NAMES = {"href", "src", "action", "formaction", "xlink:href", "poster", "data"}
_HTML_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)\b([^<>]*)>")
_HTML_ATTR_RE = re.compile(
    r"""(\s+)([a-zA-Z_:][a-zA-Z0-9_.:-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?"""
)
_DANGEROUS_URI_PREFIXES = ("javascript:", "vbscript:", "data:text/html")


def _sanitize_html_segment(segment: str) -> str:
    """Strip inline HTML event handlers, dangerous URIs, and active script/embed tags in a non-code segment."""

    def _clean_tag(match: re.Match[str]) -> str:
        slash, tag_name, attrs = match.group(1), match.group(2), match.group(3)
        tag_low = tag_name.lower()
        if tag_low in _DANGEROUS_HTML_TAGS:
            return rf"\<{slash}{tag_name}{attrs}\>"
        if not attrs:
            return match.group(0)

        parts: list[str] = []
        pos = 0
        for am in _HTML_ATTR_RE.finditer(attrs):
            if am.start() > pos:
                parts.append(attrs[pos : am.start()])
            pos = am.end()

            attr_name = am.group(2)
            attr_low = attr_name.lower()
            val = (
                am.group(3)
                if am.group(3) is not None
                else (am.group(4) if am.group(4) is not None else (am.group(5) or ""))
            )

            # Drop all inline event handlers (onerror, onclick, onload, onmouseover, etc.)
            if re.fullmatch(r"on[a-z0-9_]+", attr_low):
                continue

            if attr_low in _URI_ATTR_NAMES:
                decoded = html_lib.unescape(val)
                norm = re.sub(r"[\x00-\x20]+", "", decoded).lower()
                if norm.startswith(_DANGEROUS_URI_PREFIXES):
                    continue

            if attr_low == "style":
                decoded = html_lib.unescape(val)
                if re.search(r"(?:expression\s*\(|javascript\s*:|vbscript\s*:)", decoded, re.IGNORECASE):
                    continue

            parts.append(am.group(0))

        if pos < len(attrs):
            parts.append(attrs[pos:])
        return f"<{slash}{tag_name}{''.join(parts)}>"

    return _HTML_TAG_RE.sub(_clean_tag, segment)


def sanitize_html_outside_code(text: str) -> str:
    """Sanitize HTML event attributes and dangerous tags outside fenced/inline code blocks."""
    if not text or "<" not in text:
        return text
    out: list[str] = []
    pos = 0
    for m in _CODE_SPAN_RE.finditer(text):
        if m.start() > pos:
            out.append(_sanitize_html_segment(text[pos : m.start()]))
        out.append(m.group(0))
        pos = m.end()
    if pos < len(text):
        out.append(_sanitize_html_segment(text[pos:]))
    return "".join(out)


def escape_generics_outside_code(text: str) -> str:
    """Escape generic angle-bracket types outside fenced code blocks (3+ backticks) and inline code spans."""
    out: list[str] = []
    pos = 0
    for m in _CODE_SPAN_RE.finditer(text):
        if m.start() > pos:
            out.append(_escape_generics_in_prose(text[pos : m.start()]))
        out.append(m.group(0))
        pos = m.end()
    if pos < len(text):
        out.append(_escape_generics_in_prose(text[pos:]))
    return "".join(out)


def _is_code_caption_only(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) != 1:
        return False
    line = lines[0]
    if re.match(r"^(코드|표|그림)\s+\S+", line) and not any(ch in line for ch in "{}();=<>[]#"):
        return len(line) <= 60
    return False


def _extract_book_page(
    number_candidates: list[tuple[str, list[int | float] | None]],
    page_height: int | None,
) -> str | None:
    for raw, bbox in number_candidates:
        if page_height and page_height > 0 and bbox and len(bbox) == 4:
            y_mid = (float(bbox[1]) + float(bbox[3])) / 2.0
            if not (y_mid <= page_height * 0.22 or y_mid >= page_height * 0.78):
                continue
        m = re.search(r"\d+", raw)
        if m:
            num = m.group(0).lstrip("0")
            return num or "0"
    return None


def _is_valid_crop_box(
    src_img: Image.Image | None,
    bbox: list[int | float] | None,
    min_image_px: int,
) -> bool:
    if src_img is None or not bbox or len(bbox) != 4:
        return False
    try:
        w_img, h_img = src_img.size
        x1, y1, x2, y2 = [int(round(v)) for v in bbox]
        x1 = max(0, min(w_img, x1))
        y1 = max(0, min(h_img, y1))
        x2 = max(0, min(w_img, x2))
        y2 = max(0, min(h_img, y2))
        return (x2 - x1) >= min_image_px and (y2 - y1) >= min_image_px
    except Exception:
        return False


def _build_cropped_image_filename(
    safe_prefix: str,
    pdf_page: int,
    book_page: str | None,
    sub_page: str | None,
    img_index: int,
    total_valid_images: int,
    used_names: set[str] | None = None,
) -> str:
    """Build p{pdf_page:04d}[_b{book_page:04d}][_{sub_page}][_{img_index:02d}].jpg filename."""
    parts = [f"p{pdf_page:04d}"]
    if book_page and book_page.isdigit():
        parts.append(f"b{int(book_page):04d}")
    elif sub_page:
        parts.append(sub_page)

    def _make(p: list[str]) -> str:
        stem = "_".join(p)
        if total_valid_images > 1:
            stem = f"{stem}_{img_index:02d}"
        return f"{safe_prefix}{stem}.jpg"

    fname = _make(parts)
    if used_names is not None and fname in used_names:
        if sub_page and sub_page not in parts:
            parts.append(sub_page)
            fname = _make(parts)
        extra = 2
        while fname in used_names:
            fname = _make(parts + [str(extra)])
            extra += 1
    if used_names is not None:
        used_names.add(fname)
    return fname


def _crop_block_image(
    src_img: Image.Image | None,
    bbox: list[int | float] | None,
    images_dir: Path,
    filename: str,
    min_image_px: int,
) -> Path | None:
    if src_img is None or not bbox or len(bbox) != 4:
        return None
    try:
        w_img, h_img = src_img.size
        x1, y1, x2, y2 = [int(round(v)) for v in bbox]
        x1 = max(0, min(w_img, x1))
        y1 = max(0, min(h_img, y1))
        x2 = max(0, min(w_img, x2))
        y2 = max(0, min(h_img, y2))
        if (x2 - x1) < min_image_px or (y2 - y1) < min_image_px:
            return None
        images_dir.mkdir(parents=True, exist_ok=True)
        dst = images_dir / filename
        src_img.crop((x1, y1, x2, y2)).convert("RGB").save(dst, format="JPEG", quality=92)
        return dst
    except (Image.DecompressionBombError, OSError):
        return None


def blocks_to_page_result(
    blocks: list[dict[str, Any]],
    pdf_page: int,
    source_image_path: Path | None,
    images_dir: Path,
    image_prefix: str = "",
    min_image_px: int = 80,
    sub_page: str | None = None,
    source_image: Image.Image | None = None,
    used_image_names: set[str] | None = None,
) -> PageRenderResult:
    """Convert PaddleOCRVL parsing_res_list blocks into clean Markdown and extract book_page."""
    number_candidates: list[tuple[str, list[int | float] | None]] = []
    rendered_chunks: list[str] = []
    img_counter = 0
    safe_prefix = f"{safe_asset_prefix(image_prefix)}_" if image_prefix else ""

    src_img: Image.Image | None = source_image
    owns_src_img = False
    page_height: int | None = src_img.height if src_img is not None else None
    if src_img is None and source_image_path is not None and source_image_path.exists():
        try:
            src_img = Image.open(source_image_path)
            owns_src_img = True
            page_height = src_img.height
        except (Image.DecompressionBombError, OSError):
            src_img = None
            page_height = None

    try:
        # First pass: collect page number candidates and count valid croppable images up front
        total_valid_images = 0
        for blk in blocks:
            label = str(blk.get("block_label", "text")).strip()
            if label == "number":
                content = str(blk.get("block_content", "") or "").strip()
                if content:
                    number_candidates.append((content, blk.get("block_bbox")))
            elif label in ("image", "chart"):
                if _is_valid_crop_box(src_img, blk.get("block_bbox"), min_image_px):
                    total_valid_images += 1

        book_page = _extract_book_page(number_candidates, page_height)

        for blk in blocks:
            label = str(blk.get("block_label", "text")).strip()
            content = str(blk.get("block_content", "") or "").strip()
            bbox = blk.get("block_bbox")

            if label == "number" or label in IGNORED_LABELS:
                continue

            if label == "doc_title":
                if content:
                    rendered_chunks.append(f"# {escape_generics_outside_code(content.replace(chr(10), ' '))}")
            elif label == "paragraph_title":
                if content:
                    rendered_chunks.append(f"## {escape_generics_outside_code(content.replace(chr(10), ' '))}")
            elif label == "algorithm":
                raw_code = str(blk.get("block_content", "") or "").strip("\n")
                if raw_code:
                    if _is_code_caption_only(raw_code):
                        rendered_chunks.append(f"*{raw_code.strip()}*")
                    else:
                        cleaned_code = collapse_vlm_repetition(raw_code)
                        rendered_chunks.append(wrap_fenced_code(cleaned_code))
            elif label == "table":
                if content:
                    rendered_chunks.append(html_table_to_markdown(content))
            elif label in ("image", "chart"):
                if not _is_valid_crop_box(src_img, bbox, min_image_px):
                    continue
                img_counter += 1
                fname = _build_cropped_image_filename(
                    safe_prefix=safe_prefix,
                    pdf_page=pdf_page,
                    book_page=book_page,
                    sub_page=sub_page,
                    img_index=img_counter,
                    total_valid_images=total_valid_images,
                    used_names=used_image_names,
                )
                saved = _crop_block_image(
                    src_img,
                    bbox,
                    images_dir,
                    fname,
                    min_image_px=min_image_px,
                )
                if saved is not None:
                    rendered_chunks.append(f"![Image](./images/{saved.name})")
            elif label == "figure_title":
                if content:
                    rendered_chunks.append(f"*{escape_generics_outside_code(content)}*")
            elif label in ("footnote", "vision_footnote"):
                if content:
                    cleaned = escape_generics_outside_code(collapse_vlm_repetition(content))
                    rendered_chunks.append(f"> {cleaned}")
            else:
                if content:
                    cleaned = escape_generics_outside_code(collapse_vlm_repetition(content))
                    rendered_chunks.append(cleaned)
    finally:
        if owns_src_img and src_img is not None:
            src_img.close()

    page_md = sanitize_html_outside_code("\n\n".join(c for c in rendered_chunks if c.strip()).strip())
    return PageRenderResult(
        pdf_page=pdf_page,
        book_page=book_page,
        markdown=page_md,
        sub_page=sub_page,
    )


def _normalize_header_footer_template(line: str) -> str:
    s = line.strip()
    s = re.sub(r"\d+", "#", s)
    s = re.sub(r"\s+", " ", s)
    return s.lower()


def _parse_header_footer_page_num(line: str) -> str | None:
    s = line.strip()
    # Standalone number or "<title> <num>" / "<num> <title>" in short running header/footer
    if len(s) > 90:
        return None
    if re.fullmatch(r"\d{1,4}", s):
        return s.lstrip("0") or "0"
    m_end = re.match(r"^.{2,75}?\s+(\d{1,4})$", s)
    if m_end and not s.endswith("."):
        return m_end.group(1).lstrip("0") or "0"
    m_start = re.match(r"^(\d{1,4})\s+.{2,75}$", s)
    if m_start and not s.endswith("."):
        return m_start.group(1).lstrip("0") or "0"
    return None


def clean_digital_pages(raw_pages: list[tuple[int, str]]) -> list[PageRenderResult]:
    """Strip repeating running headers/footers and extract book_page from digital PDF text pages."""
    top_counts: collections.Counter[str] = collections.Counter()
    bot_counts: collections.Counter[str] = collections.Counter()

    split_lines_map: dict[int, list[str]] = {}
    for pno, raw in raw_pages:
        lines = [ln.rstrip() for ln in raw.replace("\r\n", "\n").replace("\r", "\n").splitlines()]
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        split_lines_map[pno] = lines
        if len(lines) >= 2:
            top_counts[_normalize_header_footer_template(lines[0])] += 1
            bot_counts[_normalize_header_footer_template(lines[-1])] += 1

    results: list[PageRenderResult] = []
    for pno, _ in raw_pages:
        lines = list(split_lines_map[pno])
        book_page: str | None = None

        if len(lines) >= 2:
            top_line = lines[0].strip()
            top_tpl = _normalize_header_footer_template(top_line)
            top_num = _parse_header_footer_page_num(top_line)
            if (top_counts[top_tpl] >= 2 and len(top_line) <= 90) or top_num is not None:
                if top_num is not None:
                    book_page = top_num
                lines.pop(0)

        if len(lines) >= 2:
            bot_line = lines[-1].strip()
            bot_tpl = _normalize_header_footer_template(bot_line)
            bot_num = _parse_header_footer_page_num(bot_line)
            if (bot_counts[bot_tpl] >= 2 and len(bot_line) <= 90) or bot_num is not None:
                if book_page is None and bot_num is not None:
                    book_page = bot_num
                lines.pop()

        body = "\n".join(lines).strip()
        results.append(
            PageRenderResult(
                pdf_page=pno,
                book_page=book_page,
                markdown=sanitize_html_outside_code(escape_generics_outside_code(body)),
            )
        )
    return results


def _format_page_marker(page: PageRenderResult) -> str:
    page_label = f"{page.pdf_page} ({page.sub_page})" if (page.sub_page and not page.book_page) else str(page.pdf_page)
    if page.book_page:
        return f"<!-- page: {page.pdf_page} | book_page: {page.book_page} -->"
    return f"<!-- page: {page_label} -->"


def _is_unfinished_prose(block: str) -> bool:
    s = block.rstrip()
    if not s:
        return False
    if s.startswith(("#", ">", "-", "*", "+", "|", "```", "<table", "<div", "![", "<!--")):
        return False
    if s.endswith(("```", "</table>", "-->")):
        return False
    if re.match(r"^\d+\.\s", s):
        return False
    # Short single-line unpunctuated text is likely a heading/title in a digital PDF, not mid-sentence prose
    if "\n" not in s and len(s) <= 45:
        return False
    if SENTENCE_END_RE.search(s):
        return False
    return True


def _is_continuation_prose(block: str) -> bool:
    s = block.lstrip()
    if not s:
        return False
    if s.startswith(("#", ">", "-", "*", "+", "|", "```", "<table", "<div", "![", "<!--")):
        return False
    if re.match(r"^\d+\.\s", s):
        return False
    return True


def _split_blocks(md: str) -> list[str]:
    """Split markdown into top-level blocks without splitting inside dynamic-length fenced code or HTML tables."""
    lines = md.splitlines()
    blocks: list[str] = []
    cur: list[str] = []
    fence_len = 0
    in_html_table = False

    for line in lines:
        stripped = line.strip()
        if fence_len == 0:
            m_open = re.match(r"^(`{3,})", stripped)
            if m_open:
                fence_len = len(m_open.group(1))
                cur.append(line)
                continue
        else:
            if re.fullmatch(r"`{" + str(fence_len) + r",}", stripped):
                fence_len = 0
            cur.append(line)
            continue

        if "<table" in stripped.lower():
            in_html_table = True
        if in_html_table:
            cur.append(line)
            if "</table>" in stripped.lower():
                in_html_table = False
            continue
        if stripped == "":
            if cur:
                blocks.append("\n".join(cur).strip())
                cur = []
            continue
        cur.append(line)
    if cur:
        blocks.append("\n".join(cur).strip())
    return [b for b in blocks if b]


def _is_fenced_code_block(block: str) -> bool:
    lines = block.strip().splitlines()
    if len(lines) < 2:
        return False
    m_open = re.match(r"^(`{3,})", lines[0].strip())
    if not m_open:
        return False
    return re.fullmatch(r"`{" + str(len(m_open.group(1))) + r",}", lines[-1].strip()) is not None


def _is_pipe_table_block(block: str) -> bool:
    lines = [ln.strip() for ln in block.strip().splitlines() if ln.strip()]
    return len(lines) >= 2 and all(ln.startswith("|") and ln.endswith("|") for ln in lines[:2])


def _is_pipe_separator_line(line: str) -> bool:
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c) is not None for c in cells)


def _is_html_table_block(block: str) -> bool:
    s = block.strip().lower()
    return s.startswith("<table") and s.endswith("</table>")


def _merge_html_tables(prev_table: str, next_table: str) -> str:
    prev_body = re.sub(r"\s*(?:</tbody>\s*)?</table>\s*$", "", prev_table.strip(), flags=re.IGNORECASE)
    next_inner = re.sub(r"^\s*<table\b[^>]*>\s*(?:<tbody\b[^>]*>\s*)?", "", next_table.strip(), flags=re.IGNORECASE)
    next_inner = re.sub(r"\s*(?:</tbody>\s*)?</table>\s*$", "", next_inner, flags=re.IGNORECASE)

    prev_first_tr = re.search(r"<tr\b[^>]*>[\s\S]*?</tr>", prev_table, flags=re.IGNORECASE)
    next_first_tr = re.match(r"^\s*(<tr\b[^>]*>[\s\S]*?</tr>)\s*", next_inner, flags=re.IGNORECASE)
    if prev_first_tr and next_first_tr:
        norm_p = re.sub(r"\s+", " ", prev_first_tr.group(0)).strip().lower()
        norm_n = re.sub(r"\s+", " ", next_first_tr.group(1)).strip().lower()
        if norm_p == norm_n:
            next_inner = next_inner[next_first_tr.end() :]

    closing = "</tbody></table>" if "<tbody" in prev_table.lower() else "</table>"
    return f"{prev_body}\n{next_inner}\n{closing}"


def _is_image_block(block: str) -> bool:
    return re.fullmatch(r"!\[[^\]]*\]\([^)]+\)", block.strip()) is not None


def _short_page_label(page: PageRenderResult | None) -> str:
    if page is None:
        return "이전 페이지"
    if page.book_page:
        return f"{page.book_page}쪽"
    if page.sub_page:
        return f"PDF {page.pdf_page}쪽({page.sub_page})"
    return f"PDF {page.pdf_page}쪽"


def merge_pages(pages: list[PageRenderResult], include_page_dividers: bool = False) -> str:
    """Merge per-page markdown results with page markers and cross-page paragraph/code/table joining."""
    if not pages:
        return ""

    out_blocks: list[str] = []
    prev_content_page: PageRenderResult | None = None

    for idx, page in enumerate(pages):
        marker = _format_page_marker(page)
        page_blocks = _split_blocks(page.markdown) if page.markdown.strip() else []

        if page.error:
            if idx > 0 and include_page_dividers:
                out_blocks.append("---")
            out_blocks.append(f"{marker}\n<!-- ERROR: {page.error} -->")
            continue

        if idx == 0:
            out_blocks.append(marker)
            out_blocks.extend(page_blocks)
            if page_blocks:
                prev_content_page = page
            continue

        if not page_blocks:
            if include_page_dividers:
                out_blocks.append("---")
            out_blocks.append(marker)
            continue

        prev_block = out_blocks[-1] if out_blocks else ""
        first_block = page_blocks[0]

        # 1. Cross-page fenced code block merge (preserving longest inner fence)
        if _is_fenced_code_block(prev_block) and _is_fenced_code_block(first_block):
            prev_lines = prev_block.splitlines()
            next_lines = first_block.splitlines()
            open_info = re.sub(r"^`{3,}", "", prev_lines[0].strip())
            merged_inner = "\n".join(prev_lines[1:-1] + next_lines[1:-1])
            out_blocks[-1] = wrap_fenced_code(merged_inner, info=open_info)
            if include_page_dividers:
                out_blocks.append("---")
            out_blocks.append(marker)
            out_blocks.extend(page_blocks[1:])
            prev_content_page = page
            continue

        # 2. Cross-page pipe table merge (handles both repeated headers and headerless continuations)
        if _is_pipe_table_block(prev_block) and _is_pipe_table_block(first_block):
            prev_lines = prev_block.splitlines()
            next_lines = first_block.splitlines()
            if next_lines[0].strip() == prev_lines[0].strip():
                body_rows = next_lines[2:]
            elif len(next_lines) >= 2 and _is_pipe_separator_line(next_lines[1]):
                body_rows = [next_lines[0]] + next_lines[2:]
            else:
                body_rows = next_lines
            if body_rows:
                out_blocks[-1] = "\n".join(prev_lines + body_rows)
            if include_page_dividers:
                out_blocks.append("---")
            out_blocks.append(marker)
            out_blocks.extend(page_blocks[1:])
            prev_content_page = page
            continue

        # 3. Cross-page HTML <table> merge
        if _is_html_table_block(prev_block) and _is_html_table_block(first_block):
            out_blocks[-1] = _merge_html_tables(prev_block, first_block)
            if include_page_dividers:
                out_blocks.append("---")
            out_blocks.append(marker)
            out_blocks.extend(page_blocks[1:])
            prev_content_page = page
            continue

        # 4. Cross-page unfinished paragraph merge
        if _is_unfinished_prose(prev_block) and _is_continuation_prose(first_block):
            out_blocks[-1] = f"{prev_block}\n{marker}\n{first_block}"
            if include_page_dividers and len(page_blocks) > 1:
                out_blocks.append("---")
            out_blocks.extend(page_blocks[1:])
            prev_content_page = page
            continue

        # 5. Cross-page adjacent images: preserve originals and insert continuation notice
        if _is_image_block(prev_block) and _is_image_block(first_block):
            if include_page_dividers:
                out_blocks.append("---")
            out_blocks.append(marker)
            out_blocks.append(
                f"> ⚠️ **[연속 이미지 안내]** {_short_page_label(prev_content_page)} 끝 이미지와 "
                f"{_short_page_label(page)} 시작 이미지는 하나의 표·도표가 두 페이지에 이어져 인쇄되었을 가능성이 있습니다."
            )
            out_blocks.extend(page_blocks)
            prev_content_page = page
            continue

        # Default page boundary
        if include_page_dividers:
            out_blocks.append("---")
        out_blocks.append(marker)
        out_blocks.extend(page_blocks)
        prev_content_page = page

    return sanitize_html_outside_code("\n\n".join(out_blocks).strip() + "\n")


_IMAGE_REF_RE = re.compile(r"(?:\./)?images/([^\s)\"'>]+)")


def prune_unreferenced_images(
    images_dir: Path,
    markdown: str,
    image_prefix: str = "",
    out_dir: Path | None = None,
    current_md_path: Path | None = None,
) -> int:
    """Delete stale extracted image files in images_dir not referenced by markdown or sibling .md files."""
    if not images_dir.exists() or not images_dir.is_dir():
        return 0

    referenced: set[str] = set(_IMAGE_REF_RE.findall(markdown or ""))
    if out_dir is not None and out_dir.exists():
        cur_resolved = current_md_path.resolve() if current_md_path is not None else None
        for md_file in out_dir.glob("*.md"):
            try:
                if cur_resolved is not None and md_file.resolve() == cur_resolved:
                    continue
                referenced.update(_IMAGE_REF_RE.findall(md_file.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                pass

    base_prefix = f"{safe_asset_prefix(image_prefix)}_" if image_prefix else ""
    prefix_pat = (
        re.compile(
            rf"^{re.escape(base_prefix)}(?:(?:s\d+_)?p\d{{4}}(?:_b\d+)?(?:_[LR])?(?:_\d{{2}})?|docx_(?:img_)?\d{{3}})\.[a-zA-Z0-9]+$"
        )
        if base_prefix
        else None
    )

    removed = 0
    for entry in list(images_dir.iterdir()):
        if not entry.is_file():
            continue
        if entry.name in referenced:
            continue
        if prefix_pat is not None and not prefix_pat.match(entry.name):
            continue
        try:
            entry.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def assemble_document(
    pages: list[PageRenderResult],
    title: str,
    source_name: str,
    options: ConversionOptions,
) -> str:
    """Assemble final markdown document with optional YAML frontmatter."""
    body = merge_pages(pages, include_page_dividers=options.include_page_dividers)
    if not options.include_frontmatter:
        return body

    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fm = (
        "---\n"
        f"title: {json.dumps(title, ensure_ascii=False)}\n"
        f"source: {json.dumps(source_name, ensure_ascii=False)}\n"
        f"pages: {len(pages)}\n"
        f"generated_at: {json.dumps(now_iso, ensure_ascii=False)}\n"
        "---\n\n"
    )
    return fm + body
