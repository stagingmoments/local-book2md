# PDF to Markdown 로컬 변환 프로그램 — 통합 설계 및 인계 명세서 (Master Plan)

이 문서는 이전 대화(`51026975-f77e-4285-a042-29efc9bd5026`)에서 코드베이스 분석, 하드웨어 실측, 위키독스 벤치마크 검토, 아키텍처 검증을 거쳐 확정한 **최종 통합 설계 및 실행 지침서**입니다. 새 대화창의 에이전트는 추가 재조사 없이 이 문서를 기준으로 즉시 작업을 이어갑니다.

---

## 1. 프로젝트 목표 및 핵심 사용자 요구사항

1. **목표:** 아이패드 `vFlat` 촬영 스캔 서적(PDF/이미지 폴더), 디지털 전자책 PDF, 워드(`.docx`) 파일을 고품질 Markdown(Obsidian·노트·RAG 호환)으로 변환하는 로컬 데스크톱 프로그램 구축.
2. **독립 실행형 GUI & 배치 큐:**
   - 바탕화면 아이콘 더블클릭으로 콘솔 검은 창 없이 깔끔한 GUI 창 실행.
   - PDF·문서 **여러 개를 한 번에 투입(다중 파일 선택 / 드래그 앤 드롭 대기열)**하여 순차 일괄 처리.
   - 실시간 전체 진행률(`N / M권`) 및 페이지 진행률(`p / total쪽`), 예상 남은 시간 표시.
   - **평소 자원 점유 0%:** 변환 실행 시에만 백그라운드 추론 엔진을 띄우고, 작업 완료 또는 창 닫기 시 엔진(WSL/vLLM 포함)을 자동 종료해 GPU VRAM과 RAM을 100% 즉시 반환.
3. **C 드라이브 용량 절대 보호 (최우선 제약):**
   - 현재 `C:` 여유 공간이 **59.0 GB**뿐이므로, WSL 가상디스크(`ext4.vhdx`), `uv` 캐시/파이썬, HuggingFace/Paddle 모델 가중치, 작업 임시 파일(`TEMP`)까지 **단 1바이트도 C 드라이브에 쌓이지 않도록 `D:` 드라이브(여유 539.2 GB) 또는 지정 비-C 드라이브로 100% 격리**한다.
4. **개발 원칙:** 모든 핵심 모듈은 **`pytest` 기반 TDD(Test-Driven Development: 테스트 선작성 → 구현 → 리팩터링)**로 작성하고 실제 샘플 파일로 E2E 검증한다.

---

## 2. 실측된 시스템 환경 및 기존 폴더 현황

### 하드웨어 및 OS (실측 완료)
- **GPU:** `NVIDIA GeForce RTX 4060 Ti` (총 VRAM `16,380 MiB` / Windows 기본 점유 제외 **실제 가용 약 `13.9 GB`**, Ada Lovelace FP8 지원)
- **CPU / RAM:** `AMD Ryzen 9 3900X` (12코어 24스레드) / `64 GB RAM`
- **디스크 여유 공간:** `C:` **59.0 GB** (위험) | `D:` **539.2 GB** (현재 워크스페이스 및 본체 설치 위치: `D:\AI_Tools\pdf_to_markdown_app`) | `E:` **104.2 GB** (이전 실험 폴더) | `F:` **417.1 GB**
- **설치된 도구:** Windows 10 (`19045.6332`), `uv 0.11.25`, `WSL 2.4.11.0`
  - ⚠️ 주의: 기존 `Ubuntu`(`7.5 GB`)와 `docker-desktop`이 현재 `C:\Users\pleasing_aroma\AppData\Local\...`에 위치함. **기존 `Ubuntu`는 절대 이동하거나 건드리지 말고, `D:` 드라이브에 이 프로그램 전용 WSL2 인스턴스를 별도로 생성**할 것!

### 현재 워크스페이스(`D:\AI_Tools\pdf_to_markdown_app`) 및 공용 모델·참고 폴더 현황
- **현재 워크스페이스 (`D:\AI_Tools\pdf_to_markdown_app`):**
  - 사용자가 Gate 2/3 검증용으로 넣어둔 **샘플 PDF 3종**이 위치함:
    - `Painless-vim.pdf` (1.26 MB, 영문 디지털 PDF)
    - `페이지원본도메인주도개발시작하기.pdf` (12.51 MB, 한국어 vFlat 양면 스캔 20페이지)
    - `스타트업서비스설계는처음인데요.pdf` (98.09 MB, 대용량 한국어 도서 — Gate 2/3 테스트 시 전체 일괄 변환하지 말고 일부 페이지 범위만 추출해 검증할 것!)
  - 이 폴더 아래에 Windows GUI 앱 소스, 테스트(`tests/`), 앱 전용 캐시(`cache/`, `temp/`), 전용 WSL2 가상디스크(`wsl_ocr/`)를 함께 배치해 C 드라이브를 전혀 쓰지 않도록 구성한다.
- **공용 모델 캐시 (`D:\AI_Tools\shared_models`, 타 프로젝트 재사용용 — 생성 완료):**
  - `hf/` (`HF_HOME`), `paddlex/` (`PADDLE_PDX_CACHE_HOME`), `torch/` (`TORCH_HOME`)로 분리해 두어, 한 번 받은 `PaddleOCR-VL-1.6`, `PP-DocLayoutV3`, `UVDoc` 가중치를 다른 프로젝트에서도 재다운로드 없이 그대로 공유·재사용할 수 있게 한다. (WSL 내부에서는 `/mnt/d/AI_Tools/shared_models/...` 경로로 연결)
- **참고용 이전 폴더 (`E:\AI_driven_folders\pdf_to_markdown`, 원본 보존 필수):**
  - `converter.py`: 과거 `.docx` → `.md` Pandoc 래퍼 스크립트 (PDF 처리 기능 없음)
  - 추가 샘플 문서: `페이지원본도메인주도개발시작하기.pdf` (`8880×6206` 가로형 2페이지 펼침 vFlat 스캔본), `Painless-vim.pdf`, `my_documents/*.docx`
  - 과거 실험 산출물(`output/`, `페이지원본도메인주도개발시작하기/`, `markdown_results/`): 비교 참조용으로 덮어쓰지 말고 보존할 것.

---

## 3. 확정 아키텍처 및 6대 함정 방어 규칙

### 핵심 파이프라인 구조
- **Windows 호스트 (경량 Python GUI + 오케스트레이터):** 파일 큐 관리, UI 렌더링, 전용 WSL2 엔진 기동/종료 제어.
- **D 드라이브 전용 WSL2 인스턴스 (예: `pdf-ocr-vllm`, 위치 `D:\AI_Tools\pdf_to_markdown_app\wsl_ocr`):**
  - 내부 리눅스 네이티브 파일시스템(`~/book_ocr_workspace`)에 **2개의 분리된 `uv` 프로젝트**를 구축하여 NTFS(`/mnt/d`) I/O 병목을 피하면서 동시에 가상디스크(`ext4.vhdx`) 자체가 `D:` 드라이브에 저장되도록 한다.
  - **프로세스 1 (`paddle_client` - PaddlePaddle GPU):** 전처리(선택적 `UVDoc`) + `PP-DocLayoutV3`(다각형 레이아웃 탐지 및 읽기 순서 결정) + 조각 크롭 후 로컬 `vLLM` 서버로 동시 전송 + 마크다운 조립.
  - **프로세스 2 (`vllm_server` - vLLM):** `PaddlePaddle/PaddleOCR-VL-1.6` (0.9B) 모델을 `127.0.0.1:8000`에서 PagedAttention 및 연속 배칭(Continuous Batching)으로 고속 서빙.

### 반드시 준수할 6대 함정 차단 수칙
1. **C 드라이브 오염 원천 차단 & 공용 모델 캐시 연결:**
   - 전용 WSL2는 처음부터 `D:\` 경로에 생성(`wsl --install Ubuntu-24.04 --name pdf-ocr-vllm --location D:\AI_Tools\pdf_to_markdown_app\wsl_ocr` 또는 rootfs `--import`).
   - **공용 모델 캐시 경로 고정 (다른 프로젝트 재사용):**
     - Windows 기준: `HF_HOME=D:\AI_Tools\shared_models\hf`, `PADDLE_PDX_CACHE_HOME=D:\AI_Tools\shared_models\paddlex`, `TORCH_HOME=D:\AI_Tools\shared_models\torch`
     - WSL2(`pdf-ocr-vllm`) 기준: `HF_HOME=/mnt/d/AI_Tools/shared_models/hf`, `PADDLE_PDX_CACHE_HOME=/mnt/d/AI_Tools/shared_models/paddlex`, `TORCH_HOME=/mnt/d/AI_Tools/shared_models/torch` (필요 시 `~/.cache/huggingface` 등 심볼릭 링크 병행). 모델 로딩은 시작 시 1회만 수행되므로 `/mnt/d` 연결로도 페이지 변환 속도에 영향 없음.
   - Windows 측 `UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`, `TEMP`/`TMP`는 모두 `D:\AI_Tools\pdf_to_markdown_app\` 내부로 고정. (IDE/pytest 탐색이 무거워지지 않도록 `wsl_ocr/`, `cache/`, `temp/`는 테스트/검색 제외 설정)
2. **이중 `uv` 프로젝트 완전 격리 (단일 `.venv` 합치기 절대 금지):**
   - `vllm_server/`: Python 3.11, `uv add "vllm>=0.11.1"`
   - `paddle_client/`: Python 3.11, `uv add "paddlepaddle-gpu==3.2.1" --index paddle=https://www.paddlepaddle.org.cn/packages/stable/cu126/` 후 `uv add "paddleocr[doc-parser]>=3.6.0" safetensors pillow pypdfium2`
   - `paddle_client/pyproject.toml`의 `[[tool.uv.index]]`에 `explicit = true` 설정 필수.
   - **`uv add`만 사용**하고 `uv pip install`과 `uv run`을 절대 혼용하지 않는다.
3. **모델명 불일치(`404`) 및 구버전 폴백 방지:**
   - `PaddleOCRVL` 초기화 시 아래 파라미터를 정확한 순수 문자열로 명시한다:
     ```python
     pipeline = PaddleOCRVL(
         pipeline_version="v1.6",
         vl_rec_backend="vllm-server",
         vl_rec_server_url="http://127.0.0.1:8000/v1",
         vl_rec_api_model_name="PaddlePaddle/PaddleOCR-VL-1.6",
         vl_rec_max_concurrency=6,
         use_doc_orientation_classify=False,
         use_doc_unwarping=use_unwarping,  # Gate 2 비교 후 기본값 확정 (GUI 옵션 제공)
     )
     ```
4. **16GB VRAM 안전 상한 (`0.40 ~ 0.45`):**
   - Windows 화면 기본 점유(~2.4GB) 및 `paddle_client`(~2.5GB)와 충돌하지 않도록 `vllm serve` 실행 시 `--gpu-memory-utilization 0.40` (최대 `0.45`), `--max-num-batched-tokens 8192`, `--no-enable-prefix-caching`, `--mm-processor-cache-gb 0`을 지정한다.
5. **에이전트 터미널 블로킹 Hang 방지:**
   - `vllm serve`를 일반 포그라운드 명령으로 실행해 턴이 멈추지 않도록, 백그라운드 데몬(`IsDaemon: true` 또는 `nohup` 시작/종료 스크립트)으로 분리하고 `curl http://127.0.0.1:8000/v1/models` 폴링으로 준비 완료를 확인한다.
6. **WSL/컨테이너 CPU 스레드 정합성:**
   - `OMP_THREAD_LIMIT` 등 환경변수 충돌로 인한 인식 깨짐이 없도록 스레드 설정을 명시적으로 관리한다.

---

## 4. 전·후처리, 파일 저장 구조 및 Edge Case 명세

1. **입력 유형 자동 분기 (0단계):**
   - `.docx`: OCR 없이 Pandoc / XML 직접 파싱.
   - `.pdf`: `pypdfium2`(Apache 2.0, `PyMuPDF` AGPL 미사용)로 페이지별 텍스트 길이(`MIN_CHARS = 20`)를 검사해 **디지털 텍스트 페이지는 즉시 추출**하고, **스캔/이미지 페이지만 이미지 렌더링 후 GPU 파이프라인으로 전달**.
   - 이미지 폴더(`.jpg`, `.png`, `.webp` 등): 자연 정렬(Natural Sort) 순서로 읽어들임.
2. **vFlat 스캔 특화 이미지 전처리:**
   - 스마트폰 EXIF 회전 정규화(`ImageOps.exif_transpose`).
   - **페이지별 개별 단면/양면 판별:** 표지(단면)와 본문(양면)이 섞여 있어도 안전하도록 매 페이지 `가로 > 세로 * 1.1`일 때만 양면 펼침으로 판정 → 중앙 `45%~55%` 구간에서 텍스트 밀도가 가장 낮은 제본선 여백 골짜기(Gutter)를 찾아 안전 오버랩과 함께 좌/우 단면으로 분할.
   - **최적 리사이징:** 단면 기준 장변 `1800~2200px` LANCZOS 리사이즈(Gate 2에서 확정), 컬러/명암 유지(무리한 흑백 이진화 금지), 백지(빈 페이지) 자동 감지 후 스킵.
3. **책 단위 스마트 병합 및 개발서적 후처리:**
   - **페이지 표시:** 상·하단 반복 머리글/바닥글/인쇄 쪽번호를 본문에서 분리하고, 페이지 경계에 `<!-- page: 12 | book_page: 26 -->` 마크다운 숨김 주석 삽입 (+ GUI 옵션 체크 시 눈에 보이는 페이지 구분선 함께 표시).
   - **페이지 경계(Cross-page) 이어붙이기:** 문장 미종결 상태로 넘어간 일반 문단 연결, 페이지 걸친 코드 블록 및 표 병합(병합 셀이 있는 표는 HTML `<table>` 허용).
   - **예외 방어:** 코드 블록 밖 제네릭(`<OrderLine>`, `<T>`) HTML 태그 증발 방지, VLM 무한 반복 루프 텍스트 감지/차단, 초소형 장식 아이콘(예: 80px 미만) 이미지 폭탄 필터링, 윈도우 한글/공백 파일명 인코딩 안전 처리.
4. **결과물 폴더 구조 및 체크포인트(이어하기):**
   - **기본 출력 경로:** 원본 파일 바로 옆에 `<원본파일명>_md/` 전용 폴더 생성 → `<원본파일명>.md` + `./images/` (슬래시 `/` 상대 경로 고정, 상단 YAML Frontmatter 선택 가능). GUI에서 '지정 단일 폴더로 모으기' 전환 지원.
   - **이어하기(Idempotency) & 오류 격리:** 페이지별 중간 결과를 프로그램 내부 캐시 폴더(`D:\...`)에 즉시 기록하여 강제 종료 후 재실행 시 완료된 페이지는 스킵하고 이어서 진행. 특정 페이지/파일 실패 시 전체 중단 없이 `failed_pages.jsonl`에 기록 후 다음 작업 계속 진행.

---

## 5. 단계별 실행 절차 (4-Gate 방식 — 각 Gate 완료 후 사용자 확인!)

한 번에 모든 코드를 짜지 말고, 아래 **4단계 Gate** 순서로 끊어서 검증 및 보고 후 다음 단계로 넘어간다.

- **Gate 1 (인프라 & C 드라이브 보호 검증):**
  - 현재 워크스페이스(`D:\AI_Tools\pdf_to_markdown_app`) 내부에 전용 WSL2 인스턴스(`pdf-ocr-vllm`, 위치 `D:\AI_Tools\pdf_to_markdown_app\wsl_ocr`) 생성 (기존 `Ubuntu` 불변 확인).
  - WSL 내부 환경에 `HF_HOME=/mnt/d/AI_Tools/shared_models/hf`, `PADDLE_PDX_CACHE_HOME=/mnt/d/AI_Tools/shared_models/paddlex`, `TORCH_HOME=/mnt/d/AI_Tools/shared_models/torch`를 고정한 뒤, `~/book_ocr_workspace`에 `vllm_server/`와 `paddle_client/` 이중 `uv` 환경 세팅.
  - 백그라운드로 `vLLM` 기동 후 `curl http://127.0.0.1:8000/v1/models` 응답, 모델 가중치가 `D:\AI_Tools\shared_models\`에 저장되었는지, VRAM 점유량, **C 드라이브 여유 공간 변화 없음(59GB 유지)** 확인 후 보고.
- **Gate 2 (실물 샘플 3~5장 비교 스모크 테스트):**
  - 현재 폴더(`D:\AI_Tools\pdf_to_markdown_app`)에 있는 **샘플 PDF 3종** 중 까다로운 페이지 3~5장(예: `페이지원본도메인주도개발시작하기.pdf`·`스타트업서비스설계는처음인데요.pdf` 일부 페이지 + `Painless-vim.pdf` 디지털 분기 확인)을 골라 `use_doc_unwarping=True` vs `False`, 해상도 `1800px` vs `2200px`로 각각 돌리는 소형 검증 스크립트 실행 → 마크다운 품질과 속도를 사용자와 함께 확인해 기본 파라미터 확정. (주의: 98MB 대용량 PDF 전체를 Gate 2에서 통째로 돌리지 말 것)
- **Gate 3 (TDD 코어 파이프라인 구현):**
  - `pytest` 단위 테스트 선작성(전처리 분할/리사이즈, PDF/DOCX 라우팅, 페이지 주석 및 경계 병합, 이어하기 캐시, 에러 격리) → 모듈 구현 → 실제 샘플 PDF/DOCX 변환 통합 검증.
- **Gate 4 (Windows GUI 앱 & 바탕화면 아이콘 완성):**
  - 더블클릭 실행형 GUI(다중 파일 드래그앤드롭 대기열, 실시간 진행률, 옵션 체크박스, 결과 폴더 열기) 연결, 창 종료 시 WSL/vLLM 자동 종료(VRAM 100% 회수 검증), 바탕화면 바로가기(`.lnk`) 생성 후 최종 완료.
