#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
MODELS_ROOT="${MODELS_ROOT:-/mnt/d/AI_Tools/shared_models}"
VLLM_MODEL="${VLLM_MODEL:-PaddlePaddle/PaddleOCR-VL-1.6}"
export HF_HOME="${MODELS_ROOT}/hf"
export PADDLE_PDX_CACHE_HOME="${MODELS_ROOT}/paddlex"
export TORCH_HOME="${MODELS_ROOT}/torch"
export PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True"

WORKSPACE="/root/book_ocr_workspace"
mkdir -p "${WORKSPACE}/logs" "${WORKSPACE}/vllm_server" "${WORKSPACE}/paddle_client" \
         "${HF_HOME}" "${PADDLE_PDX_CACHE_HOME}" "${TORCH_HOME}"

echo "[STEP 1/4] 기본 리눅스 라이브러리 및 uv 패키지 도구 확인 중..."
if ! dpkg -s curl ca-certificates libgl1 libglib2.0-0 libgomp1 >/dev/null 2>&1; then
    apt-get update -qq
    apt-get install -y -qq curl ca-certificates libgl1 libglib2.0-0 libgomp1
fi

if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
fi
UV_BIN="$(command -v uv || echo /root/.local/bin/uv)"

echo "[STEP 2/4] vLLM AI 서버 가상환경 구성 중..."
if [ ! -x "${WORKSPACE}/vllm_server/.venv/bin/vllm" ]; then
    cd "${WORKSPACE}/vllm_server"
    "${UV_BIN}" venv --python 3.12 .venv
    "${UV_BIN}" pip install --python .venv/bin/python vllm
fi

echo "[STEP 3/4] PaddleOCR-VL 클라이언트 가상환경 구성 중..."
if ! "${WORKSPACE}/paddle_client/.venv/bin/python" -c "import paddleocr" >/dev/null 2>&1; then
    cd "${WORKSPACE}/paddle_client"
    "${UV_BIN}" venv --python 3.11 .venv
    "${UV_BIN}" pip install --python .venv/bin/python paddlepaddle "paddleocr[doc-parser]" pillow
fi

echo "[STEP 4/4] AI OCR 모델 가중치(${VLLM_MODEL}) 준비 중..."
"${WORKSPACE}/vllm_server/.venv/bin/python" -c "
from huggingface_hub import snapshot_download
snapshot_download('${VLLM_MODEL}')
print('Model ready:', '${VLLM_MODEL}')
"

echo "[DONE] 로컬 AI 엔진 프로비저닝이 완료되었습니다."
