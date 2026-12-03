from pathlib import Path

from PIL import Image

from pdf_to_md.config import ConversionOptions
from pdf_to_md.postprocess import (
    PageRenderResult,
    assemble_document,
    blocks_to_page_result,
    clean_digital_pages,
    collapse_vlm_repetition,
    escape_generics_outside_code,
    merge_pages,
)


def test_escape_generics_handles_nested_arrays_wildcards_and_double_backticks():
    text = (
        "Nested Map<String, List<OrderLine>> and array List<String[]> and Class<? extends T>.\n"
        "Double backtick `` `x` <T> `` and single `Set<Product>` stay raw.\n"
        "```java\n"
        "Map<String, List<OrderLine>> m;\n"
        "```\n"
        "<!-- page: 3 | book_page: 10 -->\n"
        "<table><tr><td>OK</td></tr></table>"
    )
    out = escape_generics_outside_code(text)
    assert r"Map\<String, List\<OrderLine\>\>" in out
    assert r"List\<String[]\>" in out
    assert r"Class\<? extends T\>" in out
    assert "`` `x` <T> ``" in out
    assert "`Set<Product>`" in out
    assert "Map<String, List<OrderLine>> m;" in out
    assert "<!-- page: 3 | book_page: 10 -->" in out
    assert "<table><tr><td>OK</td></tr></table>" in out


def test_collapse_vlm_repetition_stops_runaway_loop():
    repeated_line = "이 문장은 무한 반복 루프 테스트 문장입니다."
    text = "정상 첫 문단입니다.\n" + "\n".join([repeated_line] * 12) + "\n다음 정상 문단."
    cleaned = collapse_vlm_repetition(text)
    assert cleaned.count(repeated_line) <= 2
    assert "정상 첫 문단입니다." in cleaned
    assert "다음 정상 문단." in cleaned


def test_collapse_vlm_repetition_preserves_nested_closing_braces_in_code():
    java_code = (
        "public enum OrderState {\n"
        "    PAYMENT_WAITING {\n"
        "        public boolean isShippingChangeable() {\n"
        "            return true;\n"
        "        }\n"
        "    }\n"
        "}"
    )
    cleaned = collapse_vlm_repetition(java_code)
    assert cleaned == java_code
    assert "[반복 출력 감지 및 차단됨]" not in cleaned


def test_blocks_to_page_result_separates_footer_checks_number_y_and_uses_dot_slash_images(tmp_path: Path):
    src_img = tmp_path / "page.png"
    Image.new("RGB", (1500, 2200), (240, 240, 240)).save(src_img)
    imgs_dir = tmp_path / "images"

    blocks = [
        {"block_label": "header", "block_content": "CHAPTER 1", "block_bbox": [50, 20, 300, 60]},
        # Mid-page number (y=1000) must NOT be mistaken for book_page
        {"block_label": "number", "block_content": "999", "block_bbox": [500, 990, 560, 1020]},
        {"block_label": "paragraph_title", "block_content": "1.3 도메인 모델", "block_bbox": [100, 100, 500, 160]},
        {"block_label": "algorithm", "block_content": "List<OrderLine> items;\nint x = 1;", "block_bbox": [100, 200, 800, 350]},
        {"block_label": "image", "block_content": "", "block_bbox": [100, 400, 140, 440]},
        {"block_label": "image", "block_content": "", "block_bbox": [100, 500, 600, 800]},
        {"block_label": "table", "block_content": "<table><tr><td>A</td><td>B</td></tr><tr><td>1</td><td>2</td></tr></table>", "block_bbox": [100, 900, 800, 1100]},
        {"block_label": "footer", "block_content": "도메인 주도 개발 시작하기", "block_bbox": [100, 2050, 500, 2100]},
        {"block_label": "number", "block_content": "027", "block_bbox": [1300, 2050, 1360, 2100]},
    ]

    res = blocks_to_page_result(
        blocks=blocks,
        pdf_page=4,
        source_image_path=src_img,
        images_dir=imgs_dir,
        image_prefix="샘플 (1)",
        min_image_px=80,
    )
    assert res.book_page == "27"
    assert "CHAPTER 1" not in res.markdown
    assert "도메인 주도 개발 시작하기" not in res.markdown
    assert "## 1.3 도메인 모델" in res.markdown
    assert "```" in res.markdown
    assert "List<OrderLine> items;" in res.markdown
    assert "| A | B |" in res.markdown
    saved = list(imgs_dir.iterdir())
    assert len(saved) == 1
    assert " " not in saved[0].name and "(" not in saved[0].name
    assert f"./images/{saved[0].name}" in res.markdown


def test_blocks_renders_code_caption_as_italic_instead_of_fence(tmp_path: Path):
    src_img = tmp_path / "page.png"
    Image.new("RGB", (800, 1000), "white").save(src_img)
    blocks = [
        {"block_label": "algorithm", "block_content": "코드 헤더의 구성", "block_bbox": [10, 10, 200, 40]},
        {"block_label": "algorithm", "block_content": '{\n  "alg": "HS256"\n}', "block_bbox": [10, 50, 200, 150]},
    ]
    res = blocks_to_page_result(blocks, pdf_page=1, source_image_path=src_img, images_dir=tmp_path / "imgs")
    assert "*코드 헤더의 구성*" in res.markdown
    assert res.markdown.count("```") == 2


def test_blocks_and_merge_handle_nested_triple_backticks_with_4_tick_fence(tmp_path: Path):
    src_img = tmp_path / "page.png"
    Image.new("RGB", (800, 1000), "white").save(src_img)
    nested_example = "마크다운 예시:\n```python\nList<String> x;\n```"
    blocks = [{"block_label": "algorithm", "block_content": nested_example, "block_bbox": [10, 10, 400, 200]}]
    res1 = blocks_to_page_result(blocks, pdf_page=1, source_image_path=src_img, images_dir=tmp_path / "imgs")
    assert res1.markdown.startswith("````\n")
    assert res1.markdown.endswith("\n````")
    assert "List<String> x;" in res1.markdown

    # Generic outside 4-tick fence is escaped, inside remains raw
    combined_check = escape_generics_outside_code(res1.markdown + "\n\n밖의 Map<String, Integer> 타입")
    assert "List<String> x;" in combined_check
    assert r"Map\<String, Integer\>" in combined_check

    # Cross-page code merge preserves 4-tick outer fence cleanly
    res2 = PageRenderResult(pdf_page=2, markdown="```\nmore()\n```")
    merged = merge_pages([res1, res2], include_page_dividers=False)
    assert "\n\n````\n" in merged
    assert "List<String> x;\n```\nmore()" in merged
    assert "\n````\n\n<!-- page: 2 -->" in merged


def test_blocks_preserves_merged_cell_html_table(tmp_path: Path):
    src_img = tmp_path / "page.png"
    Image.new("RGB", (1500, 2200), "white").save(src_img)
    blocks = [
        {
            "block_label": "table",
            "block_content": "<table><tr><td colspan='2'>Header</td></tr><tr><td>A</td><td>B</td></tr></table>",
            "block_bbox": [100, 100, 800, 300],
        }
    ]
    res = blocks_to_page_result(blocks, pdf_page=1, source_image_path=src_img, images_dir=tmp_path / "imgs", image_prefix="p001")
    assert "<table" in res.markdown
    assert "colspan" in res.markdown


def test_clean_digital_pages_strips_running_headers_and_extracts_book_page():
    raw = [
        (10, "Text Origami. :h folding 48\nFirst body line on page 48.\nSecond line."),
        (11, "Text Origami. :h folding 49\nFirst body line on page 49.\nSecond line."),
    ]
    cleaned = clean_digital_pages(raw)
    assert cleaned[0].book_page == "48"
    assert "Text Origami" not in cleaned[0].markdown
    assert "First body line on page 48." in cleaned[0].markdown
    assert cleaned[1].book_page == "49"


def test_merge_pages_cross_page_prose_code_pipe_and_html_tables():
    # Prose ending with ') ' or '다' (mid-sentence, >45 chars) MUST still join!
    p1 = PageRenderResult(
        pdf_page=1,
        book_page="26",
        markdown="온라인 쇼핑몰에서 주문을 처리할 때는 도메인 주도 설계(DDD)와 객체지향 방식을 모두 다",
    )
    p2_code = PageRenderResult(
        pdf_page=2,
        book_page="27",
        markdown="적극적으로 활용할 수 있다.\n\n```\ndef foo():\n    x = 1\n```",
    )
    p3_code = PageRenderResult(
        pdf_page=3,
        book_page="28",
        markdown="```\n    return x + 1\n```\n\n| Col1 | Col2 |\n| --- | --- |\n| a | b |",
    )
    # Headerless continuation pipe table (first row 'c | d' differs from 'Col1 | Col2')
    p4_table = PageRenderResult(
        pdf_page=4,
        book_page="29",
        markdown="| c | d |\n| --- | --- |\n| e | f |",
    )
    p5_html = PageRenderResult(
        pdf_page=5,
        sub_page="L",
        markdown="<table><tr><td colspan='2'>H</td></tr><tr><td>1</td><td>2</td></tr></table>",
    )
    p6_html = PageRenderResult(
        pdf_page=5,
        sub_page="R",
        markdown="<table><tr><td colspan='2'>H</td></tr><tr><td>3</td><td>4</td></tr></table>",
    )

    merged = merge_pages([p1, p2_code, p3_code, p4_table, p5_html, p6_html], include_page_dividers=True)
    assert "모두 다\n<!-- page: 2 | book_page: 27 -->\n적극적으로 활용할 수 있다." in merged
    assert "def foo():\n    x = 1\n    return x + 1" in merged
    # Pipe table has only ONE separator row, not two!
    assert "| a | b |\n| c | d |\n| e | f |" in merged
    assert merged.count("| --- | --- |") == 1
    # HTML tables merged into a single <table> and sub_page label rendered
    assert merged.count("<table") == 1
    assert "<!-- page: 5 (R) -->" in merged
    assert "---" in merged

    full_doc = assemble_document(
        [p1, p2_code],
        title='도메인 "모델" \\ 가이드',
        source_name='도메인 "원본".pdf',
        options=ConversionOptions(include_frontmatter=True, include_page_dividers=True),
    )
    assert full_doc.startswith("---\n")
    assert r'title: "도메인 \"모델\" \\ 가이드"' in full_doc


def test_sanitize_html_strips_event_handlers_and_preserves_code(tmp_path: Path):
    from pdf_to_md.postprocess import sanitize_html_outside_code

    raw = (
        '<img src="x.png" onerror="alert(1)" alt="on error safe">\n'
        '<a href="javascript:alert(2)" onclick=evil()>Click</a>\n'
        '<script>alert(3)</script>\n'
        'Inline code `<img src="x" onerror="alert(4)">` stays intact.\n'
        "```html\n"
        '<button onclick="doWork()">OK</button>\n'
        "```\n"
    )
    cleaned = sanitize_html_outside_code(raw)
    assert 'onerror="alert(1)"' not in cleaned
    assert 'alt="on error safe"' in cleaned
    assert "javascript:alert(2)" not in cleaned
    assert "onclick=evil()" not in cleaned
    assert r"\<script\>" in cleaned
    assert '`<img src="x" onerror="alert(4)">`' in cleaned
    assert '<button onclick="doWork()">OK</button>' in cleaned

    # Merged-cell HTML table with event handler must also be sanitized
    res = blocks_to_page_result(
        blocks=[
            {
                "block_label": "table",
                "block_content": '<table onload="evil()"><tr><td colspan="2" onclick=xss()>H</td></tr></table>',
                "block_bbox": [0, 0, 10, 10],
            }
        ],
        pdf_page=1,
        source_image_path=None,
        images_dir=tmp_path / "imgs",
    )
    assert "onload" not in res.markdown
    assert "onclick" not in res.markdown
    assert 'colspan="2"' in res.markdown


def test_blocks_to_page_result_handles_decompression_bomb_safely(monkeypatch, tmp_path: Path):
    src_img = tmp_path / "bomb.png"
    Image.new("RGB", (400, 400), "white").save(src_img)

    def raise_bomb(*a, **kw):
        raise Image.DecompressionBombError("Image size exceeds limit")

    monkeypatch.setattr("pdf_to_md.postprocess.Image.open", raise_bomb)
    res = blocks_to_page_result(
        blocks=[
            {"block_label": "image", "block_content": "", "block_bbox": [10, 10, 200, 200]},
            {"block_label": "text", "block_content": "Text preserved safely.", "block_bbox": [10, 210, 300, 260]},
        ],
        pdf_page=1,
        source_image_path=src_img,
        images_dir=tmp_path / "imgs",
    )
    assert "Text preserved safely." in res.markdown
    assert "./images/" not in res.markdown


def test_prune_unreferenced_images_respects_single_folder_siblings(tmp_path: Path):
    from pdf_to_md.postprocess import prune_unreferenced_images

    out_dir = tmp_path / "single"
    imgs = out_dir / "images"
    imgs.mkdir(parents=True)

    keep_a = imgs / "bookA_s1_p0001_01.jpg"
    stale_a = imgs / "bookA_s1_p0005_01.jpg"
    other_b = imgs / "bookB_s1_p0005_01.jpg"
    for p in (keep_a, stale_a, other_b):
        p.write_bytes(b"jpg")

    (out_dir / "bookB.md").write_text("![Image](./images/bookB_s1_p0005_01.jpg)\n", encoding="utf-8")
    new_a_md = "![Image](./images/bookA_s1_p0001_01.jpg)\n"
    md_a_path = out_dir / "bookA.md"
    md_a_path.write_text(new_a_md, encoding="utf-8")

    removed = prune_unreferenced_images(
        imgs,
        new_a_md,
        image_prefix="bookA_",
        out_dir=out_dir,
        current_md_path=md_a_path,
    )
    assert removed == 1
    assert keep_a.exists()
    assert not stale_a.exists()
    assert other_b.exists()


def test_image_naming_pdf_and_book_page_omits_01_for_single_and_handles_spreads(tmp_path: Path):
    src_img = tmp_path / "page.png"
    Image.new("RGB", (1500, 2200), "white").save(src_img)
    imgs_dir = tmp_path / "images"

    # 1. Single valid image (tiny 40x40 skipped) + book_page 94 -> p0067_b0094.jpg (no _01, no s1_)
    res_single = blocks_to_page_result(
        blocks=[
            {"block_label": "image", "block_content": "", "block_bbox": [10, 10, 50, 50]},
            {"block_label": "image", "block_content": "", "block_bbox": [100, 200, 700, 700]},
            {"block_label": "number", "block_content": "94", "block_bbox": [50, 2050, 120, 2120]},
        ],
        pdf_page=67,
        source_image_path=src_img,
        images_dir=imgs_dir,
        min_image_px=80,
    )
    assert "./images/p0067_b0094.jpg" in res_single.markdown
    assert (imgs_dir / "p0067_b0094.jpg").exists()

    # 2. Two valid images + book_page 95 -> p0068_b0095_01.jpg & p0068_b0095_02.jpg
    res_multi = blocks_to_page_result(
        blocks=[
            {"block_label": "image", "block_content": "", "block_bbox": [100, 200, 700, 600]},
            {"block_label": "chart", "block_content": "", "block_bbox": [100, 800, 700, 1200]},
            {"block_label": "number", "block_content": "95", "block_bbox": [50, 2050, 120, 2120]},
        ],
        pdf_page=68,
        source_image_path=src_img,
        images_dir=imgs_dir,
        min_image_px=80,
    )
    assert "./images/p0068_b0095_01.jpg" in res_multi.markdown
    assert "./images/p0068_b0095_02.jpg" in res_multi.markdown

    # 3. Cover page (no book_page), single image -> p0001.jpg
    res_cover = blocks_to_page_result(
        blocks=[{"block_label": "image", "block_content": "", "block_bbox": [100, 200, 700, 700]}],
        pdf_page=1,
        source_image_path=src_img,
        images_dir=imgs_dir,
        min_image_px=80,
    )
    assert "./images/p0001.jpg" in res_cover.markdown

    # 4. Spread halves without book_page -> p0004_L.jpg & p0004_R.jpg; duplicate book_page collision safe
    used: set[str] = set()
    res_l = blocks_to_page_result(
        blocks=[{"block_label": "image", "block_content": "", "block_bbox": [100, 200, 700, 700]}],
        pdf_page=4,
        source_image_path=src_img,
        images_dir=imgs_dir,
        sub_page="L",
        used_image_names=used,
    )
    res_r = blocks_to_page_result(
        blocks=[{"block_label": "image", "block_content": "", "block_bbox": [100, 200, 700, 700]}],
        pdf_page=4,
        source_image_path=src_img,
        images_dir=imgs_dir,
        sub_page="R",
        used_image_names=used,
    )
    assert "./images/p0004_L.jpg" in res_l.markdown
    assert "./images/p0004_R.jpg" in res_r.markdown

    used_dup: set[str] = set()
    dup_l = blocks_to_page_result(
        blocks=[
            {"block_label": "image", "block_content": "", "block_bbox": [100, 200, 700, 700]},
            {"block_label": "number", "block_content": "50", "block_bbox": [50, 2050, 120, 2120]},
        ],
        pdf_page=20,
        source_image_path=src_img,
        images_dir=imgs_dir,
        sub_page="L",
        used_image_names=used_dup,
    )
    dup_r = blocks_to_page_result(
        blocks=[
            {"block_label": "image", "block_content": "", "block_bbox": [100, 200, 700, 700]},
            {"block_label": "number", "block_content": "50", "block_bbox": [50, 2050, 120, 2120]},
        ],
        pdf_page=20,
        source_image_path=src_img,
        images_dir=imgs_dir,
        sub_page="R",
        used_image_names=used_dup,
    )
    assert "./images/p0020_b0050.jpg" in dup_l.markdown
    assert "./images/p0020_b0050_R.jpg" in dup_r.markdown


def test_merge_pages_inserts_continuation_notice_for_adjacent_cross_page_images():
    p1 = PageRenderResult(
        pdf_page=67,
        book_page="94",
        markdown="본문 설명입니다.\n\n![Image](./images/p0067_b0094.jpg)",
    )
    p2 = PageRenderResult(
        pdf_page=68,
        book_page="95",
        markdown="![Image](./images/p0068_b0095.jpg)\n\n다음 설명입니다.",
    )
    p3 = PageRenderResult(
        pdf_page=69,
        book_page="96",
        markdown="![Image](./images/p0069_b0096.jpg)",
    )
    merged = merge_pages([p1, p2, p3], include_page_dividers=False)
    assert "[연속 이미지 안내]" in merged
    assert "94쪽 끝 이미지와 95쪽 시작 이미지" in merged
    # Between p2 (ends with text) and p3 (starts with image), NO second notice should appear
    assert merged.count("[연속 이미지 안내]") == 1
    assert "![Image](./images/p0067_b0094.jpg)" in merged
    assert "![Image](./images/p0068_b0095.jpg)" in merged
