import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from pdf_to_md.cli import main as cli_main
from pdf_to_md.cli import parse_page_range
from pdf_to_md.config import (
    APP_ROOT,
    DEFAULT_SAFE_OUTPUT_ROOT,
    ConversionOptions,
    resolve_output_paths,
    safe_asset_prefix,
    win_to_wsl_path,
)
from pdf_to_md.input_router import classify_pdf_pages, render_pdf_page
from pdf_to_md.ocr_client import WslPaddleOcrClient
from pdf_to_md.pipeline import ConversionJobRunner
from pdf_to_md.postprocess import clean_digital_pages
from pdf_to_md.preprocess import preprocess_page_image
from pdf_to_md.wsl_engine import WslEngineManager
from pdf_to_md.wsl_worker import run_worker_loop


def test_wsl_worker_loop_unwarp_toggle_ramdisk_and_error_recovery(tmp_path: Path):
    img_file = tmp_path / "test.png"
    Image.new("RGB", (200, 200), "white").save(img_file)
    stage_dir = tmp_path / "shm"
    stage_dir.mkdir()

    init_calls: list[bool] = []

    class FakeResult:
        json = {"res": {"width": 200, "height": 200, "parsing_res_list": [{"block_label": "text", "block_content": "ok", "block_bbox": [0, 0, 10, 10]}]}}

    class FakePipeline:
        def predict(self, target_path: str, use_doc_unwarping: bool = False):
            # Verify staged path inside stage_dir was used
            assert Path(target_path).parent == stage_dir
            assert Path(target_path).exists()
            return [FakeResult()]

    def factory(req):
        init_calls.append(bool(req.get("use_doc_unwarping")))
        return FakePipeline()

    requests = "\n".join(
        [
            json.dumps({"image_path": str(img_file), "use_doc_unwarping": False}),
            "INVALID_JSON_LINE",
            json.dumps({"image_path": str(img_file), "use_doc_unwarping": True}),
            "__QUIT__",
        ]
    )
    out_buf = io.StringIO()
    run_worker_loop(io.StringIO(requests + "\n"), out_buf, pipeline_factory=factory, stage_dir=stage_dir)

    responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert len(responses) == 3
    assert responses[0]["ok"] is True
    assert responses[1]["ok"] is False
    assert responses[2]["ok"] is True
    # Initialized once for False, re-initialized when True was requested
    assert init_calls == [False, True]
    # Stage directory cleaned up after every page
    assert list(stage_dir.iterdir()) == []


def test_ocr_client_drains_large_stderr_without_deadlock_and_times_out(monkeypatch, tmp_path: Path):
    img = tmp_path / "p.png"
    img.write_bytes(b"png")

    # 1. Child process floods 256 KB to stderr before writing 1 JSON line to stdout
    flood_code = (
        "import sys, json\n"
        "line = sys.stdin.readline()\n"
        "sys.stderr.write('X' * 262144 + '\\n')\n"
        "sys.stderr.flush()\n"
        "sys.stdout.write(json.dumps({'ok': True, 'blocks': [{'block_label': 'text', 'block_content': 'survived', 'block_bbox': [0,0,10,10]}]}) + '\\n')\n"
        "sys.stdout.flush()\n"
    )
    real_popen = subprocess.Popen

    def flood_popen(cmd, **kwargs):
        return real_popen([sys.executable, "-c", flood_code], **kwargs)

    monkeypatch.setattr("subprocess.Popen", flood_popen)
    client = WslPaddleOcrClient(ConversionOptions(page_timeout_s=10.0))
    resp = client.process_page(img, 1, ConversionOptions(page_timeout_s=10.0))
    client.close()
    assert resp["blocks"][0]["block_content"] == "survived"

    # 2. Hung child triggers TimeoutError and kills worker cleanly
    hang_code = "import time, sys; sys.stdin.readline(); time.sleep(30)"

    def hang_popen(cmd, **kwargs):
        return real_popen([sys.executable, "-c", hang_code], **kwargs)

    monkeypatch.setattr("subprocess.Popen", hang_popen)
    client2 = WslPaddleOcrClient(ConversionOptions(page_timeout_s=5.0))
    # Force a short 0.4s timeout for fast test
    opts_fast = ConversionOptions(page_timeout_s=0.1)
    # Note: process_page clamps min 5.0s, verify 5.0s or monkeypatch monotonic; 5s is fast enough or patch max
    t0_calls = [0.0, 0.2, 6.0]

    def fake_mono():
        return t0_calls.pop(0) if t0_calls else 10.0

    monkeypatch.setattr("pdf_to_md.ocr_client.time.monotonic", fake_mono)
    with pytest.raises(TimeoutError):
        client2.process_page(img, 2, opts_fast)
    assert client2._proc is None


def test_engine_rejects_foreign_model_and_cleans_up_on_timeout(monkeypatch, tmp_path: Path):
    opts = ConversionOptions(temp_dir=tmp_path / "temp")
    mgr = WslEngineManager(opts)

    class FakeHttpResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b'{"data": [{"id": "Qwen/SomeOtherModel"}]}'

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: FakeHttpResp())
    with pytest.raises(RuntimeError, match="incompatible model"):
        mgr.is_vllm_ready()

    # Verify ensure_ready calls shutdown(terminate_wsl=True) if wait_until_ready fails
    shutdown_called = []
    monkeypatch.setattr(mgr, "is_vllm_ready", lambda timeout_s=2.0: False)
    monkeypatch.setattr(mgr, "start_vllm", lambda: None)
    monkeypatch.setattr(mgr, "wait_until_ready", lambda **kw: (_ for _ in ()).throw(TimeoutError("boom")))
    monkeypatch.setattr(mgr, "shutdown", lambda terminate_wsl=True: shutdown_called.append(terminate_wsl))

    with pytest.raises(TimeoutError):
        mgr.ensure_ready()
    assert shutdown_called == [True]


def test_checkpoint_regenerates_deleted_images_and_clears_failed_jsonl(tmp_path: Path):
    img_dir = tmp_path / "스캔본 (1)"
    img_dir.mkdir()
    im = Image.new("RGB", (600, 900), "white")
    draw = ImageDraw.Draw(im)
    draw.rectangle([50, 50, 500, 500], fill=(20, 20, 20))
    im.save(img_dir / "p1.png")

    calls = []
    should_fail = True

    class FigBackend:
        def process_page(self, image_path: Path, page_number: int, options: ConversionOptions):
            calls.append(page_number)
            if should_fail:
                raise RuntimeError("First run transient error")
            return {
                "blocks": [
                    {"block_label": "image", "block_content": "", "block_bbox": [50, 50, 450, 450]},
                    {"block_label": "text", "block_content": "캡션 본문.", "block_bbox": [50, 500, 450, 600]},
                ]
            }

    single_out = tmp_path / "collected"
    opts = ConversionOptions(
        output_dir_mode="single_folder",
        output_dir=single_out,
        cache_dir=tmp_path / "cache",
        temp_dir=tmp_path / "temp",
    )
    runner = ConversionJobRunner(ocr_backend=FigBackend())

    # Run 1 fails -> failed_pages.jsonl created
    s1 = runner.convert_file(img_dir, opts)
    assert s1.failed_pages == [1]
    assert (single_out / "failed_pages.jsonl").exists()

    # Run 2 succeeds -> stale failed_pages.jsonl must be deleted and safe image created
    should_fail = False
    s2 = runner.convert_file(img_dir, opts)
    assert s2.failed_pages == []
    assert not (single_out / "failed_pages.jsonl").exists()
    imgs = list((single_out / "images").iterdir())
    assert len(imgs) == 1
    assert " " not in imgs[0].name and "(" not in imgs[0].name

    # Delete cropped image from output -> Run 3 MUST detect missing image and regenerate it!
    imgs[0].unlink()
    calls.clear()
    s3 = runner.convert_file(img_dir, opts)
    assert calls == [1]
    assert len(list((single_out / "images").iterdir())) == 1


def test_c_drive_output_redirection_and_extended_wsl_path():
    opts = ConversionOptions(output_dir_mode="beside_source", redirect_c_drive_output=True)
    out_dir, md_path, _, _ = resolve_output_paths(Path(r"C:\Users\Public\샘플책.pdf"), opts)
    assert out_dir == DEFAULT_SAFE_OUTPUT_ROOT / "샘플책_md"
    assert md_path == out_dir / "샘플책.md"

    wsl_p = win_to_wsl_path(r"\\?\D:\AI_Tools\pdf_to_markdown_app\HANDOFF_MASTER_PLAN.md")
    assert wsl_p == "/mnt/d/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md"
    assert safe_asset_prefix("도메인 주도 개발 (초판).") == "도메인_주도_개발_초판"


def test_cli_reversed_range_and_exit_code(tmp_path: Path):
    assert parse_page_range("5-2") == (2, 5)
    rc = cli_main([str(tmp_path / "nonexistent.pdf"), "--keep-engine"])
    assert rc == 1


def test_real_workspace_sample_pdfs_routing_headers_and_splitting(tmp_path: Path):
    vim_pdf = APP_ROOT / "Painless-vim.pdf"
    ddd_pdf = APP_ROOT / "페이지원본도메인주도개발시작하기.pdf"
    startup_pdf = APP_ROOT / "스타트업서비스설계는처음인데요.pdf"
    if not (vim_pdf.exists() and ddd_pdf.exists() and startup_pdf.exists()):
        pytest.skip("Sample PDFs not present in workspace")

    # 1. Painless-vim p.1 scan, p.62-63 digital + header/book_page extraction
    vim_tasks = classify_pdf_pages(vim_pdf, page_range=(62, 63))
    assert all(t.kind == "digital" for t in vim_tasks)
    cleaned = clean_digital_pages([(t.page_number, t.text) for t in vim_tasks])
    assert cleaned[1].book_page == "48"
    assert "Text Origami. :h folding 48" not in cleaned[1].markdown

    # 2. DDD p.4 2-page landscape spread splits into L and R <= 2200px
    ddd_png = render_pdf_page(ddd_pdf, 4, tmp_path / "ddd4.png", target_height_px=2600)
    with Image.open(ddd_png) as im:
        halves = preprocess_page_image(im, max_side=2200)
    assert [h[0] for h in halves] == ["L", "R"]
    assert all(max(h[1].size) <= 2200 for h in halves)

    # 3. Startup p.229 single portrait back cover stays unsplit
    st_png = render_pdf_page(startup_pdf, 229, tmp_path / "st229.png", target_height_px=2600)
    with Image.open(st_png) as im:
        single = preprocess_page_image(im, max_side=2200)
    assert len(single) == 1
    assert single[0][0] is None
