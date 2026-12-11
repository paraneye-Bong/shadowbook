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
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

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

# 문장 끝 마침표로 오인하지 않을 주요 영어 약어
ABBREV_PATTERN = re.compile(
    r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|Mt|Capt|Col|Gen|Lt|Sgt|Rev|Hon|vs|etc|e\.g|i\.e|U\.S|U\.K)\.$",
    re.IGNORECASE,
)

# Gemini REST API 순환 폴백 모델 목록 (무료 등급 503/429 회피용)
DEFAULT_GEMINI_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
]


def read_reference_document(doc_path: Path) -> str:
    """txt / docx / rtf / pdf 원문 파일에서 본문 텍스트를 추출한다."""
    ext = doc_path.suffix.lower()
    try:
        if ext == ".txt":
            return doc_path.read_text(encoding="utf-8", errors="replace")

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
    words = re.findall(r"[A-Za-z0-9']+", raw_text)
    if len(words) < 20:
        return False, "텍스트 분량 부족"
    punct_count = len(re.findall(r"[.?!]", raw_text))
    avg_words_per_sent = len(words) / max(punct_count, 1)
    if punct_count == 0 or avg_words_per_sent > 28:
        return False, f"문장 부호 부족 (문장당 평균 {avg_words_per_sent:.0f}단어 — 구두점 누락/OCR 초안 추정)"
    return True, "ok"


def split_txt_sentences(raw_text: str) -> list[str]:
    """기존 .txt 원문을 자연스러운 영어 문장 단위로 분리한다."""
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
                sentences.append(" ".join(buf).strip())
                buf = []
        if buf:
            sentences.append(" ".join(buf).strip())

    return [s for s in sentences if s]


def normalize_word(w: str) -> str:
    return re.sub(r"[^a-z0-9']+", "", w.lower())


def group_words_into_sentences(
    aligned_segments: list[dict[str, Any]],
    max_words: int = 28,
    max_duration: float = 18.0,
) -> list[dict[str, Any]]:
    """WhisperX 단어 타임스탬프를 완전한 영어 문장 카드로 재조합한다."""
    words: list[dict[str, Any]] = []
    for seg in aligned_segments:
        seg_start = float(seg.get("start", 0.0))
        seg_end = float(seg.get("end", seg_start))
        seg_words = seg.get("words") or []
        if seg_words:
            for w in seg_words:
                txt = str(w.get("word", "")).strip()
                if not txt:
                    continue
                ws = w.get("start")
                we = w.get("end")
                words.append(
                    {
                        "word": txt,
                        "start": float(ws) if ws is not None else None,
                        "end": float(we) if we is not None else None,
                    }
                )
        else:
            txt = str(seg.get("text", "")).strip()
            if txt:
                words.append({"word": txt, "start": seg_start, "end": seg_end})

    if not words:
        return []

    # 누락된 단어 타임스탬프 보간
    last_time = 0.0
    for idx, w in enumerate(words):
        if w["start"] is None:
            w["start"] = last_time
        if w["end"] is None:
            next_start = None
            for nxt in words[idx + 1 :]:
                if nxt["start"] is not None:
                    next_start = nxt["start"]
                    break
            w["end"] = next_start if next_start is not None else w["start"] + 0.2
        last_time = w["end"]

    sentences: list[dict[str, Any]] = []
    buf: list[dict[str, Any]] = []

    def flush() -> None:
        if not buf:
            return
        text = " ".join(item["word"] for item in buf).strip()
        text = re.sub(r"\s+([,.;:?!])", r"\1", text)
        sentences.append(
            {
                "id": len(sentences),
                "start": round(buf[0]["start"], 2),
                "end": round(buf[-1]["end"], 2),
                "en": text,
                "ko": "",
            }
        )
        buf.clear()

    for w in words:
        buf.append(w)
        token = w["word"].rstrip('"\')]}”’')
        duration = buf[-1]["end"] - buf[0]["start"]

        is_sentence_end = (
            bool(token)
            and token[-1] in ".?!"
            and not ABBREV_PATTERN.search(token)
        )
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

    ref_to_asr: dict[int, int] = {}
    for block in matcher.get_matching_blocks():
        for offset in range(block.size):
            ref_to_asr[block.a + offset] = block.b + offset

    denom = min(len(ref_words), len(asr_words)) if preserve_unmatched_edges else max(len(ref_words), 1)
    match_ratio = len(ref_to_asr) / max(denom, 1)
    if match_ratio < 0.45:
        return None, match_ratio

    print(f"  [원문 매칭] {source_label} 적용 완료 (일치율 {match_ratio:.1%})")
    results: list[dict[str, Any]] = []
    matched_asr_all = sorted(ref_to_asr.values())
    first_matched_asr = matched_asr_all[0]
    last_matched_asr = matched_asr_all[-1]

    # 오디오 앞부분에 책 본문에 없는 인트로 멘트("Chapter One" 등)가 있으면 보존
    if preserve_unmatched_edges and first_matched_asr > 0:
        first_time = asr_words[first_matched_asr]["start"]
        if first_time >= 1.2:
            intro_segs = [
                s for s in group_words_into_sentences(aligned_segments)
                if s["end"] <= first_time + 0.15
            ]
            for seg in intro_segs:
                results.append(seg)

    last_end = results[-1]["end"] if results else 0.0
    total_end = asr_words[-1]["end"]

    # 책 구간 정렬 시 앞뒤로 매칭 안 된 여분 문장은 제외하고 실제 매칭 범위 문장만 포함
    active_sent_indices = [
        idx
        for idx, (s_idx, e_idx) in enumerate(sent_ranges)
        if any(i in ref_to_asr for i in range(s_idx, e_idx))
    ]
    if not active_sent_indices:
        return None, 0.0

    start_sent_i = active_sent_indices[0] if preserve_unmatched_edges else 0
    end_sent_i = active_sent_indices[-1] if preserve_unmatched_edges else len(ref_sentences) - 1

    for idx in range(start_sent_i, end_sent_i + 1):
        sent = ref_sentences[idx]
        s_idx, e_idx = sent_ranges[idx]
        matched_asr_indices = [ref_to_asr[i] for i in range(s_idx, e_idx) if i in ref_to_asr]
        if matched_asr_indices:
            st = asr_words[min(matched_asr_indices)]["start"]
            en = asr_words[max(matched_asr_indices)]["end"]
        else:
            st = last_end
            en = min(total_end, st + max(1.5, len(sent.split()) * 0.35))
        if st < last_end:
            st = last_end
        if en <= st:
            en = st + 0.5
        last_end = en
        results.append({"id": 0, "start": round(st, 2), "end": round(en, 2), "en": sent, "ko": ""})

    # 오디오 뒷부분에 책 본문에 없는 아웃트로 멘트가 있으면 보존
    if preserve_unmatched_edges and last_matched_asr < len(asr_words) - 1:
        last_time = asr_words[last_matched_asr]["end"]
        if total_end - last_time >= 1.2:
            outro_segs = [
                s for s in group_words_into_sentences(aligned_segments)
                if s["start"] >= last_time - 0.15
            ]
            for seg in outro_segs:
                if seg["start"] < last_end:
                    seg["start"] = last_end
                if seg["end"] > seg["start"]:
                    results.append(seg)
                    last_end = seg["end"]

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


def translate_batch_gemini(
    items: list[dict[str, Any]],
    api_key: str,
    models: list[str],
) -> dict[int, str]:
    """Gemini REST API로 영어 문장 배치를 자연스러운 한국어 오디오북 문체로 번역한다."""
    payload_items = [{"id": it["id"], "en": it["en"]} for it in items]
    prompt = (
        "You are a professional English-to-Korean literary and audiobook translator.\n"
        "Translate each English sentence in the JSON array below into natural, clear Korean.\n"
        "Rules:\n"
        "1. Preserve every `id` exactly.\n"
        "2. Return ONLY a valid JSON array of objects: [{\"id\": 0, \"ko\": \"...\"}, ...].\n"
        "3. Do not omit or merge any items.\n\n"
        f"Input:\n{json.dumps(payload_items, ensure_ascii=False)}"
    )

    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }

    last_err = ""
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            resp = requests.post(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=body,
                timeout=90,
            )
            if resp.status_code in (429, 500, 503):
                last_err = f"{model} HTTP {resp.status_code}"
                time.sleep(2)
                continue
            if not resp.ok:
                err_msg = ""
                try:
                    err_msg = resp.json().get("error", {}).get("message", "")[:140]
                except Exception:  # noqa: BLE001
                    err_msg = resp.text[:140]
                last_err = f"{model} HTTP {resp.status_code} ({err_msg})"
                time.sleep(1)
                continue
            data = resp.json()
            text = (
                data["candidates"][0]["content"]["parts"][0]["text"].strip()
            )
            parsed = json.loads(text)
            if isinstance(parsed, list):
                out: dict[int, str] = {}
                for row in parsed:
                    if isinstance(row, dict) and "id" in row and "ko" in row:
                        out[int(row["id"])] = str(row["ko"]).strip()
                if out:
                    return out
        except Exception as exc:  # noqa: BLE001
            last_err = f"{model}: {type(exc).__name__}"
            time.sleep(1.5)

    print(f"  [경고] 번역 배치 실패 ({last_err}) — 해당 구간은 영문만 유지합니다.")
    return {}


def translate_segments(
    segments: list[dict[str, Any]],
    api_key: str,
    batch_size: int = 50,
) -> None:
    """전체 세그먼트 중 ko가 비어 있는 문장을 배치 번역한다."""
    targets = [s for s in segments if not s.get("ko")]
    if not targets:
        return

    total_batches = (len(targets) + batch_size - 1) // batch_size
    for b_idx in range(total_batches):
        chunk = targets[b_idx * batch_size : (b_idx + 1) * batch_size]
        print(f"  [한글 번역] 배치 {b_idx + 1}/{total_batches} ({len(chunk)}문장)...")
        translated = translate_batch_gemini(chunk, api_key, DEFAULT_GEMINI_MODELS)
        for seg in chunk:
            if seg["id"] in translated:
                seg["ko"] = translated[seg["id"]]
        if b_idx + 1 < total_batches:
            time.sleep(1.0)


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
    """1:1 매칭 원문이 없을 때, 책 전체 원문(단일 파일)을 txt > docx > rtf > pdf 우선순위로 찾는다."""
    if explicit_book_txt is not None:
        return explicit_book_txt

    for search_dir in (audio_path.parent, root_dir):
        if not search_dir.is_dir():
            continue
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
            # 다른 오디오 파일과 1:1로 이름 일치하는 파일은 공용 원문 후보에서 제외 (단, 오디오가 1개뿐이면 허용)
            if len(sibling_audios) > 1:
                candidates = [p for p in candidates if p.stem.lower() not in sibling_stems]
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1:
                # 같은 확장자의 공용 후보가 여러 개면 모호하므로 다음 확장자 대신 탐색 중단
                break
    return None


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
) -> None:
    import whisperx  # 지연 임포트 (--translate-only 실행 시 가볍게 동작)

    out_json = audio_path.with_suffix(".json")
    if out_json.exists() and not force:
        print(f"[건너뜀] 이미 존재: {out_json.name} (덮어쓰려면 --force 사용)")
        return

    print(f"\n[변환 시작] {audio_path.name}")
    t0 = time.time()

    audio = whisperx.load_audio(str(audio_path))
    duration = round(len(audio) / 16000.0, 2)

    print("  1) Whisper 음성 인식 중...")
    result = whisper_model.transcribe(audio, batch_size=batch_size, language="en")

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
        segments = align_with_reference_txt(aligned["segments"], exact_doc)
    elif book_matcher is not None:
        matched = book_matcher.align_chapter(aligned["segments"])
        segments = matched if matched is not None else group_words_into_sentences(aligned["segments"])
    else:
        segments = group_words_into_sentences(aligned["segments"])

    if api_key:
        print("  3) 한글 해석 생성 중 (Gemini API)...")
        translate_segments(segments, api_key)
    else:
        print("  3) GEMINI_API_KEY 미설정 — 한글 번역 건너뜀 (추후 --translate-only 가능)")

    doc = {
        "version": 1,
        "title": audio_path.stem,
        "language": "en",
        "duration": duration,
        "segments": segments,
    }
    out_json.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  [저장 완료] {out_json.name} ({len(segments)}문장, {time.time() - t0:.1f}초)")

    if export_srt:
        out_srt = audio_path.with_suffix(".srt")
        write_srt(segments, out_srt)
        print(f"  [SRT 저장] {out_srt.name}")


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

    # 기존 JSON 번역만 수행하는 모드
    if args.translate_only:
        if not api_key:
            print("[오류] --translate-only 사용 시 환경변수 GEMINI_API_KEY가 필요합니다.", file=sys.stderr)
            return 1
        json_files = (
            [target_path]
            if target_path.is_file()
            else sorted(target_path.rglob("*.json"))
        )
        for jf in json_files:
            data = json.loads(jf.read_text(encoding="utf-8"))
            segs = data.get("segments", [])
            if not segs:
                continue
            print(f"\n[번역 전용] {jf.name} ({len(segs)}문장)")
            translate_segments(segs, api_key)
            jf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            if args.srt:
                write_srt(segs, jf.with_suffix(".srt"))
            print(f"  [완료] {jf.name}")
        return 0

    # 오디오 파일 수집
    if target_path.is_file():
        audio_files = [target_path]
        root_dir = target_path.parent
    else:
        audio_files = sorted(
            p for p in target_path.rglob("*") if p.suffix.lower() in AUDIO_EXTS
        )
        root_dir = target_path

    if not audio_files:
        print("[안내] 변환할 오디오 파일(.mp3, .m4a 등)을 찾지 못했습니다.")
        return 0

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

    book_matchers: dict[Path, BookTextMatcher] = {}

    for audio_file in audio_files:
        shared_txt = None if args.ignore_txt else find_shared_book_txt(audio_file, root_dir, explicit_book_txt)
        matcher: BookTextMatcher | None = None
        if shared_txt is not None:
            if shared_txt not in book_matchers:
                print(f"[전체 원문 로드] {shared_txt.name}")
                book_matchers[shared_txt] = BookTextMatcher(shared_txt)
            matcher = book_matchers[shared_txt]

        process_audio_file(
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
        )

    print("\n모든 변환 작업이 완료되었습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
