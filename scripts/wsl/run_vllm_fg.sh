#!/usr/bin/env bash
set -euo pipefail
export PATH="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HF_HOME="/mnt/d/AI_Tools/shared_models/hf"
export PADDLE_PDX_CACHE_HOME="/mnt/d/AI_Tools/shared_models/paddlex"
export TORCH_HOME="/mnt/d/AI_Tools/shared_models/torch"
export OMP_NUM_THREADS="1"
export OMP_THREAD_LIMIT="1"

mkdir -p /root/book_ocr_workspace/logs
cd /root/book_ocr_workspace/vllm_server
exec /root/book_ocr_workspace/vllm_server/.venv/bin/vllm serve PaddlePaddle/PaddleOCR-VL-1.6 \
    --host 127.0.0.1 \
    --port 8000 \
    --trust-remote-code \
    --trust-request-mm-kwargs \
    --gpu-memory-utilization 0.40 \
    --max-num-batched-tokens 8192 \
    --no-enable-prefix-caching \
    --mm-processor-cache-gb 0
