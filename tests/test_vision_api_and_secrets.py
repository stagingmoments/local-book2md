import http.server
import json
import socketserver
import threading
from pathlib import Path

import pytest
from PIL import Image
from PySide6 import QtWidgets

from pdf_to_md.checkpoint import compute_job_fingerprint
from pdf_to_md.config import AppSettings, ConversionOptions, load_app_settings
from pdf_to_md.gui import EngineSettingsDialog
from pdf_to_md.pipeline import ConversionJobRunner
from pdf_to_md.secret_store import protect_secret, unprotect_secret
from pdf_to_md.vision_api_backend import (
    OpenAiCompatibleVisionBackend,
    check_vision_api_connection,
)


def test_dpapi_secret_store_roundtrip_and_tamper_rejection():
    assert protect_secret("") == ""
    assert unprotect_secret("") == ""

    secret = "sk-test-한글키-12345!@#"
    token = protect_secret(secret)
    assert token.startswith("dpapi:")
    assert secret not in token
    assert unprotect_secret(token) == secret

    # Tampered ciphertext or invalid prefix must raise ValueError
    with pytest.raises(ValueError):
        unprotect_secret("plain:not-dpapi")
    with pytest.raises(ValueError):
        unprotect_secret("dpapi:AAAA")


class _MockVisionServer:
    """In-process OpenAI-compatible HTTP server for deterministic Vision API tests."""

    def __init__(self, expected_token: str = "secret-tok", fail_first_429: bool = False) -> None:
        self.expected_token = expected_token
        self.fail_first_429 = fail_first_429
        self.chat_calls = 0
        self.last_auth = ""
        self._httpd: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> str:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                if self.path == "/v1/models":
                    auth = self.headers.get("Authorization", "")
                    parent.last_auth = auth
                    if parent.expected_token and auth != f"Bearer {parent.expected_token}":
                        self.send_response(401)
                        self.end_headers()
                        return
                    body = json.dumps({"data": [{"id": "qwen2.5vl:7b"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path == "/v1/chat/completions":
                    length = int(self.headers.get("Content-Length", "0"))
                    req_body = json.loads(self.rfile.read(length).decode("utf-8"))
                    parent.chat_calls += 1
                    parent.last_auth = self.headers.get("Authorization", "")
                    if parent.fail_first_429 and parent.chat_calls == 1:
                        self.send_response(429)
                        self.end_headers()
                        self.wfile.write(b'{"error": "rate_limit"}')
                        return

                    # Verify image_url data URI was sent
                    user_content = req_body["messages"][1]["content"]
                    assert any(p.get("type") == "image_url" and "data:image/png;base64," in p["image_url"]["url"] for p in user_content)

                    md_reply = (
                        "```markdown\n"
                        "<!-- book_page: 94 -->\n"
                        "## 4.1 LLM 파이프라인\n\n"
                        "본문 Map<String, Integer> 설명입니다.\n"
                        "```"
                    )
                    resp = {"choices": [{"message": {"content": md_reply}}]}
                    body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{port}/v1"

    def __exit__(self, *args) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()


def test_vision_api_connection_retry_cancel_and_pipeline_e2e(monkeypatch, tmp_path: Path):
    img_dir = tmp_path / "api_book"
    img_dir.mkdir()
    im = Image.new("RGB", (600, 900), "white")
    for x in range(100, 350):
        for y in range(100, 350):
            im.putpixel((x, y), (30, 30, 30))
    im.save(img_dir / "p1.png")

    # Ensure WSL engine is NEVER touched when ocr_backend == "vision_api"
    monkeypatch.setattr(
        "pdf_to_md.pipeline.WslEngineManager",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("WSL must not start in vision_api mode")),
    )

    with _MockVisionServer(expected_token="secret-tok", fail_first_429=True) as base_url:
        ok_bad, msg_bad = check_vision_api_connection(base_url, "qwen2.5vl:7b", api_key="wrong")
        assert ok_bad is False and "401" in msg_bad

        ok_good, msg_good = check_vision_api_connection(base_url, "qwen2.5vl:7b", api_key="secret-tok")
        assert ok_good is True and "연결 성공" in msg_good

        # Cancel event aborts immediately
        cancel_ev = threading.Event()
        cancel_ev.set()
        backend = OpenAiCompatibleVisionBackend(base_url=base_url, model="qwen2.5vl:7b", api_key="secret-tok")
        with pytest.raises(InterruptedError):
            backend.process_page(img_dir / "p1.png", 1, ConversionOptions(), cancel_event=cancel_ev)

        # Full ConversionJobRunner E2E (also exercises 429 retry on attempt 1 -> success on attempt 2)
        opts = ConversionOptions(
            ocr_backend="vision_api",
            vision_api_base_url=base_url,
            vision_api_model="qwen2.5vl:7b",
            vision_api_key="secret-tok",
            include_frontmatter=False,
            cache_dir=tmp_path / "cache",
            temp_dir=tmp_path / "temp",
        )
        summary = ConversionJobRunner().convert_file(img_dir, opts)
        assert summary.error is None
        assert summary.failed_pages == []
        assert summary.processed_pages == 1
        assert summary.output_md is not None
        text = summary.output_md.read_text(encoding="utf-8")
        assert "<!-- page: 1 | book_page: 94 -->" in text
        assert "## 4.1 LLM 파이프라인" in text
        assert r"Map\<String, Integer\>" in text
        assert "```markdown" not in text

    # Fingerprint differs between local_wsl and vision_api, and ignores secret key
    fp_local = compute_job_fingerprint(img_dir, ConversionOptions(ocr_backend="local_wsl"))
    fp_api_a = compute_job_fingerprint(
        img_dir, ConversionOptions(ocr_backend="vision_api", vision_api_model="m1", vision_api_key="k1")
    )
    fp_api_b = compute_job_fingerprint(
        img_dir, ConversionOptions(ocr_backend="vision_api", vision_api_model="m1", vision_api_key="k2")
    )
    assert fp_local != fp_api_a
    assert fp_api_a == fp_api_b


def test_engine_settings_dialog_encrypts_api_key_in_settings_json(tmp_path: Path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings_path = tmp_path / "settings.json"
    dlg = EngineSettingsDialog(AppSettings(), settings_path=settings_path)
    dlg.radio_api.setChecked(True)
    dlg.edit_api_url.setText("https://api.openai.com/v1")
    dlg.edit_api_model.setText("gpt-4o-mini")
    dlg.edit_api_key.setText("sk-my-super-secret")
    dlg._on_save()

    raw_json = settings_path.read_text(encoding="utf-8")
    assert "sk-my-super-secret" not in raw_json
    assert "dpapi:" in raw_json

    reloaded = load_app_settings(settings_path, app_root=tmp_path)
    assert reloaded.ocr_backend == "vision_api"
    assert reloaded.vision_api_model == "gpt-4o-mini"
    assert unprotect_secret(reloaded.vision_api_key_dpapi) == "sk-my-super-secret"
    dlg.deleteLater()
    app.processEvents()
