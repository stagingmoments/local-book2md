# PDF to Markdown 로컬 변환기 — 프로젝트 현황 총정리 & 심층 점검 체크리스트

> **새 대화창(`New Conversation in Project`)에서 이어받을 때:**
> 이 문서와 `git log -n 10 --oneline` 을 먼저 읽으시면, 지금까지의 모든 설계 결정·합의 사항·완료 항목·남은 선택 과제를 100% 맥락 손실 없이 바로 이어서 진행할 수 있습니다.

---

## Part 1. 지금까지의 개발 여정 & 확정된 사용자 합의 사항

```mermaid
flowchart TD
    A["1단계: C드라이브 절대 보호 & 전용 WSL2 인프라 구축 (Gate 1)"] --> B["2단계: 화질·굽음 보정 벤치마크 & 사용자 조절 옵션 확정 (Gate 2)"]
    B --> C["3단계: TDD 코어 파이프라인 + 데스크톱 GUI 완성 (Gate 3~4)"]
    C --> D["4단계: 교차 AI 코드 리뷰 반영 & 3단계 실전 완주 검증"]
    D --> E["5단계: 실사용 UX 다듬기 (2배 확대 · 검은 창 제거 · 실시간 맥박)"]
    E --> F["6단계: Git 버전 관리 시작 & 장시간(14권) 운전·캐시·엣지 케이스 완비"]
    F --> G["7단계: 포터블 패키징 · 환경 진단/VRAM 튜닝 · Vision API · 원클릭 설치 · .exe 빌드 (feat/portable-packaging)"]
```

### 확정된 핵심 정책 및 합의 사항 (새 창에서도 반드시 유지!)
1. **C드라이브 용량 절대 보호**:
   - 전용 WSL2 (`pdf-ocr-vllm`)는 `D:\AI_Tools\pdf_to_markdown_app\wsl_ocr`, 공용 모델은 `D:\AI_Tools\shared_models`, 스왑은 `D:\AI_Tools\wsl_swap.vhdx`에 격리. (기존 `Ubuntu` / `docker-desktop` 불변)
   - C드라이브 입력 파일 투입 시 결과는 `D:\AI_Tools\pdf_to_markdown_app\output_md\<파일명>_md`로 자동 우회 저장.
2. **화질·보정 기본값 및 UI**:
   - `use_doc_unwarping = False` (vFlat 스캔본 선명도 유지), `max_side = 2200` (프리셋 `1800/2200/2400` + 슬라이더 `1400~2800`).
   - GUI 글씨 2배 확대(`20pt`/`30pt`), 직접 그린 진한 파란 체크박스(`24px`, `assets/check_white.svg`), 콘솔 검은 창 없는 순수 GUI `pythonw.exe` 실행.
3. **완료 후 자원 0% 회수**:
   - `완료 후 GPU/WSL 자동 종료` 체크 시 시작 전 상태와 무관하게 작업 종료 즉시 WSL/vLLM 완전 종료.
4. **페이지 경계 이어붙이기 및 추출 이미지 네이밍**:
   - 끊긴 문장·코드(동적 백틱 3~4개 이상)·표(HTML/Pipe)를 먼저 결합한 뒤 페이지 구분선(`---`) 삽입.
   - 페이지 경계에 그림/도표가 연달아 등장하면 원본 두 이미지를 모두 보존하면서 `> ⚠️ **[연속 이미지 안내]**` 콜아웃을 자동 삽입.
   - 추출 이미지 파일명은 불필요한 `s1_`을 제거하고 `p{PDF순번}_b{책쪽수}.jpg` (C안, 단일 이미지 시 `_01` 생략 · 2개 이상만 `_01`, `_02` 부여 · 양면 펼침 충돌 자동 회피) 형식을 사용.
5. **실시간 작동 증명 (리소스 부담 0%)**:
   - `nvml.dll` 직접 조회(`gpu_monitor.py`)로 상단 배지에 GPU/VRAM 실시간 표시 + vLLM 부팅 중계 + 1초 경과 시계 + 작업 로그 한 줄 맛보기(500줄 상한).
6. **장시간 운전 & 엣지 케이스 보호**:
   - 단일 창 소환(`SingleInstanceBridge`), 모니터 재연결 복귀, 트레이 아이콘, 작업 중 `X` 보호창, 엔진 끊김 자가 복구(`pipeline.py`), PC 본체 수면 방지(`power_guard.py`, 모니터 끄기는 허용).
   - **보류 합의 항목**: `[안정성-2]`(장시간 VRAM 단편화 정리)와 `[안정성-3]`(반쪽 면 실패 보존)은 1,500페이지 이하 기준 불필요하며 실제 3,700페이지 연속 운전으로 안정성이 입증되어 **적용하지 않고 보류하기로 합의함**.
7. **아키텍처 단순화 및 안정·속도 우선 원칙**:
   - 초기에는 vLLM을 포함한 더 복잡한 다단계 워크플로우 확장도 고려했으나, **PaddleOCR-VL(vLLM 백엔드) + 결정론적 후처리(`postprocess.py`) 조합으로 튼튼하고 안정적이며 최대한 빠르게 동작하는 현재 구조를 유지**하기로 결정함. (불필요한 복잡성보다 장시간 실전 안정성과 변환 속도를 최우선으로 둠.)
8. **포터블 배포 & 크로스 환경 자동 세팅 (`feat/portable-packaging` 5단계 완비)**:
   - 앱 폴더 기준 동적 경로 + `settings.json`(기존 `D:\AI_Tools\shared_models` 자동 호환, `C:` 단일 드라이브 PC 우회 자동 해제).
   - `SystemDoctor`(`doctor.py`) 환경 진단 + VRAM별(`8GB/12GB/16GB+`) vLLM/동시성 자동 튜닝.
   - GPU 미달 PC용 OpenAI 호환 Vision API(`vision_api_backend.py`) + Windows DPAPI 키 암호화(`secret_store.py`).
   - 격리형·멱등성 WSL2/vLLM 원클릭 설치기(`engine_installer.py`, `scripts/wsl/provision_distro.sh`, GUI 2탭 마법사).
   - `PyInstaller --onedir` 포터블 `LocalBook2MD.exe` 빌드(`packaging/local_book2md.spec`, `scripts/build_portable.ps1`) + 실전 `--self-test` 무인 검증 + `dist/LocalBook2MD-win64.zip` 패키징.

### 최근 검증 상태
- **자동화 테스트 (`pytest`)**: **82 passed, 1 skipped (총 83개 수집 — 샘플 PDF 미존재 시 1개 스킵)** (`tests/`).
- **포터블 빌드 스모크 검증**: `dist/LocalBook2MD/LocalBook2MD.exe --self-test` 통과 (`imports=ok`, `resources=ok`, `conversion=ok`, `doctor=ok`) → `dist/LocalBook2MD-win64.zip` (58.9 MB) 생성 확인.
- **주의**: 테스트 실행 시 기존 `.venv`를 유지하기 위해 `& "D:\AI_Tools\pdf_to_markdown_app\.venv\Scripts\python.exe" -m pytest -v` 사용 권장 (`TEMP`/`TMP`를 `D:\AI_Tools\pdf_to_markdown_app\temp`로 지정).

---

## Part 2. 5대 영역 점검 체크리스트 (현재 진행 현황)

### 영역 1. 보안 (Security) 체크포인트
- [x] **[보안-1] 워드(`.docx`) 압축 폭탄(Zip Bomb) 크기 상한 방어** *(완료 — `input_router.py` `_read_zip_member_limited`, `_validate_docx_zip_header_budget`)*
- [x] **[보안-2] 초고해상도 비정상 이미지(Decompression Bomb) 예외 처리** *(완료 — `pipeline.py`, `postprocess.py`)*
- [x] **[보안-3] 변환된 마크다운 내 HTML 이벤트 속성(`onerror=` 등) 정화** *(완료 — `postprocess.py` `sanitize_html_outside_code`)*
- [x] **[보안-4] 단일 실행 로컬 파이프(`QLocalServer`) 현재 윈도우 계정 전용 잠금** *(완료 — `gui.py` `SingleInstanceBridge.start` `UserAccessOption`)*
- [x] **[보안-5] WSL 실행 스크립트 경로 작은따옴표(`'`) 이스케이프 보강** *(완료 — `wsl_engine.py` `shlex.quote`)*

### 영역 2. 캐시 · 저장소 관리 (Cache & Storage) 체크포인트
- [x] ⭐ **[캐시-1] 누적되는 이어하기 캐시(`cache/jobs/`) 정리 기능 및 용량 표시** *(완료 — `checkpoint.py`, `gui.py`)*
- [x] ⭐ **[캐시-2] `지정 단일 폴더에 모으기` 모드에서 파일명 중복 덮어쓰기 방지** *(완료 — `config.py`, `pipeline.py`)*
- [x] **[캐시-3] 비정상 강제 종료 후 남은 `temp/job_*` 임시 이미지 시작 시 자동 청소** *(완료 — `checkpoint.py`, `gui.py`)*
- [x] **[캐시-4] 페이지 범위를 줄여 재변환할 때 예전 추출 이미지 잔류 정리** *(완료 — `postprocess.py` `prune_unreferenced_images`, `pipeline.py`, `input_router.py`)*

### 영역 3. 메모리 · 프로세스 안정성 (Memory & Stability) 체크포인트
- [x] ⭐ **[안정성-1] 장시간 변환 중 윈도우 '본체 절전 모드(수면)' 자동 방지** *(완료 — `power_guard.py`, `pipeline.py`)*
- [ ] **[안정성-2] WSL 워커 장시간 가동 시 GPU 캐시 정리 & `UVDoc` 토글 상태 일치** *(사용자 합의: 1,500쪽 이하 기준 불필요 — 보류)*
- [ ] **[안정성-3] 양면 스캔 한 장 중 한쪽 면만 일시 오류 났을 때 면 단위 보존** *(사용자 합의: 단순·안전성 유지 위해 보류)*

### 영역 4. 속도 · 효율성 (Speed & Efficiency) 체크포인트
- [x] ⭐ **[속도-1] 임시 PNG 이중 저장·압축 제거로 대량 변환 시간 단축 (2,000장 기준 약 30분 절약)** *(완료 — `input_router.py` `render_pdf_page_image`, `pipeline.py`, `postprocess.py`)*
- [x] **[속도-2] 다음 페이지 CPU 자르기와 현재 페이지 GPU 읽기 동시 진행 (프리페치)** *(완료 — `pipeline.py` `ThreadPoolExecutor(max_workers=1)`)*
- [x] **[속도-3] 초대형 PDF(1,000쪽+) 사전 분류 중 즉시 중단 반응성** *(완료 — `input_router.py` `classify_pdf_pages`, `pipeline.py`)*

### 영역 5. 실전 문서 엣지 케이스 (Edge Cases) 체크포인트
- [x] ⭐ **[엣지-1] 가로형 단면 문서(16:9 슬라이드·PPT) 반쪽 절단 오판 방지** *(완료 — `preprocess.py`, `gui.py`)*
- [x] ⭐ **[엣지-2] '워터마크 한 줄만 텍스트' 스캔 PDF 디지털 오판 방지 + 강제 OCR** *(완료 — `input_router.py`, `gui.py`)*
- [x] **[엣지-3] 비밀번호(암호) 걸린 PDF 투입 시 친절한 한국어 안내** *(완료 — `input_router.py`)*
- [x] **[엣지-4] 마크다운 문법 서적 (코드 블록 안 백틱 3개 충돌 시 4개 이상 자동 확장)** *(완료 — `postprocess.py`)*
- [x] **[엣지-5] 윈도우 최대 경로 길이(260자) 초과 긴 제목 파일 방어** *(완료 — `config.py`)*
- [x] **[엣지-6] 지원하지 않는 파일(`.hwp`, `.doc`, `.txt` 등) 드래그 시 로그 안내** *(완료 — `gui.py`)*
- [x] **[엣지-7] 우철 제본(오른쪽→왼쪽 순서) 옵션** *(완료 — `preprocess.py`, `gui.py`, `cli.py`)*
