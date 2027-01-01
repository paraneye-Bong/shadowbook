# PC 로컬 오디오북 변환 도구 (`tools/transcribe.py`)

Windows PC (RTX 3060 12GB)에서 영어 오디오북 MP3를 **문장 단위 정밀 타임스탬프 `.json` (영어 원문 + 한글 해석)**으로 일괄 변환하는 스크립트입니다.

## 1. 최초 1회 설치 (PowerShell)

1. **FFmpeg 설치** (아직 없다면):
   ```powershell
   winget install Gyan.FFmpeg
   ```
   *(설치 후 PowerShell 창을 한 번 닫았다 다시 열어야 `ffmpeg`가 인식됩니다.)*

2. **독립 가상환경 생성 및 WhisperX(CUDA) 설치**:
   ```powershell
   cd <프로젝트_폴더>
   python -m venv tools\.venv
   .\tools\.venv\Scripts\Activate.ps1
   pip install --upgrade pip
   pip install -r tools\requirements.txt --extra-index-url https://download.pytorch.org/whl/cu126
   ```

## 2. 사용법

### ① 샘플 1개 테스트 변환 (영어 원문 + 한글 해석)
한글 해석을 함께 생성하려면 Google AI Studio 무료 API 키를 현재 터미널 환경변수로 설정합니다.
```powershell
$env:GEMINI_API_KEY="여기에_본인_API_키"
python tools\transcribe.py "C:\경로\Chapter01.mp3"
```
- **원문 파일 자동 반영 3가지 모드 (우선순위: `.txt` > `.docx` > `.rtf` > `.pdf`)**:
  1. **1:1 매칭**: 같은 이름의 원문 파일(`Chapter01.txt`, `.docx`, `.rtf`, `.pdf`)이 있으면 우선순위에 따라 원문 오타 없이 타임스탬프만 정밀 입힘.
  2. **책 전체 원문 1개**: 폴더 안에 1:1 원문 없이 전체 원문 파일이 1개 있으면(예: `Book.txt` + `Book.pdf`가 같이 있어도 `.txt` 우선 선택, 또는 `--book-txt "Book.pdf"` 직접 지정) 각 MP3 챕터 구간을 자동 탐색해 매칭하고 인트로/아웃트로 멘트는 그대로 보존.
  3. **원문 없음 / 스캔 PDF**: WhisperX 음성 인식으로 원문과 타임스탬프를 자동 생성.
- 결과물: 같은 위치에 `Chapter01.json` 생성 (`--srt` 옵션을 붙이면 Subtitle Edit용 `.srt`도 동시 생성).

### ② 책 폴더 전체 일괄 변환
```powershell
python tools\transcribe.py "C:\경로\The_Little_Prince"
```
- 이미 `.json`이 있는 파일은 자동으로 건너뜁니다. (덮어쓰려면 `--force`)

### ③ 영어 원문만 먼저 뽑고 나중에 한글 번역 추가
```powershell
python tools\transcribe.py "C:\경로\Chapter01.mp3" --no-translate
python tools\transcribe.py "C:\경로\Chapter01.json" --translate-only
```

---

## 3. MP3 전처리(자르기·합치기·쪼개기) 도구 (`tools/audio_edit.py` & 통합 GUI)

`tools/transcribe_gui.py` (또는 루트의 `ShadowBook_자막생성기.bat`)를 실행하면 **`[1. MP3 자르기 · 합치기]`** 탭과 **`[2. 자막(.json) 생성]`** 탭을 한 창에서 사용할 수 있습니다.

- **작업 모드 3종**:
  - `merge`: 여러 트랙(또는 지정 구간)을 순서대로 1개 MP3로 합치기
  - `trim`: 파일별 지정 구간만 남기기(중간 구간 도려내기 포함)
  - `split`: 한 파일의 여러 구간을 `원본명_01.mp3`, `_02.mp3`로 분할
- **보조 기능**: FFmpeg `silencedetect` 기반 **무음 경계 찾기**, `ffplay` 기반 **시작·끝 4초 미리듣기**, **TSV 붙여넣기 / JSON·TSV 작업표 저장·불러오기**.
- **안전장치**: 기본 출력 경로를 `.env`의 `SHADOWBOOK_AUDIO_DIR` 바깥 형제 폴더(`<폴더명>_edited`)로 분리 미러링하며, 원본 덮어쓰기 원천 차단 및 임시 파일(`.tmp`) 원자적 저장을 적용합니다.
- **인코딩 기본값**: 브라우저 시킹 및 WhisperX 타임스탬프 싱크 정밀도를 위해 `libmp3lame` 192k CBR 재인코딩(`-vn` 앨범아트 제거)을 기본으로 하며, 구간 간 무음(`0~1.5초`), 음량 균일화(`loudnorm`), 빠른 무손실 복사(`-c copy`)를 선택할 수 있습니다.

### CLI 단독 사용 예시
```powershell
# 폴더 내 트랙들을 1개 MP3로 합치기 (0.5초 무음 간격, <오디오루트>_edited 자동 저장)
python tools\audio_edit.py "F:\경로\Book01" --mode merge --gap 0.5

# 단일 파일에서 필요한 구간만 발라내기 (중간 구간 제거)
python tools\audio_edit.py "F:\경로\Track01.mp3" --mode trim --segments "0:12-2:10, 2:45-끝"

# 긴 무음 경계 타임스탬프 탐지
python tools\audio_edit.py --detect-silence "F:\경로\Track01.mp3" --min-silence 1.2

# 저장된 JSON/TSV 작업표로 일괄 실행
python tools\audio_edit.py --recipe "F:\경로\recipe.json"
```
