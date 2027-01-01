#!/usr/bin/env python3
"""
영어 오디오북 MP3 -> 정밀 타임스탬프 JSON(+선택 SRT) 배치 변환 스크립트
- WhisperX (faster-whisper + wav2vec2 강제 정렬) 기반 문장 단위 정밀 싱크
- 동일 이름 .txt 원문이 있으면 단어 매칭으로 원문 오타 교정(보존)
- Gemini REST API(무료 등급, 모델 순환 폴백)로 자연스러운 한글 해석 자동 추가
"""

from __future__ import annotations

import argparse
import difflib
import json
import math
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable

import requests


def load_local_dotenv() -> None:
    """프로젝트 루트의 .env 파일이 있으면 미설정 환경변수(GEMINI_API_KEY 등)를 자동 로드한다."""
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def ensure_ffmpeg_on_path() -> None:
    """winget 등으로 방금 설치된 ffmpeg가 현재 세션 PATH에 없으면 자동 추가한다."""
    if shutil.which("ffmpeg"):
        return
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(local_app) / "Microsoft" / "WinGet" / "Links",
        Path("C:/ffmpeg/bin"),
        Path("C:/Program Files/ffmpeg/bin"),
    ]
    winget_pkgs = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
    if winget_pkgs.is_dir():
        for exe in winget_pkgs.glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe"):
            candidates.insert(0, exe.parent)
    for cand in candidates:
        if (cand / "ffmpeg.exe").is_file():
            os.environ["PATH"] = str(cand) + os.pathsep + os.environ.get("PATH", "")
            return

AUDIO_EXTS = {".mp3", ".m4a", ".m4b", ".wav", ".ogg", ".flac"}
DOC_PRIORITY = (".txt", ".docx", ".rtf", ".pdf")
IGNORED_DOC_STEMS = {"readme", "license", "info", "notes", "notice", "changelog"}

# 문장 끝 마침표로 오인하지 않을 주요 영어 약어 + 단일 이니셜(J. R. R.) + 말줄임표(...)
ABBREV_PATTERN = re.compile(
    r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|Mt|Capt|Col|Gen|Lt|Sgt|Rev|Hon|vs|etc|e\.g|i\.e|U\.S|U\.K)\.$|\b[A-Z]\.$|\.{2,}$)",
    re.IGNORECASE,
)

# Gemini REST API 순환 폴백 모델 목록 (무료 등급 503/429 회피용)
DEFAULT_GEMINI_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
]


def natural_sort_key(path: Path) -> list[Any]:
    """Chapter 1, Chapter 2, Chapter 10 순으로 자연 정렬하기 위한 키."""
    return [
        int(tok) if tok.isdigit() else tok.lower()
        for tok in re.split(r"(\d+)", str(path))
    ]


def atomic_write_json(path: Path, doc: dict[str, Any]) -> None:
    """임시 파일에 flush + fsync 후 원자적으로 교체해 저장 중 파일 손상을 방지한다."""
    tmp_path = path.with_suffix(".json.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def validate_and_fix_segments(
    segments: list[dict[str, Any]],
    duration: float | None = None,
) -> list[dict[str, Any]]:
    """저장 직전 타임스탬프 역전·범위 초과·NaN·잘못된 ko("None" 등)를 검증/정규화한다."""
    cleaned: list[dict[str, Any]] = []
    max_dur = float(duration) if (duration is not None and math.isfinite(duration) and duration > 0) else None

    for seg in segments:
        if not isinstance(seg, dict):
            continue
        en = str(seg.get("en", "")).strip()
        if not en:
            continue
        try:
            st = float(seg.get("start", 0.0))
            en_t = float(seg.get("end", 0.0))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(st) and math.isfinite(en_t)):
            continue
        if st < 0.0:
            st = 0.0
        if max_dur is not None:
            if st >= max_dur:
                st = max(0.0, max_dur - 0.1)
            en_t = min(en_t, max_dur)
        if en_t <= st:
            en_t = min(max_dur, st + 0.1) if max_dur is not None else st + 0.1
            if en_t <= st:
                st = max(0.0, en_t - 0.05)

        raw_ko = seg.get("ko", "")
        if isinstance(raw_ko, str):
            ko = raw_ko.strip()
            if ko.lower() in ("none", "null"):
                ko = ""
        else:
            ko = ""

        cleaned.append(
            {
                "id": 0,
                "start": round(st, 2),
                "end": round(en_t, 2),
                "en": en,
                "ko": ko,
            }
        )

    cleaned.sort(key=lambda s: (s["start"], s["end"]))
    for idx, seg in enumerate(cleaned):
        if idx > 0 and seg["start"] < cleaned[idx - 1]["start"]:
            seg["start"] = cleaned[idx - 1]["start"]
        if seg["end"] <= seg["start"]:
            seg["end"] = round(seg["start"] + 0.05, 2)
        seg["id"] = idx
    return cleaned


def is_valid_shadowbook_doc(doc: Any) -> tuple[bool, str]:
    """ShadowBook 자막 JSON 구조와 무결성을 검증한다."""
    if not isinstance(doc, dict):
        return False, "최상위 객체가 JSON dict가 아님"
    segs = doc.get("segments")
    if not isinstance(segs, list) or len(segs) == 0:
        return False, "segments 배열이 비어 있거나 없음"
    for idx, seg in enumerate(segs):
        if not isinstance(seg, dict):
            return False, f"segment[{idx}]가 객체가 아님"
        st = seg.get("start")
        en_t = seg.get("end")
        en = seg.get("en")
        if not (isinstance(st, (int, float)) and isinstance(en_t, (int, float))):
            return False, f"segment[{idx}] 타임스탬프 형식 오류"
        if not (math.isfinite(st) and math.isfinite(en_t)) or st < 0 or en_t <= st:
            return False, f"segment[{idx}] 타임스탬프 범위 오류 ({st}~{en_t})"
        if not isinstance(en, str) or not en.strip():
            return False, f"segment[{idx}] 영문 텍스트 누락"
    return True, "ok"


def load_existing_valid_doc(path: Path) -> dict[str, Any] | None:
    """기존 JSON을 읽어 유효한 ShadowBook 자막 파일이면 반환하고, 손상/비호환이면 None 반환."""
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    ok, _ = is_valid_shadowbook_doc(doc)
    return doc if ok else None


def decode_text_bytes(raw: bytes) -> str:
    """UTF-8, UTF-16, CP949(한국 Windows ANSI), CP1252 순으로 인코딩을 자동 감지해 디코딩한다."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "cp949", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def read_reference_document(doc_path: Path) -> str:
    """txt / docx / rtf / pdf 원문 파일에서 본문 텍스트를 추출한다."""
    ext = doc_path.suffix.lower()
    try:
        if ext == ".txt":
            return decode_text_bytes(doc_path.read_bytes())

        if ext == ".docx":
            try:
                from docx import Document
            except ImportError:
                print(f"  [경고] python-docx 미설치로 {doc_path.name}을(를) 건너뜁니다. (pip install python-docx)")
                return ""
            doc = Document(str(doc_path))
            return "\n\n".join(p.text.strip() for p in doc.paragraphs if p.text and p.text.strip())

        if ext == ".rtf":
            try:
                from striprtf.striprtf import rtf_to_text
            except ImportError:
                print(f"  [경고] striprtf 미설치로 {doc_path.name}을(를) 건너뜁니다. (pip install striprtf)")
                return ""
            raw = doc_path.read_text(encoding="utf-8", errors="replace")
            return rtf_to_text(raw)

        if ext == ".pdf":
            try:
                from pypdf import PdfReader
            except ImportError:
                print(f"  [경고] pypdf 미설치로 {doc_path.name}을(를) 건너뜁니다. (pip install pypdf)")
                return ""
            reader = PdfReader(str(doc_path))
            pages: list[str] = []
            for page in reader.pages:
                txt = page.extract_text() or ""
                if not txt.strip():
                    continue
                # 단독 페이지 번호 줄 제거 및 하이픈 줄바꿈 복원
                cleaned_lines = [
                    ln for ln in txt.splitlines()
                    if not re.match(r"^\s*(?:page\s*)?\d+\s*$", ln, re.IGNORECASE)
                ]
                joined = "\n".join(cleaned_lines)
                joined = re.sub(r"([A-Za-z])-\n([A-Za-z])", r"\1\2", joined)
                pages.append(joined)
            full_text = "\n\n".join(pages).strip()
            if len(full_text) < 50:
                print(f"  [경고] {doc_path.name}에서 텍스트를 추출하지 못했습니다(스캔 PDF 가능). WhisperX 원문을 사용합니다.")
                return ""
            return full_text
    except Exception as exc:  # noqa: BLE001
        print(f"  [경고] {doc_path.name} 읽기 실패 ({exc}) — WhisperX 원문을 사용합니다.")
        return ""
    return ""


def is_clean_punctuated_text(raw_text: str) -> tuple[bool, str]:
    """원문 텍스트에 문장 부호(마침표 등)가 정상적으로 들어있는지 검사한다 (거친 OCR/무구두점 텍스트 방어)."""
    words = re.findall(r"[A-Za-z0-9'’]+", raw_text)
    if len(words) < 20:
        return False, "텍스트 분량 부족"
    punct_count = len(re.findall(r"[.?!]", raw_text))
    avg_words_per_sent = len(words) / max(punct_count, 1)
    if punct_count == 0 or avg_words_per_sent > 45:
        return False, f"문장 부호 부족 (문장당 평균 {avg_words_per_sent:.0f}단어 — 구두점 누락/OCR 초안 추정)"
    return True, "ok"


def _split_long_sentence(sentence: str, max_words: int = 26, min_chunk: int = 8) -> list[str]:
    """고전 소설의 만연체 등 지나치게 긴 문장을 세미콜론·콜론·대시·따옴표·쉼표 기준으로 자연스럽게 절 분할한다."""
    words = sentence.split()
    if len(words) <= max_words:
        return [sentence]

    # 우선순위: 1) 강한 절 구분(; : — --)  2) 대화 따옴표 끝(’ ” ")  3) 쉼표(,)
    break_groups = (
        re.compile(r"[;:—]$|--$"),
        re.compile(r"[’”\"'\)\]]$"),
        re.compile(r",$"),
    )

    result: list[str] = []
    remaining = words

    while len(remaining) > max_words:
        split_at = -1
        # max_words 범위 안에서 가능한 뒤쪽(자연스러운 길이)의 구분점을 찾는다
        search_end = min(len(remaining) - min_chunk, max_words)
        if search_end < min_chunk:
            break

        for pat in break_groups:
            for idx in range(search_end, min_chunk - 1, -1):
                if pat.search(remaining[idx - 1]):
                    split_at = idx
                    break
            if split_at != -1:
                break

        # 구두점이 전혀 없는 초장문일 때만 max_words 위치에서 안전 분할
        if split_at == -1:
            split_at = max_words

        result.append(" ".join(remaining[:split_at]).strip())
        remaining = remaining[split_at:]

    if remaining:
        result.append(" ".join(remaining).strip())

    return [r for r in result if r]


def split_txt_sentences(raw_text: str, max_words: int = 26) -> list[str]:
    """기존 원문을 자연스러운 영어 문장(긴 문장은 절) 단위로 분리한다."""
    text = raw_text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]
    sentences: list[str] = []

    for para in paragraphs:
        joined = re.sub(r"\s+", " ", para).strip()
        tokens = joined.split(" ")
        buf: list[str] = []
        for tok in tokens:
            buf.append(tok)
            clean_tok = tok.rstrip('"\')]}”’')
            if (
                clean_tok
                and clean_tok[-1] in ".?!"
                and not ABBREV_PATTERN.search(clean_tok)
            ):
                sentences.extend(_split_long_sentence(" ".join(buf).strip(), max_words=max_words))
                buf = []
        if buf:
            sentences.extend(_split_long_sentence(" ".join(buf).strip(), max_words=max_words))

    return [s for s in sentences if s]


def normalize_word(w: str) -> str:
    # 유니코드 아포스트로피(’ ‘) 통일 후 알파벳/숫자/아포스트로피만 유지
    unified = w.replace("\u2019", "'").replace("\u2018", "'").replace("\u2032", "'")
    return re.sub(r"[^a-z0-9']+", "", unified.lower())


def _is_sentence_end_token(token: str) -> bool:
    clean = token.rstrip('"\')]}”’…')
    if not clean or clean[-1] not in ".?!":
        return False
    if clean.endswith("..."):
        return False
    if ABBREV_PATTERN.search(clean):
        return False
    return True


def group_words_into_sentences(
    aligned_segments: list[dict[str, Any]],
    max_words: int = 28,
    max_duration: float = 18.0,
) -> list[dict[str, Any]]:
    """WhisperX 단어 타임스탬프를 완전한 영어 문장 카드로 재조합한다.
    누락된 단어 타임스탬프는 반드시 부모 WhisperX 세그먼트 범위 안에서만 보간한다.
    """
    words: list[dict[str, Any]] = []
    for seg in aligned_segments:
        seg_start = float(seg.get("start", 0.0))
        seg_end = float(seg.get("end", seg_start))
        if seg_end <= seg_start:
            seg_end = seg_start + 0.1
        seg_words = seg.get("words") or []
        if seg_words:
            local_words: list[dict[str, Any]] = []
            for w in seg_words:
                txt = str(w.get("word", "")).strip()
                if not txt:
                    continue
                ws = w.get("start")
                we = w.get("end")
                local_words.append(
                    {
                        "word": txt,
                        "start": float(ws) if ws is not None and math.isfinite(float(ws)) else None,
                        "end": float(we) if we is not None and math.isfinite(float(we)) else None,
                    }
                )
            if not local_words:
                continue

            # 부모 세그먼트 [seg_start, seg_end] 안에서 연속 누락 단어 구간을 글자 수 비례 보간
            n = len(local_words)
            i = 0
            while i < n:
                if local_words[i]["start"] is not None and local_words[i]["end"] is not None:
                    i += 1
                    continue
                run_start = i
                while i < n and (local_words[i]["start"] is None or local_words[i]["end"] is None):
                    i += 1
                run_end = i  # exclusive

                left_t = (
                    local_words[run_start - 1]["end"]
                    if run_start > 0 and local_words[run_start - 1]["end"] is not None
                    else seg_start
                )
                right_t = (
                    local_words[run_end]["start"]
                    if run_end < n and local_words[run_end]["start"] is not None
                    else seg_end
                )
                left_t = max(seg_start, left_t)
                right_t = max(left_t + 0.05, min(seg_end, right_t) if right_t >= left_t else seg_end)
                span = max(0.05, right_t - left_t)

                weights = [max(1, len(local_words[j]["word"])) for j in range(run_start, run_end)]
                total_w = sum(weights)
                cur = left_t
                for offset, j in enumerate(range(run_start, run_end)):
                    share = span * (weights[offset] / total_w)
                    nxt_t = right_t if j == run_end - 1 else cur + share
                    if local_words[j]["start"] is None:
                        local_words[j]["start"] = cur
                    if local_words[j]["end"] is None or local_words[j]["end"] <= local_words[j]["start"]:
                        local_words[j]["end"] = max(local_words[j]["start"] + 0.03, nxt_t)
                    cur = nxt_t

            words.extend(local_words)
        else:
            txt = str(seg.get("text", "")).strip()
            if txt:
                words.append({"word": txt, "start": seg_start, "end": seg_end})

    if not words:
        return []

    sentences: list[dict[str, Any]] = []
    buf: list[dict[str, Any]] = []

    def flush() -> None:
        if not buf:
            return
        text = " ".join(item["word"] for item in buf).strip()
        text = re.sub(r"\s+([,.;:?!])", r"\1", text)
        st = round(buf[0]["start"], 2)
        en = round(max(buf[-1]["end"], st + 0.05), 2)
        sentences.append(
            {
                "id": len(sentences),
                "start": st,
                "end": en,
                "en": text,
                "ko": "",
            }
        )
        buf.clear()

    for w in words:
        buf.append(w)
        token = w["word"].rstrip('"\')]}”’')
        duration = buf[-1]["end"] - buf[0]["start"]

        is_sentence_end = _is_sentence_end_token(w["word"])
        is_long_clause_break = (
            (len(buf) >= max_words or duration >= max_duration)
            and bool(token)
            and token[-1] in ",;:"
        )
        is_hard_cap = len(buf) >= max_words + 12 or duration >= max_duration + 8.0

        if is_sentence_end or is_long_clause_break or is_hard_cap:
            flush()

    flush()
    return sentences


def _extract_asr_words(aligned_segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    asr_words: list[dict[str, Any]] = []
    for seg in aligned_segments:
        for w in seg.get("words") or []:
            tok = str(w.get("word", "")).strip()
            if tok and w.get("start") is not None and w.get("end") is not None:
                asr_words.append(
                    {
                        "word": tok,
                        "norm": normalize_word(tok),
                        "start": float(w["start"]),
                        "end": float(w["end"]),
                    }
                )
    return asr_words


def _align_sentence_slice(
    aligned_segments: list[dict[str, Any]],
    asr_words: list[dict[str, Any]],
    ref_sentences: list[str],
    source_label: str,
    preserve_unmatched_edges: bool = False,
) -> tuple[list[dict[str, Any]] | None, float]:
    """문장 슬라이스(1:1 txt 또는 책 전체 txt의 추출 구간)를 ASR 단어 타임스탬프에 정렬한다."""
    ref_words: list[str] = []
    sent_ranges: list[tuple[int, int]] = []
    for sent in ref_sentences:
        start_idx = len(ref_words)
        for tok in sent.split():
            norm = normalize_word(tok)
            if norm:
                ref_words.append(norm)
        end_idx = len(ref_words)
        sent_ranges.append((start_idx, end_idx))

    if not ref_words or len(asr_words) < 8:
        return None, 0.0

    asr_norms = [w["norm"] for w in asr_words]
    matcher = difflib.SequenceMatcher(None, ref_words, asr_norms, autojunk=False)

    # 인트로 멘트("Chapter One of Alice's...")의 우연한 1단어 오매칭을 막기 위해
    # 2단어 이상 연속 일치 블록을 우선 채택하고, 1단어 블록은 인접 블록 근처(8단어 이내)일 때만 허용한다.
    raw_blocks = [b for b in matcher.get_matching_blocks() if b.size > 0]
    anchor_blocks = [b for b in raw_blocks if b.size >= 2]
    ref_to_asr: dict[int, int] = {}
    for b in raw_blocks:
        if b.size >= 2 or not anchor_blocks:
            for offset in range(b.size):
                ref_to_asr[b.a + offset] = b.b + offset
        else:
            # 1단어 매칭은 앞뒤 앵커 블록에서 8단어 이내일 때만 채택
            near_anchor = any(
                abs(b.b - ab.b) <= 8 or abs(b.b - (ab.b + ab.size)) <= 8
                for ab in anchor_blocks
            )
            if near_anchor:
                ref_to_asr[b.a] = b.b

    ref_cov = len(ref_to_asr) / max(len(ref_words), 1)
    asr_cov = len(set(ref_to_asr.values())) / max(len(asr_words), 1)
    if preserve_unmatched_edges:
        match_ratio = asr_cov
        if asr_cov < 0.55 or len(ref_to_asr) < 8:
            return None, match_ratio
    else:
        match_ratio = min(ref_cov, asr_cov)
        if match_ratio < 0.55:
            return None, match_ratio

    print(f"  [원문 매칭] {source_label} 적용 완료 (원문 {ref_cov:.0%} / 음성 {asr_cov:.0%})")
    asr_fallback_sents = group_words_into_sentences(aligned_segments)
    results: list[dict[str, Any]] = []
    matched_asr_all = sorted(ref_to_asr.values())
    first_matched_asr = matched_asr_all[0]
    last_matched_asr = matched_asr_all[-1]

    # 오디오 앞부분에 책 본문에 없는 인트로 멘트("Chapter One" 등)가 있으면 보존
    if preserve_unmatched_edges and first_matched_asr > 0:
        first_time = asr_words[first_matched_asr]["start"]
        if first_time >= 1.2:
            for seg in asr_fallback_sents:
                if seg["end"] <= first_time + 0.15:
                    results.append(dict(seg))

    last_end = results[-1]["end"] if results else 0.0
    total_end = asr_words[-1]["end"]

    # 문장별 매칭 신뢰도 검사: 실제 음성에 매칭된 원문 문장만 채택하고, 가짜 타임스탬프는 절대 생성하지 않는다.
    active_sent_indices = [
        idx
        for idx, (s_idx, e_idx) in enumerate(sent_ranges)
        if any(i in ref_to_asr for i in range(s_idx, e_idx))
    ]
    if not active_sent_indices:
        return None, 0.0

    start_sent_i = active_sent_indices[0]
    end_sent_i = active_sent_indices[-1]
    skipped_unmatched = 0

    for idx in range(start_sent_i, end_sent_i + 1):
        sent = ref_sentences[idx]
        s_idx, e_idx = sent_ranges[idx]
        sent_len = max(1, e_idx - s_idx)
        matched_asr_indices = [ref_to_asr[i] for i in range(s_idx, e_idx) if i in ref_to_asr]
        sent_cov = len(matched_asr_indices) / sent_len

        # 4단어 이상 문장에서 25% 미만 매칭이거나 전혀 매칭되지 않으면 가짜 시간을 만들지 않고 건너뜀
        if not matched_asr_indices or (sent_len >= 4 and sent_cov < 0.25):
            skipped_unmatched += 1
            continue

        st = asr_words[min(matched_asr_indices)]["start"]
        en = asr_words[max(matched_asr_indices)]["end"]

        # 직전 매칭 문장과 현재 문장 사이에 실제 음성이 2.5초 이상 비어 있으면 WhisperX ASR 문장으로 채움
        if st - last_end >= 2.5:
            gap_segs = [
                s for s in asr_fallback_sents
                if s["start"] >= last_end - 0.1 and s["end"] <= st + 0.15
            ]
            for gs in gap_segs:
                g_st = max(last_end, gs["start"])
                g_en = min(st, gs["end"])
                if g_en > g_st + 0.05:
                    results.append(
                        {"id": 0, "start": round(g_st, 2), "end": round(g_en, 2), "en": gs["en"], "ko": ""}
                    )
                    last_end = g_en

        if st < last_end:
            st = last_end
        en = min(total_end, en)
        if en <= st:
            en = min(total_end, st + 0.1)
            if en <= st:
                continue
        last_end = en
        results.append({"id": 0, "start": round(st, 2), "end": round(en, 2), "en": sent, "ko": ""})

    if skipped_unmatched > 0:
        print(f"  [원문 보정] 음성에 없는 원문 문장 {skipped_unmatched}개 제외 (가짜 타임스탬프 방지)")

    # 오디오 뒷부분에 책 본문에 없는 아웃트로 멘트가 있으면 보존
    if preserve_unmatched_edges and last_matched_asr < len(asr_words) - 1:
        last_time = asr_words[last_matched_asr]["end"]
        if total_end - last_time >= 1.2:
            for seg in asr_fallback_sents:
                if seg["start"] >= last_time - 0.15:
                    s_copy = dict(seg)
                    if s_copy["start"] < last_end:
                        s_copy["start"] = last_end
                    s_copy["end"] = min(total_end, s_copy["end"])
                    if s_copy["end"] > s_copy["start"] + 0.05:
                        results.append(s_copy)
                        last_end = s_copy["end"]

    if not results:
        return None, 0.0

    for new_id, seg in enumerate(results):
        seg["id"] = new_id
    return results, match_ratio


class BookTextMatcher:
    """책 전체가 담긴 단일 .txt 파일에서 각 챕터 MP3에 해당하는 문장 구간을 고속 탐색한다."""

    def __init__(self, txt_path: Path, shingle_size: int = 4) -> None:
        self.txt_path = txt_path
        self.shingle_size = shingle_size
        raw_text = read_reference_document(txt_path)
        ok, reason = is_clean_punctuated_text(raw_text)
        if not ok:
            print(f"  [원문 제외] {txt_path.name}: {reason} -> WhisperX 원문을 사용합니다.")
            raw_text = ""
        self.sentences = split_txt_sentences(raw_text)
        self.words: list[str] = []
        self.word_to_sent: list[int] = []
        for s_idx, sent in enumerate(self.sentences):
            for tok in sent.split():
                norm = normalize_word(tok)
                if norm:
                    self.words.append(norm)
                    self.word_to_sent.append(s_idx)

        self.shingle_index: dict[tuple[str, ...], list[int]] = {}
        k = self.shingle_size
        for i in range(max(0, len(self.words) - k + 1)):
            key = tuple(self.words[i : i + k])
            self.shingle_index.setdefault(key, []).append(i)

        self.cursor_word_idx = 0

    def _find_window(self, asr_norms: list[str], min_pos: int) -> tuple[int, int] | None:
        k = self.shingle_size
        if len(asr_norms) < k or not self.words:
            return None

        # offset = book_pos - asr_pos 가 가장 밀집된 구간(버킷 60단어 단위)을 찾는다
        buckets: dict[int, list[tuple[int, int]]] = {}
        for a_idx in range(len(asr_norms) - k + 1):
            key = tuple(asr_norms[a_idx : a_idx + k])
            hits = self.shingle_index.get(key)
            if not hits or len(hits) > 12:
                continue
            for b_idx in hits:
                if b_idx < min_pos:
                    continue
                bucket = (b_idx - a_idx) // 60
                buckets.setdefault(bucket, []).append((a_idx, b_idx))

        if not buckets:
            return None

        best_bucket = max(buckets.keys(), key=lambda bk: len(buckets[bk]))
        cluster: list[tuple[int, int]] = []
        for bk in (best_bucket - 1, best_bucket, best_bucket + 1):
            cluster.extend(buckets.get(bk, []))

        if len(cluster) < 3:
            return None

        b_positions = [b for _, b in cluster]
        margin = 140
        start_w = max(0, min(b_positions) - margin)
        end_w = min(len(self.words) - 1, max(b_positions) + margin)
        return start_w, end_w

    def align_chapter(self, aligned_segments: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        asr_words = _extract_asr_words(aligned_segments)
        if len(asr_words) < 10 or not self.sentences:
            return None

        asr_norms = [w["norm"] for w in asr_words]
        # 직전 챕터 끝 지점 근처부터 우선 탐색 후, 못 찾으면 책 전체에서 재탐색
        window = self._find_window(asr_norms, max(0, self.cursor_word_idx - 200))
        if window is None and self.cursor_word_idx > 0:
            window = self._find_window(asr_norms, 0)
        if window is None:
            print(f"  [경고] {self.txt_path.name}에서 현재 챕터 구간을 찾지 못해 WhisperX 원문을 사용합니다.")
            return None

        start_w, end_w = window
        start_s = self.word_to_sent[start_w]
        end_s = self.word_to_sent[end_w]
        slice_sents = self.sentences[start_s : end_s + 1]

        aligned_out, ratio = _align_sentence_slice(
            aligned_segments=aligned_segments,
            asr_words=asr_words,
            ref_sentences=slice_sents,
            source_label=f"{self.txt_path.name} (문장 #{start_s + 1}~#{end_s + 1})",
            preserve_unmatched_edges=True,
        )
        if aligned_out is None:
            print(
                f"  [경고] {self.txt_path.name} 구간 매칭률이 낮아({ratio:.0%}) WhisperX 원문을 사용합니다."
            )
            return None

        self.cursor_word_idx = max(self.cursor_word_idx, end_w - 80)
        return aligned_out


def align_with_reference_txt(
    aligned_segments: list[dict[str, Any]],
    txt_path: Path,
) -> list[dict[str, Any]]:
    """WhisperX 단어 타임스탬프에 1:1 원문(txt/docx/rtf/pdf) 문장을 매핑해 오타를 제거한다."""
    raw_text = read_reference_document(txt_path)
    ok, reason = is_clean_punctuated_text(raw_text)
    if not ok:
        print(f"  [원문 제외] {txt_path.name}: {reason} -> WhisperX 원문을 사용합니다.")
        return group_words_into_sentences(aligned_segments)
    ref_sentences = split_txt_sentences(raw_text)
    if not ref_sentences:
        return group_words_into_sentences(aligned_segments)

    asr_words = _extract_asr_words(aligned_segments)
    aligned_out, ratio = _align_sentence_slice(
        aligned_segments=aligned_segments,
        asr_words=asr_words,
        ref_sentences=ref_sentences,
        source_label=txt_path.name,
        preserve_unmatched_edges=False,
    )
    if aligned_out is None:
        print(
            f"  [경고] {txt_path.name} 원문 매칭률이 낮아({ratio:.0%}) WhisperX 인식 텍스트를 사용합니다."
        )
        return group_words_into_sentences(aligned_segments)
    return aligned_out


class GeminiTranslator:
    """세션 단위로 모델 쿨다운/비활성 상태를 공유하며 구조화 응답 검증을 수행하는 번역기."""

    def __init__(self, api_key: str, models: list[str] | None = None) -> None:
        self.api_key = api_key
        self.models = list(models or DEFAULT_GEMINI_MODELS)
        self.disabled_models: set[str] = set()
        self.cooldown_until: dict[str, float] = {}

    def _get_candidate_models(self) -> list[str]:
        now = time.time()
        ready = [
            m for m in self.models
            if m not in self.disabled_models and self.cooldown_until.get(m, 0.0) <= now
        ]
        if ready:
            return ready
        # 모든 생존 모델이 쿨다운 중이면 가장 빨리 풀리는 모델 1개를 짧게 대기 후 시도
        alive = [m for m in self.models if m not in self.disabled_models]
        if not alive:
            return []
        soonest = min(alive, key=lambda m: self.cooldown_until.get(m, 0.0))
        wait_s = max(0.0, min(30.0, self.cooldown_until.get(soonest, 0.0) - now))
        if wait_s > 0.5:
            print(f"    [쿨다운 대기] 모든 모델 혼잡 — {wait_s:.0f}초 대기 후 {soonest} 재시도...")
            time.sleep(wait_s)
        return [soonest]

    def _call_once(
        self,
        items: list[dict[str, Any]],
        context_items: list[dict[str, Any]],
    ) -> dict[int, str]:
        expected_ids = {int(it["id"]) for it in items}
        payload_items = [{"id": int(it["id"]), "en": it["en"]} for it in items]

        context_block = ""
        if context_items:
            ctx_lines = []
            for c in context_items[-3:]:
                ko_part = f" => {c['ko']}" if c.get("ko") else ""
                ctx_lines.append(f"- {c['en']}{ko_part}")
            context_block = (
                "Previous sentences for tone/pronoun/character-name consistency ONLY "
                "(DO NOT translate or include these in the output JSON):\n"
                + "\n".join(ctx_lines)
                + "\n\n"
            )

        prompt = (
            "You are a professional English-to-Korean literary and audiobook translator.\n"
            "Translate each English sentence in the Input JSON array into natural, clear Korean.\n"
            "Rules:\n"
            "1. Preserve every `id` from Input exactly once.\n"
            "2. Return ONLY a JSON array of objects: [{\"id\": 0, \"ko\": \"...\"}, ...].\n"
            "3. Every `ko` must be a non-empty Korean string. Never return null, omit, or merge items.\n\n"
            f"{context_block}"
            f"Input:\n{json.dumps(payload_items, ensure_ascii=False)}"
        )

        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "id": {"type": "INTEGER"},
                            "ko": {"type": "STRING"},
                        },
                        "required": ["id", "ko"],
                    },
                },
            },
        }

        last_err = ""
        retry_waits = (4, 10)
        for round_idx in range(len(retry_waits) + 1):
            candidates = self._get_candidate_models()
            if not candidates:
                print("  [경고] 사용 가능한 Gemini 모델이 모두 소진되어 번역을 건너뜁니다.")
                return {}
            for model in candidates:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                try:
                    resp = requests.post(
                        url,
                        headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                        json=body,
                        timeout=(15, 75),
                    )
                    if resp.status_code == 404:
                        self.disabled_models.add(model)
                        last_err = f"{model} HTTP 404 (세션 제외)"
                        continue
                    if resp.status_code in (401, 403):
                        print(f"  [오류] Gemini API 인증/권한 오류 (HTTP {resp.status_code}) — API 키를 확인하세요.")
                        self.disabled_models.update(self.models)
                        return {}
                    if resp.status_code == 429:
                        err_txt = resp.text[:240].lower()
                        if "perday" in err_txt or "daily" in err_txt or "quota" in err_txt and "minute" not in err_txt:
                            self.disabled_models.add(model)
                            last_err = f"{model} 일일 할당량 소진 (세션 제외)"
                        else:
                            self.cooldown_until[model] = time.time() + 45.0
                            last_err = f"{model} HTTP 429 (45초 쿨다운)"
                        continue
                    if resp.status_code in (500, 503):
                        self.cooldown_until[model] = time.time() + 15.0
                        last_err = f"{model} HTTP {resp.status_code}"
                        time.sleep(1.5)
                        continue
                    if not resp.ok:
                        err_msg = ""
                        try:
                            err_msg = resp.json().get("error", {}).get("message", "")[:140]
                        except Exception:  # noqa: BLE001
                            err_msg = resp.text[:140]
                        last_err = f"{model} HTTP {resp.status_code} ({err_msg})"
                        time.sleep(1.0)
                        continue

                    data = resp.json()
                    cand = (data.get("candidates") or [{}])[0]
                    finish_reason = cand.get("finishReason", "")
                    if finish_reason and finish_reason not in ("STOP", "FINISH_REASON_UNSPECIFIED"):
                        last_err = f"{model} finishReason={finish_reason}"
                    parts = cand.get("content", {}).get("parts") or []
                    if not parts or "text" not in parts[0]:
                        last_err = f"{model} 빈 응답"
                        continue

                    parsed = json.loads(parts[0]["text"].strip())
                    if not isinstance(parsed, list):
                        last_err = f"{model} 배열이 아닌 JSON 응답"
                        continue

                    out: dict[int, str] = {}
                    for row in parsed:
                        if not isinstance(row, dict) or "id" not in row or "ko" not in row:
                            continue
                        try:
                            rid = int(row["id"])
                        except (TypeError, ValueError):
                            continue
                        if rid not in expected_ids or rid in out:
                            continue
                        raw_ko = row["ko"]
                        if not isinstance(raw_ko, str):
                            continue
                        ko = raw_ko.strip()
                        if not ko or ko.lower() in ("none", "null"):
                            continue
                        out[rid] = ko

                    if out:
                        return out
                    last_err = f"{model} 유효한 번역 항목 0건"
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{model}: {type(exc).__name__}"
                    time.sleep(1.5)

            if round_idx < len(retry_waits):
                wait_sec = retry_waits[round_idx]
                print(
                    f"    [재시도] 일시적 API 혼잡({last_err}) — {wait_sec}초 후 재시도 ({round_idx + 2}/{len(retry_waits) + 1})..."
                )
                time.sleep(wait_sec)

        print(f"  [경고] 번역 배치 실패 ({last_err}) — 해당 구간은 영문만 유지합니다.")
        return {}

    def translate_batch(
        self,
        items: list[dict[str, Any]],
        context_items: list[dict[str, Any]] | None = None,
    ) -> dict[int, str]:
        """배치 번역 후 누락된 ID가 있으면 누락분만 1회 보완 재요청한다."""
        ctx = context_items or []
        result = self._call_once(items, ctx)
        missing = [it for it in items if int(it["id"]) not in result]
        if missing and len(missing) < len(items):
            print(f"    [누락 보완] 응답에서 빠진 {len(missing)}문장 재요청...")
            time.sleep(0.8)
            retry_res = self._call_once(missing, ctx)
            result.update(retry_res)
        return result


def translate_batch_gemini(
    items: list[dict[str, Any]],
    api_key: str,
    models: list[str],
    context_items: list[dict[str, Any]] | None = None,
) -> dict[int, str]:
    """호환 래퍼: 단발 호출용 Gemini 배치 번역."""
    return GeminiTranslator(api_key, models).translate_batch(items, context_items)


def translate_segments(
    segments: list[dict[str, Any]],
    api_key: str,
    batch_size: int = 35,
    translator: GeminiTranslator | None = None,
    on_batch_done: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """전체 세그먼트 중 ko가 비어 있는 문장을 배치 번역하고, 매 배치 성공 시 체크포인트를 저장한다.
    반환값: (이번에 번역된 문장 수, 끝까지 미번역으로 남은 문장 수)
    """
    tr = translator or GeminiTranslator(api_key, DEFAULT_GEMINI_MODELS)
    idx_by_id = {int(s["id"]): idx for idx, s in enumerate(segments)}
    targets = [s for s in segments if not (isinstance(s.get("ko"), str) and s["ko"].strip())]
    if not targets:
        return 0, 0

    translated_now = 0
    total_batches = (len(targets) + batch_size - 1) // batch_size
    for b_idx in range(total_batches):
        chunk = targets[b_idx * batch_size : (b_idx + 1) * batch_size]
        first_pos = idx_by_id.get(int(chunk[0]["id"]), 0)
        context_items = segments[max(0, first_pos - 3) : first_pos]

        print(f"  [한글 번역] 배치 {b_idx + 1}/{total_batches} ({len(chunk)}문장)...")
        translated = tr.translate_batch(chunk, context_items=context_items)
        batch_hits = 0
        for seg in chunk:
            sid = int(seg["id"])
            if sid in translated:
                seg["ko"] = translated[sid]
                batch_hits += 1
        translated_now += batch_hits
        if batch_hits > 0 and on_batch_done is not None:
            on_batch_done()
        if b_idx + 1 < total_batches:
            time.sleep(0.8)

    remaining = sum(1 for s in segments if not (isinstance(s.get("ko"), str) and s["ko"].strip()))
    return translated_now, remaining


def format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    h = ms_total // 3_600_000
    m = (ms_total % 3_600_000) // 60_000
    s = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(segments: list[dict[str, Any]], srt_path: Path) -> None:
    lines: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        lines.append(str(idx))
        lines.append(f"{format_srt_time(seg['start'])} --> {format_srt_time(seg['end'])}")
        lines.append(seg["en"])
        if seg.get("ko"):
            lines.append(seg["ko"])
        lines.append("")
    srt_path.write_text("\n".join(lines), encoding="utf-8")


def find_exact_reference_doc(audio_path: Path) -> Path | None:
    """오디오와 파일명이 1:1로 일치하는 원문을 txt > docx > rtf > pdf 순으로 찾는다."""
    for ext in DOC_PRIORITY:
        candidate = audio_path.with_suffix(ext)
        if candidate.is_file():
            return candidate
    return None


def find_shared_book_txt(
    audio_path: Path,
    root_dir: Path,
    explicit_book_txt: Path | None,
) -> Path | None:
    """1:1 매칭 원문이 없을 때, 동일 폴더의 책 전체 원문(단일 파일)만 안전하게 찾는다.
    (다른 책이 섞일 수 있는 상위 폴더 자동 탐색은 금지 — 상위 공용 원문은 --book-txt로 명시)
    """
    if explicit_book_txt is not None:
        return explicit_book_txt

    search_dir = audio_path.parent
    if not search_dir.is_dir():
        return None
    sibling_audios = [
        p for p in search_dir.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS
    ]
    sibling_stems = {p.stem.lower() for p in sibling_audios}

    for ext in DOC_PRIORITY:
        candidates = sorted(
            p
            for p in search_dir.iterdir()
            if p.is_file()
            and p.suffix.lower() == ext
            and p.stem.lower() not in IGNORED_DOC_STEMS
        )
        if len(sibling_audios) > 1:
            candidates = [p for p in candidates if p.stem.lower() not in sibling_stems]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            break
    return None


def _transcribe_with_oom_fallback(
    whisper_model: Any,
    audio: Any,
    batch_size: int,
) -> dict[str, Any]:
    """CUDA OOM 발생 시 배치 크기를 절반씩 줄여(16->8->4->2) 자동 재시도한다."""
    cur_bs = max(1, int(batch_size))
    while True:
        try:
            return whisper_model.transcribe(audio, batch_size=cur_bs, language="en")
        except RuntimeError as exc:
            if "out of memory" in str(exc).lower() and cur_bs > 1:
                next_bs = max(1, cur_bs // 2)
                print(f"  [VRAM 부족] CUDA OOM 감지 — batch_size {cur_bs} -> {next_bs} 축소 재시도...")
                try:
                    import torch
                    torch.cuda.empty_cache()
                except Exception:  # noqa: BLE001
                    pass
                cur_bs = next_bs
                continue
            raise


def process_audio_file(
    audio_path: Path,
    whisper_model: Any,
    align_model: Any,
    align_metadata: Any,
    device: str,
    batch_size: int,
    api_key: str | None,
    export_srt: bool,
    force: bool,
    book_matcher: BookTextMatcher | None = None,
    ignore_txt: bool = False,
    translator: GeminiTranslator | None = None,
) -> str:
    """단일 오디오 파일을 처리한다. 반환 상태: 'ok' | 'partial' | 'skipped'"""
    out_json = audio_path.with_suffix(".json")

    if out_json.exists() and not force:
        existing_doc = load_existing_valid_doc(out_json)
        if existing_doc is not None:
            segs = validate_and_fix_segments(existing_doc.get("segments", []), existing_doc.get("duration"))
            existing_doc["segments"] = segs
            missing_ko = sum(1 for s in segs if not s.get("ko"))
            if missing_ko == 0 or not api_key:
                print(f"[건너뜀] 이미 완료: {out_json.name} ({len(segs)}문장)")
                return "skipped"

            # 유효한 영문 체크포인트가 있고 미번역이 남았으면 GPU 건너뛰고 번역만 이어하기
            print(f"\n[번역 이어하기] {out_json.name} (미번역 {missing_ko}/{len(segs)}문장)")

            def save_resume_cp() -> None:
                existing_doc["segments"] = validate_and_fix_segments(segs, existing_doc.get("duration"))
                atomic_write_json(out_json, existing_doc)

            _, rem = translate_segments(
                segs, api_key, translator=translator, on_batch_done=save_resume_cp
            )
            save_resume_cp()
            if export_srt:
                write_srt(existing_doc["segments"], audio_path.with_suffix(".srt"))
            if rem > 0:
                print(f"  [부분 완료] {out_json.name} (미번역 {rem}문장 잔여 — 추후 재실행 시 이어하기 가능)")
                return "partial"
            print(f"  [이어하기 완료] {out_json.name}")
            return "ok"
        print(f"  [복구] 손상된 기존 JSON 감지 — 재변환 진행: {out_json.name}")

    if force and out_json.exists() and load_existing_valid_doc(out_json) is not None:
        try:
            shutil.copy2(out_json, out_json.with_suffix(".json.bak"))
        except OSError:
            pass

    import whisperx  # 지연 임포트

    print(f"\n[변환 시작] {audio_path.name}")
    t0 = time.time()

    audio = whisperx.load_audio(str(audio_path))
    duration = round(len(audio) / 16000.0, 2)

    print("  1) Whisper 음성 인식 중...")
    result = _transcribe_with_oom_fallback(whisper_model, audio, batch_size)

    print("  2) wav2vec2 단어 단위 정밀 정렬 중...")
    aligned = whisperx.align(
        result["segments"],
        align_model,
        align_metadata,
        audio,
        device,
        return_char_alignments=False,
    )

    exact_doc = None if ignore_txt else find_exact_reference_doc(audio_path)
    if exact_doc is not None:
        raw_segments = align_with_reference_txt(aligned["segments"], exact_doc)
    elif book_matcher is not None:
        matched = book_matcher.align_chapter(aligned["segments"])
        raw_segments = matched if matched is not None else group_words_into_sentences(aligned["segments"])
    else:
        raw_segments = group_words_into_sentences(aligned["segments"])

    segments = validate_and_fix_segments(raw_segments, duration=duration)
    doc = {
        "version": 1,
        "title": audio_path.stem,
        "language": "en",
        "duration": duration,
        "segments": segments,
    }

    # 1차 체크포인트: WhisperX 정렬 완료 직후 영문 JSON 즉시 원자적 저장
    atomic_write_json(out_json, doc)
    print(f"  [체크포인트 저장] 영문 {len(segments)}문장 저장 완료 ({time.time() - t0:.1f}초)")

    remaining_ko = 0
    if api_key:
        print("  3) 한글 해석 생성 중 (Gemini API, 배치별 체크포인트 저장)...")

        def save_batch_cp() -> None:
            doc["segments"] = validate_and_fix_segments(segments, duration=duration)
            atomic_write_json(out_json, doc)

        _, remaining_ko = translate_segments(
            segments, api_key, translator=translator, on_batch_done=save_batch_cp
        )
        save_batch_cp()
    else:
        print("  3) 한글 번역 건너뜀 (추후 --translate-only 가능)")

    if export_srt and doc["segments"]:
        out_srt = audio_path.with_suffix(".srt")
        write_srt(doc["segments"], out_srt)
        print(f"  [SRT 저장] {out_srt.name}")

    if api_key and remaining_ko > 0:
        print(f"  [부분 완료] {out_json.name} ({len(doc['segments'])}문장, 미번역 {remaining_ko}문장 잔여, {time.time() - t0:.1f}초)")
        return "partial"

    print(f"  [저장 완료] {out_json.name} ({len(doc['segments'])}문장, {time.time() - t0:.1f}초)")
    return "ok"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="영어 오디오북 MP3 -> WhisperX 정밀 타임스탬프 JSON(+한글번역) 변환기"
    )
    parser.add_argument(
        "target",
        help="변환할 오디오 파일(.mp3 등), JSON(--translate-only), 또는 폴더 경로",
    )
    parser.add_argument(
        "--book-txt",
        default=None,
        help="책 전체가 담긴 단일 .txt 원문 경로 (미지정 시 폴더 내 단독 .txt 자동 감지)",
    )
    parser.add_argument(
        "--ignore-txt",
        action="store_true",
        help="폴더의 .txt/.docx/.pdf 원문을 무시하고 WhisperX 음성 인식 결과만 사용",
    )
    parser.add_argument(
        "--model",
        default="large-v3-turbo",
        help="Whisper 모델명 (기본: large-v3-turbo, RTX 3060 12GB 권장)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=16,
        help="GPU 추론 배치 크기 (VRAM 부족 시 8로 축소)",
    )
    parser.add_argument(
        "--device",
        default="auto",
        choices=["auto", "cuda", "cpu"],
        help="연산 장치 (기본: auto)",
    )
    parser.add_argument(
        "--no-translate",
        action="store_true",
        help="한글 번역 단계를 건너뛰고 영어 원문만 생성",
    )
    parser.add_argument(
        "--translate-only",
        action="store_true",
        help="이미 생성된 .json 파일에 한글 번역(ko)만 채워 넣기",
    )
    parser.add_argument(
        "--srt",
        action="store_true",
        help="Subtitle Edit 확인용 .srt 파일도 함께 출력",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="이미 .json이 있어도 덮어쓰기",
    )
    args = parser.parse_args()

    target_path = Path(args.target)
    if not target_path.exists():
        print(f"[오류] 경로를 찾을 수 없습니다: {target_path}", file=sys.stderr)
        return 1

    explicit_book_txt: Path | None = None
    if args.book_txt:
        explicit_book_txt = Path(args.book_txt)
        if not explicit_book_txt.is_file():
            print(f"[오류] --book-txt 파일을 찾을 수 없습니다: {explicit_book_txt}", file=sys.stderr)
            return 1

    load_local_dotenv()
    api_key = None if args.no_translate else os.environ.get("GEMINI_API_KEY", "").strip() or None
    translator = GeminiTranslator(api_key, DEFAULT_GEMINI_MODELS) if api_key else None

    # 기존 JSON 번역만 수행하는 모드 (파일별 예외 격리 + 배치 체크포인트 + ShadowBook 형식 검사)
    if args.translate_only:
        if not api_key:
            print("[오류] --translate-only 사용 시 환경변수 GEMINI_API_KEY가 필요합니다.", file=sys.stderr)
            return 1
        json_files = (
            [target_path]
            if target_path.is_file()
            else sorted(target_path.rglob("*.json"), key=natural_sort_key)
        )
        ok_cnt = partial_cnt = skip_cnt = fail_cnt = 0
        for jf in json_files:
            try:
                data = load_existing_valid_doc(jf)
                if data is None:
                    print(f"[건너뜀] ShadowBook 자막 JSON 아님 또는 손상: {jf.name}")
                    skip_cnt += 1
                    continue
                segs = validate_and_fix_segments(data.get("segments", []), data.get("duration"))
                data["segments"] = segs
                missing_ko = sum(1 for s in segs if not s.get("ko"))
                if missing_ko == 0:
                    print(f"[건너뜀] 이미 번역 완료: {jf.name}")
                    skip_cnt += 1
                    continue
                print(f"\n[번역 전용] {jf.name} (미번역 {missing_ko}/{len(segs)}문장)")

                def save_tr_cp(target_jf: Path = jf, target_data: dict[str, Any] = data) -> None:
                    target_data["segments"] = validate_and_fix_segments(
                        target_data["segments"], target_data.get("duration")
                    )
                    atomic_write_json(target_jf, target_data)

                _, rem = translate_segments(
                    segs, api_key, translator=translator, on_batch_done=save_tr_cp
                )
                save_tr_cp()
                if args.srt:
                    write_srt(data["segments"], jf.with_suffix(".srt"))
                if rem > 0:
                    print(f"  [부분 완료] {jf.name} (미번역 {rem}문장 잔여)")
                    partial_cnt += 1
                else:
                    print(f"  [완료] {jf.name}")
                    ok_cnt += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  [실패] {jf.name}: {exc}", file=sys.stderr)
                fail_cnt += 1

        print(f"\n[요약] 완료 {ok_cnt} | 부분완료 {partial_cnt} | 건너뜀 {skip_cnt} | 실패 {fail_cnt}")
        return 2 if (fail_cnt > 0 or partial_cnt > 0) else 0

    # 오디오 파일 수집 (자연 정렬)
    if target_path.is_file():
        audio_files = [target_path]
        root_dir = target_path.parent
    else:
        audio_files = sorted(
            (p for p in target_path.rglob("*") if p.suffix.lower() in AUDIO_EXTS),
            key=natural_sort_key,
        )
        root_dir = target_path

    if not audio_files:
        print("[안내] 변환할 오디오 파일(.mp3, .m4a 등)을 찾지 못했습니다.")
        return 0

    # GPU 모델 로딩 전 사전 스캔: ASR이 실제로 필요한 파일이 하나도 없으면 GPU 로딩 생략
    need_asr = False
    if args.force:
        need_asr = True
    else:
        for af in audio_files:
            if load_existing_valid_doc(af.with_suffix(".json")) is None:
                need_asr = True
                break

    whisper_model = None
    align_model = None
    align_metadata = None
    device = args.device

    if need_asr:
        import torch
        import whisperx

        ensure_ffmpeg_on_path()

        device = (
            ("cuda" if torch.cuda.is_available() else "cpu")
            if args.device == "auto"
            else args.device
        )
        compute_type = "float16" if device == "cuda" else "int8"
        print(f"[환경] device={device}, compute_type={compute_type}, model={args.model}, 대상={len(audio_files)}개")

        whisper_model = whisperx.load_model(
            args.model, device, compute_type=compute_type, language="en"
        )
        align_model, align_metadata = whisperx.load_align_model(
            language_code="en", device=device
        )
    else:
        print(f"[환경] 모든 대상({len(audio_files)}개)의 영문 JSON이 유효함 — GPU 모델 로딩 생략")

    book_matchers: dict[Path, BookTextMatcher] = {}
    ok_cnt = partial_cnt = skip_cnt = fail_cnt = 0

    for audio_file in audio_files:
        try:
            shared_txt = None if args.ignore_txt else find_shared_book_txt(audio_file, root_dir, explicit_book_txt)
            matcher: BookTextMatcher | None = None
            if shared_txt is not None:
                if shared_txt not in book_matchers:
                    print(f"[전체 원문 로드] {shared_txt.name}")
                    book_matchers[shared_txt] = BookTextMatcher(shared_txt)
                matcher = book_matchers[shared_txt]

            status = process_audio_file(
                audio_path=audio_file,
                whisper_model=whisper_model,
                align_model=align_model,
                align_metadata=align_metadata,
                device=device,
                batch_size=args.batch_size,
                api_key=api_key,
                export_srt=args.srt,
                force=args.force,
                book_matcher=matcher,
                ignore_txt=args.ignore_txt,
                translator=translator,
            )
            if status == "ok":
                ok_cnt += 1
            elif status == "partial":
                partial_cnt += 1
            else:
                skip_cnt += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  [실패] {audio_file.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            fail_cnt += 1

    print(f"\n[작업 요약] 완료 {ok_cnt} | 부분완료 {partial_cnt} | 건너뜀 {skip_cnt} | 실패 {fail_cnt}")
    return 2 if (fail_cnt > 0 or partial_cnt > 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
