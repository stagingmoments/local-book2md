#!/usr/bin/env bash
set -euo pipefail
export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
MODELS_ROOT="${MODELS_ROOT:-/mnt/d/AI_Tools/shared_models}"
export HF_HOME="${HF_HOME:-${MODELS_ROOT}/hf}"
export PADDLE_PDX_CACHE_HOME="${PADDLE_PDX_CACHE_HOME:-${MODELS_ROOT}/paddlex}"
export TORCH_HOME="${TORCH_HOME:-${MODELS_ROOT}/torch}"
export OMP_NUM_THREADS="1"
export OMP_THREAD_LIMIT="1"

VLLM_HOST="${VLLM_HOST:-127.0.0.1}"
VLLM_PORT="${VLLM_PORT:-8000}"
VLLM_MODEL="${VLLM_MODEL:-PaddlePaddle/PaddleOCR-VL-1.6}"
VLLM_GPU_MEM_UTIL="${VLLM_GPU_MEM_UTIL:-0.40}"
VLLM_MAX_BATCHED_TOKENS="${VLLM_MAX_BATCHED_TOKENS:-8192}"

mkdir -p /root/book_ocr_workspace/logs "${HF_HOME}" "${PADDLE_PDX_CACHE_HOME}" "${TORCH_HOME}"
cd /root/book_ocr_workspace/vllm_server
exec /root/book_ocr_workspace/vllm_server/.venv/bin/vllm serve "${VLLM_MODEL}" \
    --host "${VLLM_HOST}" \
    --port "${VLLM_PORT}" \
    --trust-remote-code \
    --trust-request-mm-kwargs \
    --gpu-memory-utilization "${VLLM_GPU_MEM_UTIL}" \
    --max-num-batched-tokens "${VLLM_MAX_BATCHED_TOKENS}" \
    --no-enable-prefix-caching \
    --mm-processor-cache-gb 0
