import io
from pathlib import Path

from PIL import Image, ImageDraw

from pdf_to_md.preprocess import (
    collect_image_folder,
    find_gutter_x,
    is_blank_page,
    is_double_spread,
    normalize_exif,
    preprocess_page_image,
    resize_long_side,
    split_spread,
)


def test_normalize_exif_rotates_orientation_6():
    img = Image.new("RGB", (200, 100), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, 40, 100], fill="red")

    exif = img.getexif()
    exif[274] = 6
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    buf.seek(0)
    with Image.open(buf) as loaded:
        out = normalize_exif(loaded)
        assert out.size == (100, 200)
        top_pixel = out.getpixel((50, 10))
        assert top_pixel[0] > 180 and top_pixel[1] < 80


def test_is_double_spread_threshold():
    assert is_double_spread(Image.new("RGB", (1000, 1400))) is False
    assert is_double_spread(Image.new("RGB", (1050, 1000))) is False
    assert is_double_spread(Image.new("RGB", (1150, 1000))) is True


def test_find_gutter_x_locates_white_valley_in_middle_band():
    img = Image.new("RGB", (2000, 1200), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    for y in range(100, 1100, 30):
        draw.rectangle([100, y, 880, y + 12], fill=(30, 30, 30))
        draw.rectangle([980, y, 1900, y + 12], fill=(30, 30, 30))

    gx = find_gutter_x(img)
    assert 900 <= gx <= 965

    halves = split_spread(img)
    assert len(halves) == 2
    assert halves[0].width < 1100
    assert halves[1].width < 1100


def test_resize_long_side_preserves_color_and_never_upscales():
    img = Image.new("RGB", (3000, 4000), (20, 120, 210))
    resized = resize_long_side(img, max_side=2200)
    assert resized.size == (1650, 2200)
    assert resized.mode == "RGB"
    assert resized.getpixel((100, 100)) == (20, 120, 210)

    # Small image must NOT be upscaled
    small = Image.new("RGB", (800, 1000), (10, 20, 30))
    kept = resize_long_side(small, max_side=2200)
    assert kept.size == (800, 1000)


def test_is_blank_page_and_preprocess_skips_blank_half():
    blank = Image.new("RGB", (1000, 1400), (250, 250, 248))
    assert is_blank_page(blank) is True

    spread = Image.new("RGB", (2000, 1400), (250, 250, 250))
    draw = ImageDraw.Draw(spread)
    for y in range(150, 1200, 40):
        draw.rectangle([1150, y, 1850, y + 15], fill=(20, 20, 20))

    pages = preprocess_page_image(spread, max_side=2200)
    assert len(pages) == 1
    side_tag, out_img = pages[0]
    assert side_tag == "R"
    assert max(out_img.size) <= 2200


def test_collect_image_folder_natural_sort(tmp_path: Path):
    for name in ["page_10.png", "page_2.jpg", "page_1.webp", "notes.txt", "page_20.jpeg", "sub"]:
        p = tmp_path / name
        if name == "sub":
            p.mkdir()
        else:
            p.write_bytes(b"dummy")

    collected = collect_image_folder(tmp_path)
    assert [p.name for p in collected] == [
        "page_1.webp",
        "page_2.jpg",
        "page_10.png",
        "page_20.jpeg",
    ]


def test_preprocess_landscape_no_split_and_rtl_spread_order():
    # Landscape 16:9 slide with distinct left (red) and right (blue) marks
    spread = Image.new("RGB", (2000, 1125), (250, 250, 250))
    draw = ImageDraw.Draw(spread)
    draw.rectangle([150, 200, 750, 900], fill=(200, 30, 30))
    draw.rectangle([1250, 200, 1850, 900], fill=(30, 30, 200))

    # auto_split_spreads=False keeps landscape slide intact as a single image
    single_pages = preprocess_page_image(spread, max_side=2200, auto_split_spreads=False)
    assert len(single_pages) == 1
    assert single_pages[0][0] is None
    assert single_pages[0][1].size == (2000, 1125)

    # right_to_left=True returns right half (blue) first, then left half (red)
    rtl_pages = preprocess_page_image(spread, max_side=2200, auto_split_spreads=True, right_to_left=True)
    assert [tag for tag, _ in rtl_pages] == ["R", "L"]
    r_px = rtl_pages[0][1].getpixel((rtl_pages[0][1].width // 2, 500))
    l_px = rtl_pages[1][1].getpixel((rtl_pages[1][1].width // 2, 500))
    assert r_px[2] > r_px[0]
    assert l_px[0] > l_px[2]
