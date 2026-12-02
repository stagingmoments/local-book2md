# PDF to Markdown 로컬 변환 프로그램 — 명세 대조 및 코드 감사 리포트

- **점검 기준 문서:** [HANDOFF_MASTER_PLAN.md](file:///d:/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md)
- **점검 대상 범위:** `src/pdf_to_md/*.py`, [launch_gui.pyw](file:///d:/AI_Tools/pdf_to_markdown_app/launch_gui.pyw), [pyproject.toml](file:///d:/AI_Tools/pdf_to_markdown_app/pyproject.toml), `tests/*.py`, 전용 WSL2(`pdf-ocr-vllm`) 내부 구동 스크립트(`/root/book_ocr_workspace/*`) 및 C 드라이브 캐시/스왑 격리 상태
- **작성 일시:** 2026-11-28

---

## 요약: 최우선 조치 필요 항목 (Critical / High)

| 심각도 | 분류 | 핵심 결함 요약 | 관련 위치 |
| :--- | :--- | :--- | :--- |
| **Critical** | 데드락 | `wsl_worker.py`가 모든 라이브러리 출력을 `stderr`로 보내는데 호스트가 `stderr=PIPE`를 읽지 않아 대량 페이지 변환 중 파이프 버퍼 포화로 영구 멈춤 | [ocr_client.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/ocr_client.py#L39-L71), [wsl_worker.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/wsl_worker.py#L15-L17) |
| **Critical** | C드라이브 누수 | `%USERPROFILE%\.wslconfig` 미설정으로 `C:\Users\...\Temp\<GUID>\swap.vhdx` **102개(약 3.64 GB)** 누적 확인 + `launch_gui.pyw`의 `setdefault("TEMP", ...)` 무력화 | [launch_gui.pyw](file:///d:/AI_Tools/pdf_to_markdown_app/launch_gui.pyw#L10-L11), [cli.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/cli.py#L20) |
| **Critical** | 체크포인트 손실 | 캐시 키(`fingerprint`)에 출력 폴더/모드가 빠져 있어 모드 변경 또는 결과 폴더 삭제 후 재실행 시 **크롭 이미지 파일이 전부 누락된 깨진 마크다운** 생성 | [checkpoint.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/checkpoint.py#L13-L28), [pipeline.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/pipeline.py#L180-L185) |
| **High** | VRAM 회수 실패 | `ensure_ready()` 타임아웃/예외 시 `started_engine`이 `False`로 남아 WSL/vLLM이 종료되지 않고 백그라운드에 영구 방치됨 | [pipeline.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/pipeline.py#L294-L329), [wsl_engine.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/wsl_engine.py#L65-L71) |
| **High** | 인코딩/링크 깨짐 | `single_folder` 모드에서 한글+공백/괄호 파일명이 이미지 파일 접두사로 들어가 `![Image](images/샘플 문서 (1)_...)` 마크다운 링크 파싱이 깨짐 | [config.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/config.py#L24-L27), [config.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/config.py#L71) |
| **High** | 후처리 누락 | 중첩 제네릭(`Map<String, List<OrderLine>>`) 및 `.docx` 제네릭 증발, 디지털 PDF 머리글/바닥글 미분리, 페이지 경계 HTML `<table>` 병합 누락 | [postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L146-L171), [input_router.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/input_router.py#L138-L203) |

---

## 1. 명세서 대비 빠진 요구사항 및 스펙 불일치

1. **디지털 PDF의 반복 머리글/바닥글/인쇄 쪽번호 분리 누락** ([HANDOFF_MASTER_PLAN.md](file:///d:/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md#L100))
   - [pipeline.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/pipeline.py#L188-L195)에서 디지털 텍스트 페이지(`task.kind == "digital"`)는 `pypdfium2` 전체 추출 문자열을 그대로 본문에 넣습니다. 상·하단 반복 러닝 헤더/푸터 제거 로직과 `book_page` 추출이 전혀 없어 `<!-- page: N -->`만 찍히고 본문 중간마다 머리글/쪽번호가 섞여 들어갑니다.
   - 스캔 경로 역시 `PP-DocLayoutV3`가 `header`/`footer`/`number` 라벨로 잡아준 블록만 제거할 뿐([postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L14-L20)), 일반 `text`로 오분류된 상·하단 반복 문구를 책 단위 빈도나 상·하단 y좌표 기준으로 걸러내는 처리가 없습니다.

2. **페이지 경계(Cross-page) HTML `<table>` 병합 미구현 및 파이프 표 병합 결함** ([HANDOFF_MASTER_PLAN.md](file:///d:/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md#L101))
   - [postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L359-L362)와 [postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L406-L414)는 `|`로 시작하는 파이프 테이블만 병합합니다. 병합 셀(`colspan`/`rowspan`)이 있어 HTML `<table>`로 보존된 표가 페이지를 넘어갈 경우 병합되지 않고 두 개의 표로 분리됩니다.
   - 또한 파이프 테이블 병합에서도 다음 페이지 표의 첫 행이 이전 페이지 헤더와 다르면 `body_rows = next_lines`가 되어 `html_table_to_markdown`이 생성한 2번째 줄(`| --- | --- |`)이 표 중간 데이터 행으로 삽입되어 마크다운 표 문법이 깨집니다([postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L409)).

3. **WSL 내부 `uv run` 혼용 금지 위반 및 `/mnt/d` 페이지 I/O 병목 잔존** ([HANDOFF_MASTER_PLAN.md](file:///d:/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md#L51-L66))
   - WSL 내부 `/root/book_ocr_workspace/run_vllm_fg.sh`에서 `.venv/bin/vllm` 직접 호출 대신 명세서 수칙 2에서 금지한 `exec uv run vllm serve ...`를 사용하고 있습니다.
   - 또한 [pipeline.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/pipeline.py#L96-L100)와 [ocr_client.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/ocr_client.py#L21-L22), [ocr_client.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/ocr_client.py#L56)에서 워커 스크립트(`wsl_worker.py`)와 매 스캔 페이지 전처리 이미지(`pre_pXXXX_X.png`)를 모두 `/mnt/d/...`(9P/NTFS 마운트)로 주고받아 명세서 3장의 "리눅스 네이티브 파일시스템을 통한 `/mnt/d` I/O 병목 회피" 설계가 적용되지 않았습니다.
   - WSL 구동 스크립트(`run_vllm_fg.sh`, `stop_vllm.sh`)와 바탕화면 바로가기(`.lnk`) 생성 코드가 저장소 내 소스/스크립트로 버전 관리되지 않고 외부에만 수동 생성되어 있어 재현성이 떨어집니다.

4. **모델명 불일치(`404`) 방어 구멍** ([HANDOFF_MASTER_PLAN.md](file:///d:/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md#L67-L79))
   - [wsl_engine.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/wsl_engine.py#L28-L29)의 `is_vllm_ready()`가 `return self.options.vllm_model in models or len(models) > 0`으로 작성되어 있습니다. 로컬 `8000` 포트에 다른 모델 서버가 떠 있으면 `len(models) > 0`이 `True`가 되어 `PaddleOCR-VL-1.6`을 기동하지 않고 진행하다가 전 페이지에서 `404` 오류가 발생합니다.

5. **`.docx` 변환 시 후처리·서식·옵션 정합성 누락** ([HANDOFF_MASTER_PLAN.md](file:///d:/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md#L92-L104))
   - [input_router.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/input_router.py#L302-L379)는 `escape_generics_outside_code()`를 호출하지 않습니다. 특히 XML 폴백 파서(`parse_docx_xml`)는 `&lt;OrderLine&gt;`를 `ElementTree`가 `<OrderLine>`으로 디코딩한 뒤 이스케이프 없이 그대로 저장하므로 마크다운 렌더러에서 제네릭이 HTML 태그로 증발합니다.
   - `parse_docx_xml`은 목록(불릿/번호), 볼드/이탤릭, 인라인 코드, 코드 블록, 하이퍼링크를 모두 평문으로 유실합니다.

6. **출력 상대 경로 표기 미세 차이 및 페이지 구분선 일관성 불일치** ([HANDOFF_MASTER_PLAN.md](file:///d:/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md#L100-L104))
   - 명세서는 `./images/` 상대 경로 고정을 명시했으나 코드는 `images/`로 기록합니다([postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L273), [input_router.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/input_router.py#L192)).
   - `include_page_dividers=True` 체크 시 코드/표 병합 분기([postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L396-L414))에서는 `---` 구분선이 빠지고, 미완성 문단 분기([postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L417))에서는 반대로 문단 병합 자체가 비활성화됩니다.
   - 양면 펼침 분할 시 좌/우 두 면 모두 동일한 `pdf_page` 번호를 부여받아(`book_page` 미추출 시 `<!-- page: 4 -->` 중복 출력), 좌/우 구분이 모호합니다([pipeline.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/pipeline.py#L105)).

---

## 2. 잠재 버그 상세 분석

### A. 데드락(Deadlock) · 무한 대기(Hang) · 스레드 종료 버그

1. **`WslPaddleOcrClient` ↔ `wsl_worker.py` 표준에러(`stderr`) 파이프 포화 데드락**
   - [wsl_worker.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/wsl_worker.py#L15-L17)는 `os.dup2(2, 1)`로 PaddlePaddle/PaddleX 및 C++ 라이브러리의 모든 표준출력을 `stderr`로 리다이렉트합니다.
   - 그러나 호스트 측 [ocr_client.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/ocr_client.py#L39-L71)는 `stderr=subprocess.PIPE`를 열어두고 워커 실행 중 이를 소비하는 리더 스레드를 두지 않았습니다(`stdout.readline()`이 끊긴 뒤에만 `stderr.read()` 호출).
   - 다수 페이지를 연속 처리해 OS 파이프 버퍼(4~64KB)가 차는 순간 워커는 로그 `write(2, ...)`에서 블로킹되고, 호스트는 `stdout.readline()`에서 응답을 기다리며 **영구 데드락**에 빠집니다.

2. **페이지당 타임아웃 부재 및 작업 취소(`cancel_event`) 응답 불능**
   - [ocr_client.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/ocr_client.py#L66-L70)의 `stdout.readline()`과 `stderr.read()`에 타임아웃이 없습니다. vLLM이나 HTTP 요청이 멈추면 워커 스레드가 영원히 깨어나지 못합니다.
   - [wsl_engine.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/wsl_engine.py#L54-L63)의 `wait_until_ready(timeout_s=180.0)` 폴링 루프 역시 `cancel_event`를 전달받지 않아 모델 로딩 중 사용자가 `변환 중단`을 눌러도 최대 3분간 중단되지 않습니다.

3. **창 닫기(`closeEvent`) 시 최대 45초 UI 프리징 및 `QThread` 강제 파괴 크래시**
   - [gui.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/gui.py#L715-L723)는 메인 UI 스레드에서 `self._worker.wait(5000)` 후 `shutdown()`(`stop_vllm.sh` 15초 + `wait` 5초 + `wsl -t` 20초)을 동기 호출해 창이 응답 없음 상태에 빠질 수 있습니다.
   - 만약 5초 내에 워커가 멈추지 않은 상태에서 `closeEvent`가 종료되고 [gui.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/gui.py#L733)의 `del win`에 도달하면, 아직 실행 중인 `ConversionWorker(QThread)` 객체가 소멸되면서 Qt 런타임 `abort()` 크래시(`QThread: Destroyed while thread is still running`)를 유발합니다.

### B. C 드라이브 용량 누수 (최우선 제약 위반)

1. **WSL2 스왑 가상디스크(`swap.vhdx`) C 드라이브 생성 및 고아 파일 누적 (실측 확인)**
   - `%USERPROFILE%\.wslconfig`가 설정되어 있지 않아 WSL2 기동 시마다 `C:\Users\pleasing_aroma\AppData\Local\Temp\<GUID>\swap.vhdx`가 C 드라이브에 생성됩니다(64GB RAM 기준 최대 16GB까지 확장 가능).
   - 현재 시스템 실측 결과 해당 경로에 `swap.vhdx` **102개(총 3,641 MB)**가 쌓여 있으며, 명세서 작성 시점 `59.0 GB`였던 `C:` 여유 공간이 현재 **`58.17 GB`**로 감소한 상태입니다.

2. **`launch_gui.pyw`의 `os.environ.setdefault("TEMP", ...)` 무력화 버그 및 CLI 미격리**
   - [launch_gui.pyw](file:///d:/AI_Tools/pdf_to_markdown_app/launch_gui.pyw#L10-L14)에서 `os.environ.setdefault("TEMP", ...)`와 `setdefault("TMP", ...)`를 사용했습니다. Windows 프로세스는 기동 시 이미 기본 `TEMP=C:\Users\...\AppData\Local\Temp`를 갖고 있으므로 **`setdefault`는 아무 효과도 내지 못하며(No-op)**, 프로세스의 기본 임시 디렉터리는 여전히 `C:` 드라이브를 가리킵니다.
   - 또한 환경변수 설정 코드가 패키지 내부([config.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/config.py) 등)가 아닌 `launch_gui.pyw`에만 있어, [cli.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/cli.py)나 `python -m pdf_to_md.gui`로 실행할 때는 `UV_CACHE_DIR`, `HF_HOME` 등조차 격리되지 않습니다.

3. **C 드라이브 원본 파일 변환 또는 C 드라이브 출력 폴더 선택 시 차단/경고 부재**
   - 원본 파일이 `C:\Users\...\Downloads`나 바탕화면에 있을 때 기본 모드(`beside_source`)로 실행하거나, `single_folder` 모드에서 `C:` 경로를 선택하면 결과물과 크롭 이미지들이 그대로 C 드라이브에 기록됩니다([config.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/config.py#L62-L77), [gui.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/gui.py#L565-L573)).

### C. 인코딩 · 파일명 · 마크다운/YAML 구문 깨짐 버그

1. **한글·공백·괄호 파일명 사용 시 `single_folder` 모드 이미지 링크 파싱 불능**
   - [config.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/config.py#L24-L27)의 `sanitize_stem()`은 공백과 괄호를 유지하고, [config.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/config.py#L71)는 `image_prefix = f"{stem}_"`를 생성합니다.
   - 파일명이 `도메인 주도 개발 (초판).pdf`이면 마크다운에 `![Image](images/도메인 주도 개발 (초판)_p0001_s1_p0001_01.jpg)`가 기록되어, URL 내 공백 및 닫는 괄호(`)`) 때문에 CommonMark/GFM/Obsidian 모두에서 이미지 링크가 깨집니다.

2. **괄호(`)`)가 포함된 `.docx` 파일명 변환 시 Pandoc 미디어 정규식 파손**
   - [input_router.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/input_router.py#L320)의 임시 추출 경로 `stage_root`에 원본 `stem`이 포함되므로 파일명에 `)`가 있으면 경로에 `)`가 들어갑니다.
   - 이어지는 [input_router.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/input_router.py#L288)의 `r"!\[([^\]]*)\]\(([^)]+)\)"` 정규식이 파일명의 `)`에서 조기 매칭을 끝내버려 이미지 복사와 상대 경로 치환이 실패합니다.

3. **YAML Frontmatter 특수문자 미이스케이프 및 `win_to_wsl_path` 한계**
   - [postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L444-L449)와 [input_router.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/input_router.py#L368-L372)에서 `title`/`source`에 백슬래시(`\`)나 큰따옴표(`"`)가 있을 때 이스케이프 없이 삽입되어 YAML 구문이 깨질 수 있습니다.
   - [config.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/config.py#L30-L37)의 `win_to_wsl_path()`는 Windows 확장 경로(`\\?\D:\...`)나 UNC 네트워크 경로가 들어올 경우 잘못된 `/mnt/...` 문자열을 반환합니다. 또한 `sanitize_stem()`이 파일명 끝의 마침표(`.`)를 제거하지 않아 Windows 폴더 생성 시 후행 마침표 트림 불일치를 유발할 수 있습니다.

### D. 예외처리 · 자원 회수 · 전/후처리 로직 결함

1. **엔진 기동 실패 또는 기존 기동 상태에서 WSL/VRAM 미회수**
   - [pipeline.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/pipeline.py#L301-L302)에서 `engine_mgr.ensure_ready()`가 `start_vllm()` 실행 후 타임아웃/오류로 예외를 던지면 `started_engine = True`가 실행되지 않아 `finally` 블록([pipeline.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/pipeline.py#L328))에서 `engine_mgr.shutdown()`을 건너뛰게 됩니다.
   - 또한 이전 실행에서 `auto_shutdown_engine=False`(`--keep-engine`)로 띄워둔 엔진이 있을 때, 다음 배치에서 사용자가 `auto_shutdown_engine=True`를 켜도 `ensure_ready()`가 `False`를 반환하므로 완료 후 엔진이 종료되지 않습니다(반면 [gui.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/gui.py#L695-L696) 배지는 `"엔진 대기 중 (VRAM 점유 0%)"`로 잘못 표시됨).
   - [wsl_engine.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/wsl_engine.py#L46-L51)는 vLLM의 `stdout`/`stderr`를 모두 `DEVNULL`로 버려 기동 실패 시 원인 로그가 완전히 사라집니다.

2. **체크포인트 캐시 키 설계 결함 및 `failed_pages.jsonl` 잔류**
   - [checkpoint.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/checkpoint.py#L13-L28)의 `compute_job_fingerprint()`는 (1) `output_dir_mode` / `output_dir` / `image_prefix`를 포함하지 않고, (2) 입력이 이미지 폴더일 때 `size=0`과 폴더 자체의 `mtime`만 보므로 폴더 내 개별 이미지를 덮어써도 캐시가 무효화되지 않습니다.
   - [pipeline.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/pipeline.py#L180-L185)는 캐시 히트 시 마크다운이 참조하는 `images/...` 파일이 실제 출력 폴더에 존재하는지 확인하지 않아, 출력 폴더 변경·삭제 후 재실행하면 모든 크롭 이미지가 누락됩니다.
   - 이어하기 재실행으로 실패했던 페이지가 모두 성공해도 이전 실행의 `failed_pages.jsonl`이 갱신/삭제되지 않고 그대로 남습니다.

3. **제네릭 보호 정규식 허점 (중첩·배열·와일드카드 제네릭 증발)**
   - [postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L146-L171)의 `_escape_generics_in_prose`는 `[^<>\n]*` 제약과 태그명 문자셋 한계 때문에 개발 서적에 빈번한 **중첩 제네릭(`Map<String, List<OrderLine>>` — 바깥 `<String, ...>` 미이스케이프로 통째 증발)**, **배열 제네릭(`List<String[]>`)**, **와일드카드(`Class<? extends T>`)**, 더블 백틱 인라인 코드(`` `` `x` <T> `` ``)를 제대로 처리하지 못합니다.

4. **문단 이어붙이기 휴리스틱 오판, 저해상도 강제 업스케일, CLI 역순 범위 버그**
   - [postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L40)의 `TERMINAL_PUNCTUATION`에 `"다"`, `"요"`, `")"`, `'"'`가 포함되어 있어 `"도메인 주도 설계(DDD)"`나 `"모두 다"`, `"중요"`처럼 문장 중간에서 끝난 줄을 완결 문장으로 오판해 끊어버립니다. 반대로 디지털 PDF의 마침표 없는 제목 줄은 다음 페이지 첫 문단과 강제 병합됩니다.
   - [postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/postprocess.py#L184-L190)의 `_extract_book_page`는 위치 검증 없이 첫 번째 `number` 블록을 무조건 선택해 상단 장 번호를 쪽번호로 오인할 수 있습니다.
   - [preprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/preprocess.py#L88)의 `resize_long_side`가 `long_side <= max_side`가 아닌 `long_side == max_side`만 스킵하므로 작은 이미지를 `2200px`로 강제 확대해 추론 속도와 품질을 떨어뜨립니다.
   - [input_router.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/input_router.py#L84-L90)의 `render_pdf_page`는 매 페이지마다 PDF 전체를 다시 열고 닫으며, 고해상도 픽셀 크기가 pt로 들어간 PDF(`8880×6206 pt`)에서 `max(1.0, ...)` 때문에 축소 없이 원본 초대형 비트맵을 렌더링합니다.
   - [cli.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/cli.py#L10-L18)의 `parse_page_range("4-2")`는 GUI와 달리 `(2, 4)` 정규화를 하지 않아 0페이지 빈 파일을 생성합니다.
   - [gui.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/gui.py#L55)와 [gui.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/gui.py#L688-L690)는 이미지가 없는 빈 폴더도 큐에 허용해 0쪽짜리 파일을 만들며, 작업 취소나 전수 실패 시에도 전체 진행률 바를 `100%` 및 `"예상 남은 시간: 완료"`로 표시합니다.

---

## 3. 테스트 허점 (`tests/` 검증 사각지대)

1. **실제 샘플 PDF 3종 기반 회귀/통합 테스트 부재** ([HANDOFF_MASTER_PLAN.md](file:///d:/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md#L17), [HANDOFF_MASTER_PLAN.md](file:///d:/AI_Tools/pdf_to_markdown_app/HANDOFF_MASTER_PLAN.md#L31-L35))
   - 워크스페이스에 준비된 `Painless-vim.pdf`, `페이지원본도메인주도개발시작하기.pdf`, `스타트업서비스설계는처음인데요.pdf`를 대상으로 디지털/스캔 분기, 실제 제본선 음영이 있는 `8880×6206` 양면 분할, 일부 페이지 범위 변환을 검증하는 테스트가 `tests/`에 전무합니다.

2. **`wsl_worker.py` 및 `cli.py` 테스트 커버리지 0%**
   - [wsl_worker.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/wsl_worker.py)의 FD 리다이렉트·예외 JSON 응답·`use_doc_unwarping` 토글 동작과 [cli.py](file:///d:/AI_Tools/pdf_to_markdown_app/src/pdf_to_md/cli.py)의 인자 파싱·종료 코드에 대한 단위 테스트가 전혀 없습니다.

3. **과도한 단순 Mock으로 인한 프로세스 장애·누수 미검출** ([test_wsl_engine.py](file:///d:/AI_Tools/pdf_to_markdown_app/tests/test_wsl_engine.py#L8-L77))
   - `DummyStreams`가 `stderr` 출력 누적, 워커 조기 종료(EOF/크래시 후 다음 페이지 재기동), `wait_until_ready` 타임아웃 시 WSL 자동 종료 보장, 타 모델 응답(`len(models) > 0`) 거부 케이스를 전혀 시뮬레이션하지 않습니다.

4. **거짓 양성(False Positive) Assertion 및 엣지 케이스 누락**
   - [test_input_router.py](file:///d:/AI_Tools/pdf_to_markdown_app/tests/test_input_router.py#L126): 입력 XML에 `List&lt;OrderLine&gt;`를 넣고 `assert "OrderLine" in md_text`만 검사하여, 실제로는 `List<OrderLine>`으로 이스케이프가 풀려 마크다운에서 태그가 증발하는 버그를 통과시켰습니다.
   - [test_checkpoint_and_pipeline.py](file:///d:/AI_Tools/pdf_to_markdown_app/tests/test_checkpoint_and_pipeline.py#L105-L112): 2차 재실행 성공 후 디스크에 남아 있는 이전 실패 로그(`failed_pages.jsonl`) 정리 여부와 출력 폴더 삭제/변경 시 크롭 이미지 재생성 여부를 검증하지 않습니다.
   - [test_postprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/tests/test_postprocess.py): 중첩 제네릭(`Map<String, List<OrderLine>>`), 페이지 경계 HTML `<table>` 병합, 헤더 없는 연속 파이프 표 병합, 디지털 PDF 러닝 헤더 제거 케이스가 모두 빠져 있습니다.
   - [test_preprocess.py](file:///d:/AI_Tools/pdf_to_markdown_app/tests/test_preprocess.py#L66-L76): `max_side`보다 작은 저해상도 이미지 입력 시 불필요한 업스케일이 일어나지 않는지 검증하는 테스트가 없습니다.

5. **C 드라이브 격리 및 GUI 비동기 워커 라이프사이클 미검증** ([test_gui.py](file:///d:/AI_Tools/pdf_to_markdown_app/tests/test_gui.py))
   - 최우선 요구사항인 환경변수 격리(`TEMP`/`TMP`가 실제로 `D:`를 가리키는지, `.wslconfig` 스왑 격리가 되어 있는지)를 검증하는 테스트가 없습니다.
   - `test_gui.py`는 정적 UI 위젯 상태만 확인하며, `ConversionWorker` 실제 구동 중 취소(`_on_cancel`) 및 변환 도중 창 닫기(`closeEvent`) 시 스레드 안전 종료 여부를 테스트하지 않습니다.
