from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from pdf_to_md.config import ConversionOptions

VISION_API_PRESETS: dict[str, tuple[str, str, str]] = {
    "ollama": ("Ollama (로컬 무료)", "http://127.0.0.1:11434/v1", "qwen2.5vl:7b"),
    "lmstudio": ("LM Studio (로컬 무료)", "http://127.0.0.1:1234/v1", "qwen2.5-vl-7b-instruct"),
    "openai": ("OpenAI API", "https://api.openai.com/v1", "gpt-4o-mini"),
    "gemini": ("Google Gemini (OpenAI 호환)", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash"),
}

_VISION_SYSTEM_PROMPT = (
    "You are an accurate document OCR transcription assistant. "
    "Transcribe the provided scanned book page faithfully into clean GitHub-Flavored Markdown.\n"
    "Rules:\n"
    "1. Preserve original language (Korean/English/etc.), headings (# / ##), lists, GFM pipe tables, and fenced code blocks.\n"
    "2. Omit repeating running headers/footers.\n"
    "3. If a printed page number is clearly visible in the top or bottom margin, output ONLY `<!-- book_page: N -->` on the very first line.\n"
    "4. Do NOT fabricate text, bounding box coordinates, or image file links. If a diagram/figure appears, preserve its visible caption or briefly note `[그림/도표: <보이는 제목>]`.\n"
    "5. Output Markdown directly without wrapping the whole response in a ```markdown code block."
)

_OUTER_MD_FENCE_RE = re.compile(r"^\s*```(?:markdown|md)?\s*\n([\s\S]*?)\n```\s*$", re.IGNORECASE)
_BOOK_PAGE_TAG_RE = re.compile(r"^\s*<!--\s*book_page\s*:\s*(\d+)\s*-->\s*\n?", re.IGNORECASE)
_RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504}


def _mime_for_image(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    return "image/png"


def _parse_vision_markdown_to_blocks(raw_text: str) -> list[dict[str, Any]]:
    """Strip accidental outer ```markdown wrapper and extract optional <!-- book_page: N --> tag."""
    text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    m_fence = _OUTER_MD_FENCE_RE.match(text)
    if m_fence:
        text = m_fence.group(1).strip()

    blocks: list[dict[str, Any]] = []
    m_bp = _BOOK_PAGE_TAG_RE.match(text)
    if m_bp:
        book_num = m_bp.group(1)
        blocks.append({"block_label": "number", "block_content": book_num, "block_bbox": [0, 0, 10, 10]})
        text = text[m_bp.end() :].strip()

    if text:
        blocks.append({"block_label": "text", "block_content": text, "block_bbox": None})
    return blocks


def check_vision_api_connection(
    base_url: str,
    model: str,
    api_key: str = "",
    timeout_s: float = 8.0,
) -> tuple[bool, str]:
    """Check connectivity to an OpenAI-compatible endpoint via GET /models."""
    url = base_url.strip().rstrip("/")
    if not url:
        return False, "API 주소(Base URL)를 입력해 주세요."
    if not url.startswith(("http://", "https://")):
        return False, "API 주소는 http:// 또는 https://로 시작해야 합니다."

    headers = {"Accept": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    req = urllib.request.Request(f"{url}/models", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if resp.status != 200:
                return False, f"서버가 HTTP {resp.status} 상태를 반환했습니다."
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            ids = [str(m.get("id", "")) for m in data.get("data", []) if isinstance(m, dict)]
            if model and ids and model not in ids:
                sample = ", ".join(ids[:4])
                return True, f"연결 성공! (참고: '{model}'은 목록에 없어 실행 시 모델명을 확인하세요. 사용 가능 예: {sample})"
            return True, f"연결 성공! ({len(ids)}개 모델 확인됨)"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, f"인증 실패 (HTTP {exc.code}): API 키를 확인해 주세요."
        return False, f"HTTP 오류 ({exc.code}): {exc.reason}"
    except Exception as exc:
        return False, f"연결 실패: {exc}"


class OpenAiCompatibleVisionBackend:
    """Standard-library OpenAI-compatible Vision OCR backend (Ollama, LM Studio, OpenAI, Gemini)."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_s: float = 120.0,
        max_retries: int = 2,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.model = model.strip()
        self.api_key = api_key.strip()
        self.timeout_s = max(10.0, float(timeout_s))
        self.max_retries = max(0, int(max_retries))

    def process_page(
        self,
        image_path: Path,
        page_number: int,
        options: ConversionOptions,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Vision API OCR cancelled by user")
        if not self.base_url or not self.model:
            raise ValueError("Vision API 주소(Base URL)와 모델명이 설정되어 있지 않습니다.")

        img_bytes = Path(image_path).read_bytes()
        b64_img = base64.b64encode(img_bytes).decode("ascii")
        mime = _mime_for_image(Path(image_path))

        payload = {
            "model": self.model,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": _VISION_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"Transcribe scanned page #{page_number} into faithful Markdown.",
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{b64_img}"},
                        },
                    ],
                },
            ],
        }
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        endpoint = f"{self.base_url}/chat/completions"
        last_exc: Exception | None = None
        req_timeout = max(10.0, min(self.timeout_s, float(options.page_timeout_s)))

        for attempt in range(self.max_retries + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Vision API OCR cancelled by user")
            req = urllib.request.Request(endpoint, data=body_bytes, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                choices = data.get("choices") or []
                if not choices:
                    raise RuntimeError("Vision API returned empty choices.")
                msg = choices[0].get("message", {})
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = "\n".join(
                        str(part.get("text", "")) for part in content if isinstance(part, dict)
                    )
                blocks = _parse_vision_markdown_to_blocks(str(content))
                return {"ok": True, "blocks": blocks}
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
                last_exc = RuntimeError(f"Vision API HTTP {exc.code}: {err_body or exc.reason}")
                if exc.code not in _RETRYABLE_HTTP_CODES or attempt >= self.max_retries:
                    raise last_exc from exc
            except InterruptedError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    raise RuntimeError(f"Vision API 요청 실패: {exc}") from exc

            backoff_s = min(4.0, 0.8 * (2 ** attempt))
            if cancel_event is not None:
                if cancel_event.wait(backoff_s):
                    raise InterruptedError("Vision API OCR cancelled by user")
            else:
                time.sleep(backoff_s)

        raise RuntimeError(f"Vision API 요청 실패: {last_exc}")
