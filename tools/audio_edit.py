#!/usr/bin/env python3
"""
ShadowBook 오디오북 MP3 전처리(자르기·합치기·쪼개기·무음 탐지) CLI 엔진

기능:
  1. merge : 여러 오디오 파일(또는 지정 구간)을 순서대로 1개 MP3로 합치기
  2. trim  : 파일별 지정 구간만 남기기(중간 구간 도려내기 포함)
  3. split : 한 파일의 여러 구간을 각각 별도 MP3로 분할
  4. detect-silence : FFmpeg silencedetect로 긴 정적 경계 타임스탬프 탐지

안전장치:
  - 원본 파일 덮어쓰기 원천 차단 (동일 경로 시 _edited 자동 부여)
  - 임시 파일(.tmp) 작성 완료 후 os.replace()로 원자적 저장
  - 기본 출력: 정밀 재인코딩(libmp3lame 192k CBR, -vn 오디오 전용)으로
    브라우저 시킹 및 WhisperX 타임스탬프 싱크 오차 최소화
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

ROOT_DIR = Path(__file__).resolve().parent.parent
AUDIO_EXTS = {".mp3", ".m4a", ".m4b", ".wav", ".ogg", ".flac", ".aac", ".opus"}
END_KEYWORDS = {"", "끝", "end", "eof"}
OUTPUT_TARGET_PREFIX = "__OUTPUT_TARGET__:"

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


@dataclass
class AudioInfo:
    path: Path
    duration: float
    codec_name: str = ""
    sample_rate: int = 0
    channels: int = 0
    bit_rate: int | None = None


@dataclass
class EditItem:
    path: Path
    segments: str = ""
    enabled: bool = True


@dataclass
class EditJob:
    mode: str  # "merge" | "trim" | "split"
    items: list[EditItem]
    output_dir: Path
    output_name: str = ""
    gap_sec: float = 0.5
    loudnorm: bool = False
    copy_codec: bool = False
    bitrate: str = "192k"


@dataclass
class SegmentSpec:
    src: Path
    start: float
    end: float | None  # None means until EOF
    duration_hint: float | None = None


@dataclass
class SilenceEvent:
    start: float
    end: float
    duration: float


@dataclass
class SilenceReport:
    total_duration: float
    silences: list[SilenceEvent] = field(default_factory=list)
    speech_ranges: list[tuple[float, float]] = field(default_factory=list)


def natural_key(path: Path | str) -> list[object]:
    text = path.name if isinstance(path, Path) else str(path)
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def resolve_default_audio_dir() -> Path:
    env_dir = os.environ.get("SHADOWBOOK_AUDIO_DIR", "").strip()
    if not env_dir:
        env_path = ROOT_DIR / ".env"
        if env_path.is_file():
            for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if line.startswith("SHADOWBOOK_AUDIO_DIR=") and "=" in line:
                    env_dir = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    if env_dir:
        cand = Path(env_dir)
        if cand.is_dir():
            return cand
    for sibling_name in ("Audio book", "Audiobook", "audiobooks", "AudioBook"):
        sibling = ROOT_DIR.parent / sibling_name
        if sibling.is_dir():
            return sibling
    return Path.home()


def default_output_root(base_audio_dir: Path | None = None) -> Path:
    base = base_audio_dir or resolve_default_audio_dir()
    return base.parent / f"{base.name}_edited"


def compute_default_output_dir(
    input_paths: Iterable[Path],
    mode: str = "merge",
    base_audio_dir: Path | None = None,
    output_root: Path | None = None,
) -> Path:
    paths = [Path(p).resolve() for p in input_paths]
    base = (base_audio_dir or resolve_default_audio_dir()).resolve()
    root = (output_root or default_output_root(base)).resolve()
    if not paths:
        return root

    parents = [p.parent for p in paths]
    try:
        common = Path(os.path.commonpath([str(p) for p in parents])).resolve()
    except ValueError:
        # 서로 다른 드라이브인 경우
        return root

    try:
        rel = common.relative_to(base)
    except ValueError:
        # 기본 오디오북 루트 바깥의 파일인 경우 형제 _edited 폴더에 배치
        if mode == "merge" and common.parent != common:
            return common.parent / f"{common.name}_edited"
        return common / "_edited"

    # merge 모드에서 책 폴더(base 아래 2단계 이상)의 트랙들을 합칠 때는
    # 상위 폴더(예: Grade 1)에 책이름.mp3로 깔끔하게 저장
    if mode == "merge" and len(rel.parts) >= 2:
        rel = rel.parent
    return root / rel


def suggest_merge_filename(input_paths: Iterable[Path]) -> str:
    paths = [Path(p) for p in input_paths]
    if not paths:
        return "merged.mp3"
    parents = {p.parent for p in paths}
    if len(parents) == 1:
        folder_name = next(iter(parents)).name.strip()
        if folder_name:
            return f"{sanitize_filename(folder_name)}.mp3"
    stem = re.sub(r"[-_\s]*\d+$", "", paths[0].stem).strip() or paths[0].stem
    return f"{sanitize_filename(stem)}.mp3"


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", name).strip().rstrip(".")
    return cleaned or "output"


def format_time(seconds: float, show_ms: bool = False) -> str:
    sec = max(0.0, float(seconds))
    if show_ms:
        tenths = round(sec * 10)
        total_int, frac_tenth = divmod(tenths, 10)
        h, rem = divmod(total_int, 3600)
        m, s = divmod(rem, 60)
        ms_str = f".{frac_tenth}" if frac_tenth > 0 else ""
    else:
        total_int = int(round(sec))
        h, rem = divmod(total_int, 3600)
        m, s = divmod(rem, 60)
        ms_str = ""
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}{ms_str}"
    return f"{m}:{s:02d}{ms_str}"


def parse_time_str(raw: str) -> float | None:
    text = raw.strip().lower()
    if text in END_KEYWORDS:
        return None
    parts = text.split(":")
    try:
        if len(parts) == 1:
            val = float(parts[0])
        elif len(parts) == 2:
            val = int(parts[0]) * 60 + float(parts[1])
        elif len(parts) == 3:
            val = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        else:
            raise ValueError
    except ValueError as exc:
        raise ValueError(f"잘못된 시간 형식입니다: '{raw}' (예: 0:12, 1:05:30, 12.5)") from exc
    if val < 0:
        raise ValueError(f"시간은 0 이상이어야 합니다: '{raw}'")
    return val


def parse_segments_spec(spec: str, duration: float | None = None) -> list[tuple[float, float | None]]:
    text = (spec or "").strip()
    if not text:
        return [(0.0, None)]

    tokens = [t.strip() for t in re.split(r"[,;\n]+", text) if t.strip()]
    ranges: list[tuple[float, float | None]] = []
    for tok in tokens:
        if "~" in tok:
            left, right = tok.split("~", 1)
        elif "-" in tok:
            left, right = tok.split("-", 1)
        else:
            raise ValueError(
                f"구간은 '시작-끝' 형식으로 입력하세요: '{tok}' (예: 0:12-3:45 또는 0:12-끝)"
            )

        start = parse_time_str(left)
        if start is None:
            start = 0.0
        end = parse_time_str(right)

        if end is not None and end <= start:
            raise ValueError(f"끝 시간이 시작 시간보다 커야 합니다: '{tok}'")

        if duration is not None:
            if start >= duration:
                raise ValueError(
                    f"시작 시간({format_time(start)})이 파일 길이({format_time(duration)})를 초과했습니다: '{tok}'"
                )
            if end is not None and end > duration:
                end = duration

        ranges.append((start, end))
    return ranges


def check_ffmpeg_tools() -> tuple[str, str]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError(
            "ffmpeg 또는 ffprobe를 찾을 수 없습니다. PowerShell에서 'winget install Gyan.FFmpeg' 후 재실행하세요."
        )
    return ffmpeg, ffprobe


def probe_audio(path: Path) -> AudioInfo:
    _, ffprobe = check_ffmpeg_tools()
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration,bit_rate:stream=codec_type,codec_name,sample_rate,channels",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe 분석 실패 ({path.name}): {res.stderr.strip()}")

    data = json.loads(res.stdout or "{}")
    fmt = data.get("format", {})
    duration = float(fmt.get("duration") or 0.0)
    bit_rate = int(fmt["bit_rate"]) if fmt.get("bit_rate") else None

    audio_stream = None
    for st in data.get("streams", []):
        if st.get("codec_type") == "audio":
            audio_stream = st
            break
    if not audio_stream:
        raise RuntimeError(f"오디오 스트림이 없는 파일입니다: {path.name}")

    return AudioInfo(
        path=path,
        duration=duration,
        codec_name=str(audio_stream.get("codec_name") or ""),
        sample_rate=int(audio_stream.get("sample_rate") or 0),
        channels=int(audio_stream.get("channels") or 0),
        bit_rate=bit_rate,
    )


def detect_silence(
    path: Path,
    noise_db: float = -30.0,
    min_duration: float = 1.2,
) -> SilenceReport:
    ffmpeg, _ = check_ffmpeg_tools()
    info = probe_audio(path)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-i",
        str(path),
        "-vn",
        "-af",
        f"silencedetect=noise={noise_db}dB:d={min_duration}",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    if res.returncode != 0:
        raise RuntimeError(f"무음 탐지 실패 ({path.name}): {res.stderr.strip()[-400:]}")

    silences: list[SilenceEvent] = []
    cur_start: float | None = None
    re_start = re.compile(r"silence_start:\s*([0-9.]+)")
    re_end = re.compile(r"silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)")

    for line in res.stderr.splitlines():
        m_start = re_start.search(line)
        if m_start:
            cur_start = float(m_start.group(1))
            continue
        m_end = re_end.search(line)
        if m_end:
            end_val = float(m_end.group(1))
            dur_val = float(m_end.group(2))
            start_val = cur_start if cur_start is not None else max(0.0, end_val - dur_val)
            silences.append(SilenceEvent(start=start_val, end=end_val, duration=dur_val))
            cur_start = None

    if cur_start is not None and info.duration > cur_start:
        silences.append(
            SilenceEvent(start=cur_start, end=info.duration, duration=info.duration - cur_start)
        )

    # 무음 구간을 기준으로 음성 구간 후보 계산
    speech_ranges: list[tuple[float, float]] = []
    cursor = 0.0
    for ev in silences:
        if ev.start - cursor >= 0.3:
            speech_ranges.append((cursor, ev.start))
        cursor = max(cursor, ev.end)
    if info.duration - cursor >= 0.3:
        speech_ranges.append((cursor, info.duration))

    return SilenceReport(
        total_duration=info.duration,
        silences=silences,
        speech_ranges=speech_ranges,
    )


def safe_output_path(desired: Path, source_paths: Iterable[Path]) -> Path:
    src_norm = {os.path.normcase(str(Path(p).resolve())) for p in source_paths}
    candidate = desired
    if os.path.normcase(str(candidate.resolve())) not in src_norm:
        return candidate

    stem = desired.stem
    suffix = desired.suffix or ".mp3"
    idx = 1
    while True:
        tag = "_edited" if idx == 1 else f"_edited_{idx}"
        cand = desired.with_name(f"{stem}{tag}{suffix}")
        if os.path.normcase(str(cand.resolve())) not in src_norm and not cand.exists():
            return cand
        idx += 1


def _run_ffmpeg(cmd: list[str], label: str) -> None:
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    if res.returncode != 0:
        tail = "\n".join(res.stderr.strip().splitlines()[-12:])
        raise RuntimeError(f"FFmpeg 실행 실패 ({label}):\n{tail}")


def _encode_segments_reencode(
    segments: list[SegmentSpec],
    out_path: Path,
    gap_sec: float = 0.5,
    loudnorm: bool = False,
    bitrate: str = "192k",
) -> None:
    ffmpeg, _ = check_ffmpeg_tools()
    if not segments:
        raise ValueError("처리할 오디오 구간이 비어 있습니다.")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f"{out_path.stem}.tmp{out_path.suffix}")

    try:
        with tempfile.TemporaryDirectory(prefix="sb_edit_") as tmp_dir:
            tmp_dir_p = Path(tmp_dir)
            # 입력 파일이 아주 많을 때 OS 핸들 제한을 피하기 위해 25개 단위로 청크 결합
            chunk_size = 25
            if len(segments) > chunk_size:
                chunk_files: list[SegmentSpec] = []
                for i in range(0, len(segments), chunk_size):
                    sub = segments[i : i + chunk_size]
                    chunk_wav = tmp_dir_p / f"chunk_{i // chunk_size:03d}.wav"
                    _run_reencode_pass(
                        ffmpeg=ffmpeg,
                        segments=sub,
                        out_file=chunk_wav,
                        tmp_dir=tmp_dir_p,
                        gap_sec=gap_sec,
                        loudnorm=False,
                        output_codec="wav",
                        bitrate=bitrate,
                    )
                    chunk_files.append(SegmentSpec(src=chunk_wav, start=0.0, end=None))
                _run_reencode_pass(
                    ffmpeg=ffmpeg,
                    segments=chunk_files,
                    out_file=tmp_out,
                    tmp_dir=tmp_dir_p,
                    gap_sec=gap_sec,
                    loudnorm=loudnorm,
                    output_codec="mp3",
                    bitrate=bitrate,
                )
            else:
                _run_reencode_pass(
                    ffmpeg=ffmpeg,
                    segments=segments,
                    out_file=tmp_out,
                    tmp_dir=tmp_dir_p,
                    gap_sec=gap_sec,
                    loudnorm=loudnorm,
                    output_codec="mp3",
                    bitrate=bitrate,
                )

        if not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            raise RuntimeError("출력 오디오 파일이 비어 있습니다.")
        os.replace(tmp_out, out_path)
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass


def _run_reencode_pass(
    ffmpeg: str,
    segments: list[SegmentSpec],
    out_file: Path,
    tmp_dir: Path,
    gap_sec: float,
    loudnorm: bool,
    output_codec: str,
    bitrate: str,
) -> None:
    cmd: list[str] = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    for seg in segments:
        if seg.start > 0:
            cmd.extend(["-ss", f"{seg.start:.3f}"])
        if seg.end is not None:
            dur = max(0.05, seg.end - seg.start)
            cmd.extend(["-t", f"{dur:.3f}"])
        cmd.extend(["-i", str(seg.src)])

    filter_lines: list[str] = []
    concat_inputs: list[str] = []

    for idx in range(len(segments)):
        filter_lines.append(
            f"[{idx}:a:0]aresample=44100,aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[s{idx}]"
        )
        concat_inputs.append(f"[s{idx}]")
        if gap_sec > 0 and idx < len(segments) - 1:
            filter_lines.append(
                f"anullsrc=r=44100:cl=stereo:d={gap_sec:.3f}[g{idx}]"
            )
            concat_inputs.append(f"[g{idx}]")

    if len(concat_inputs) == 1:
        last_label = "s0"
    else:
        filter_lines.append(
            f"{''.join(concat_inputs)}concat=n={len(concat_inputs)}:v=0:a=1[cat]"
        )
        last_label = "cat"

    if loudnorm:
        filter_lines.append(f"[{last_label}]loudnorm=I=-16:TP=-1.5:LRA=11[out]")
        final_label = "out"
    else:
        final_label = last_label

    filter_expr = ";".join(filter_lines)
    cmd.extend(["-filter_complex", filter_expr, "-map", f"[{final_label}]", "-vn"])
    if output_codec == "wav":
        cmd.extend(["-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2", str(out_file)])
    else:
        cmd.extend(
            [
                "-c:a",
                "libmp3lame",
                "-b:a",
                bitrate,
                "-ar",
                "44100",
                "-ac",
                "2",
                "-f",
                "mp3",
                str(out_file),
            ]
        )
    _run_ffmpeg(cmd, out_file.name)


def _encode_segments_copy(
    segments: list[SegmentSpec],
    out_path: Path,
) -> None:
    ffmpeg, _ = check_ffmpeg_tools()
    if not segments:
        raise ValueError("처리할 오디오 구간이 비어 있습니다.")

    # 포맷 일치 사전 점검
    formats: set[tuple[str, int, int]] = set()
    for seg in segments:
        info = probe_audio(seg.src)
        formats.add((info.codec_name, info.sample_rate, info.channels))
    if len(formats) > 1:
        print(
            "[경고] 무손실 복사(-c copy) 대상 파일들의 코덱/샘플레이트/채널이 서로 다릅니다. "
            "소리가 깨지거나 싱크가 밀리면 '정밀 재인코딩' 모드를 사용하세요.",
            flush=True,
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f"{out_path.stem}.tmp{out_path.suffix}")

    try:
        if len(segments) == 1:
            seg = segments[0]
            cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
            if seg.start > 0:
                cmd.extend(["-ss", f"{seg.start:.3f}"])
            if seg.end is not None:
                dur = max(0.05, seg.end - seg.start)
                cmd.extend(["-t", f"{dur:.3f}"])
            cmd.extend(["-i", str(seg.src), "-map", "0:a:0", "-vn", "-c:a", "copy", str(tmp_out)])
            _run_ffmpeg(cmd, out_path.name)
        else:
            with tempfile.TemporaryDirectory(prefix="sb_copy_") as tmp_dir:
                tmp_dir_p = Path(tmp_dir)
                clip_paths: list[Path] = []
                for idx, seg in enumerate(segments):
                    ext = seg.src.suffix.lower() or ".mp3"
                    clip = tmp_dir_p / f"clip_{idx:04d}{ext}"
                    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
                    if seg.start > 0:
                        cmd.extend(["-ss", f"{seg.start:.3f}"])
                    if seg.end is not None:
                        dur = max(0.05, seg.end - seg.start)
                        cmd.extend(["-t", f"{dur:.3f}"])
                    cmd.extend(["-i", str(seg.src), "-map", "0:a:0", "-vn", "-c:a", "copy", str(clip)])
                    _run_ffmpeg(cmd, f"clip_{idx}")
                    clip_paths.append(clip)

                concat_list = tmp_dir_p / "concat.txt"
                lines = []
                for cp in clip_paths:
                    escaped = str(cp).replace("'", "'\\''")
                    lines.append(f"file '{escaped}'")
                concat_list.write_text("\n".join(lines) + "\n", encoding="utf-8")

                cmd = [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_list),
                    "-map",
                    "0:a:0",
                    "-vn",
                    "-c:a",
                    "copy",
                    str(tmp_out),
                ]
                _run_ffmpeg(cmd, out_path.name)

        if not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            raise RuntimeError("출력 오디오 파일이 비어 있습니다.")
        os.replace(tmp_out, out_path)
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass


def _process_segments(
    segments: list[SegmentSpec],
    out_path: Path,
    job: EditJob,
) -> None:
    if job.copy_codec:
        if job.gap_sec > 0 or job.loudnorm:
            print("[안내] 무손실 복사(-c copy) 모드에서는 무음 간격·음량 균일화가 적용되지 않습니다.", flush=True)
        _encode_segments_copy(segments, out_path)
    else:
        _encode_segments_reencode(
            segments=segments,
            out_path=out_path,
            gap_sec=job.gap_sec,
            loudnorm=job.loudnorm,
            bitrate=job.bitrate,
        )


def execute_job(job: EditJob) -> list[Path]:
    check_ffmpeg_tools()
    active_items = [it for it in job.items if it.enabled]
    if not active_items:
        raise ValueError("활성화된(체크된) 오디오 파일이 없습니다.")

    for it in active_items:
        if not it.path.is_file():
            raise FileNotFoundError(f"파일을 찾을 수 없습니다: {it.path}")

    source_paths = [it.path for it in active_items]
    job.output_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []

    mode_label = {
        "merge": "하나로 합치기",
        "trim": "파일별 개별 자르기",
        "split": "구간별 쪼개기",
    }.get(job.mode, job.mode)

    enc_label = "무손실 복사(-c copy)" if job.copy_codec else f"정밀 재인코딩(MP3 {job.bitrate} CBR)"
    print(f"[설정] 모드: {mode_label} | 인코딩: {enc_label}", flush=True)
    if not job.copy_codec:
        print(
            f"[설정] 구간 간 무음: {job.gap_sec}초 | 음량 균일화: {'ON' if job.loudnorm else 'OFF'}",
            flush=True,
        )
    print(f"[출력 폴더] {job.output_dir}", flush=True)

    if job.mode == "merge":
        all_segments: list[SegmentSpec] = []
        for idx, it in enumerate(active_items, 1):
            info = probe_audio(it.path)
            ranges = parse_segments_spec(it.segments, duration=info.duration)
            range_desc = ", ".join(
                f"{format_time(s)}-{format_time(e) if e is not None else '끝'}" for s, e in ranges
            )
            print(f"  [{idx}/{len(active_items)}] {it.path.name} ({format_time(info.duration)}) → {range_desc}", flush=True)
            for s, e in ranges:
                all_segments.append(SegmentSpec(src=it.path, start=s, end=e, duration_hint=info.duration))

        out_name = job.output_name.strip() or suggest_merge_filename(source_paths)
        if not out_name.lower().endswith(".mp3"):
            out_name += ".mp3"
        out_name = sanitize_filename(Path(out_name).stem) + ".mp3"
        out_path = safe_output_path(job.output_dir / out_name, source_paths)

        print(f"[처리 중] 총 {len(all_segments)}개 구간 병합 → {out_path.name}", flush=True)
        _process_segments(all_segments, out_path, job)
        out_info = probe_audio(out_path)
        print(f"[완료] {out_path} (길이: {format_time(out_info.duration)})", flush=True)
        outputs.append(out_path)

    elif job.mode == "trim":
        for idx, it in enumerate(active_items, 1):
            info = probe_audio(it.path)
            ranges = parse_segments_spec(it.segments, duration=info.duration)
            segs = [SegmentSpec(src=it.path, start=s, end=e, duration_hint=info.duration) for s, e in ranges]
            out_name = sanitize_filename(it.path.stem) + ".mp3"
            out_path = safe_output_path(job.output_dir / out_name, source_paths)
            range_desc = ", ".join(
                f"{format_time(s)}-{format_time(e) if e is not None else '끝'}" for s, e in ranges
            )
            print(f"[{idx}/{len(active_items)}] {it.path.name} ({range_desc}) → {out_path.name}", flush=True)
            _process_segments(segs, out_path, job)
            out_info = probe_audio(out_path)
            print(f"  ↳ 저장 완료: {out_path.name} (길이: {format_time(out_info.duration)})", flush=True)
            outputs.append(out_path)

    elif job.mode == "split":
        for idx, it in enumerate(active_items, 1):
            info = probe_audio(it.path)
            ranges = parse_segments_spec(it.segments, duration=info.duration)
            print(f"[{idx}/{len(active_items)}] {it.path.name} → {len(ranges)}개 구간 분할", flush=True)
            for part_idx, (s, e) in enumerate(ranges, 1):
                part_name = f"{sanitize_filename(it.path.stem)}_{part_idx:02d}.mp3"
                out_path = safe_output_path(job.output_dir / part_name, source_paths)
                end_str = format_time(e) if e is not None else "끝"
                print(f"  - 구간 {part_idx:02d}: {format_time(s)}-{end_str} → {out_path.name}", flush=True)
                _process_segments(
                    [SegmentSpec(src=it.path, start=s, end=e, duration_hint=info.duration)],
                    out_path,
                    job,
                )
                out_info = probe_audio(out_path)
                print(f"    ↳ 완료 ({format_time(out_info.duration)})", flush=True)
                outputs.append(out_path)
    else:
        raise ValueError(f"지원하지 않는 모드입니다: {job.mode}")

    return outputs


def load_recipe_json(path: Path) -> EditJob:
    data = json.loads(path.read_text(encoding="utf-8"))
    items: list[EditItem] = []
    for row in data.get("items", []):
        items.append(
            EditItem(
                path=Path(row["path"]),
                segments=str(row.get("segments") or ""),
                enabled=bool(row.get("enabled", True)),
            )
        )
    mode = str(data.get("mode") or "merge")
    out_dir_raw = str(data.get("output_dir") or "").strip()
    out_dir = Path(out_dir_raw) if out_dir_raw else compute_default_output_dir([it.path for it in items], mode=mode)
    return EditJob(
        mode=mode,
        items=items,
        output_dir=out_dir,
        output_name=str(data.get("output_name") or ""),
        gap_sec=float(data.get("gap_sec", 0.5)),
        loudnorm=bool(data.get("loudnorm", False)),
        copy_codec=bool(data.get("copy_codec", False)),
        bitrate=str(data.get("bitrate") or "192k"),
    )


def save_recipe_json(path: Path, job: EditJob) -> None:
    payload = {
        "version": 1,
        "mode": job.mode,
        "output_dir": str(job.output_dir),
        "output_name": job.output_name,
        "gap_sec": job.gap_sec,
        "loudnorm": job.loudnorm,
        "copy_codec": job.copy_codec,
        "bitrate": job.bitrate,
        "items": [
            {"path": str(it.path), "segments": it.segments, "enabled": it.enabled}
            for it in job.items
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_tsv_text(text: str, base_dir: Path | None = None) -> list[EditItem]:
    items: list[EditItem] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        cols = [c.strip() for c in raw_line.split("\t")]
        if not cols or not cols[0]:
            continue
        # 헤더 행 스킵
        first_lower = cols[0].lower()
        if first_lower in {"path", "file", "파일", "파일경로", "경로"}:
            continue
        p = Path(cols[0].strip('"').strip("'"))
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        segments = cols[1] if len(cols) >= 2 else ""
        enabled = True
        if len(cols) >= 3 and cols[2].lower() in {"0", "false", "n", "no", "off", "x"}:
            enabled = False
        items.append(EditItem(path=p, segments=segments, enabled=enabled))
    return items


def dump_tsv_text(items: Iterable[EditItem]) -> str:
    lines = ["파일경로\t유지구간\t사용"]
    for it in items:
        lines.append(f"{it.path}\t{it.segments}\t{'Y' if it.enabled else 'N'}")
    return "\n".join(lines) + "\n"


def collect_audio_files(target: Path) -> list[Path]:
    if target.is_file():
        return [target] if target.suffix.lower() in AUDIO_EXTS else []
    if target.is_dir():
        files = [p for p in target.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
        return sorted(files, key=natural_key)
    return []


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="ShadowBook MP3 자르기·합치기·쪼개기·무음 탐지 도구 (FFmpeg 기반)"
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        help="입력 오디오 파일 또는 폴더 (직접 실행 모드)",
    )
    parser.add_argument("--recipe", type=Path, help="JSON 또는 TSV 작업표 파일 경로")
    parser.add_argument(
        "--mode",
        choices=["merge", "trim", "split"],
        default="merge",
        help="작업 모드 (기본: merge)",
    )
    parser.add_argument(
        "--segments",
        default="",
        help="직접 실행 시 모든 입력에 공통 적용할 구간 (예: '0:12-3:45, 4:00-끝')",
    )
    parser.add_argument("--output-dir", type=Path, help="출력 폴더 (미지정 시 <오디오루트>_edited 자동 계산)")
    parser.add_argument("--output-name", default="", help="merge 모드 출력 파일명 (예: book.mp3)")
    parser.add_argument("--gap", type=float, default=0.5, help="구간/트랙 간 무음 간격(초, 기본: 0.5)")
    parser.add_argument("--loudnorm", action="store_true", help="음량 균일화(loudnorm) 적용")
    parser.add_argument("--copy", action="store_true", help="빠른 무손실 복사(-c copy) 사용")
    parser.add_argument("--bitrate", default="192k", help="재인코딩 MP3 비트레이트 (기본: 192k)")

    parser.add_argument("--detect-silence", type=Path, help="지정 파일의 무음 경계 탐지 실행")
    parser.add_argument("--noise-db", type=float, default=-30.0, help="무음 기준 dB (기본: -30)")
    parser.add_argument("--min-silence", type=float, default=1.2, help="최소 무음 길이(초, 기본: 1.2)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        if args.detect_silence:
            target = args.detect_silence
            if not target.is_file():
                print(f"[오류] 파일을 찾을 수 없습니다: {target}", flush=True)
                return 1
            print(
                f"[무음 탐지] {target.name} (기준: {args.noise_db}dB, 최소 {args.min_silence}초)",
                flush=True,
            )
            report = detect_silence(target, noise_db=args.noise_db, min_duration=args.min_silence)
            print(f"  전체 길이: {format_time(report.total_duration, show_ms=True)}", flush=True)
            if not report.silences:
                print("  감지된 긴 무음 구간이 없습니다. (기준 초를 줄여보세요)", flush=True)
            else:
                print(f"  감지된 무음 구간 ({len(report.silences)}개):", flush=True)
                for idx, ev in enumerate(report.silences, 1):
                    print(
                        f"    #{idx:02d}  {format_time(ev.start, True)} ~ {format_time(ev.end, True)} "
                        f"({ev.duration:.1f}초)",
                        flush=True,
                    )
            if report.speech_ranges:
                joined = ", ".join(
                    f"{format_time(s, True)}-{format_time(e, True)}" for s, e in report.speech_ranges
                )
                print(f"  [추천 음성 구간 복사값] {joined}", flush=True)
            return 0

        if args.recipe:
            rec_path: Path = args.recipe
            if not rec_path.is_file():
                print(f"[오류] 작업표 파일을 찾을 수 없습니다: {rec_path}", flush=True)
                return 1
            if rec_path.suffix.lower() == ".json":
                job = load_recipe_json(rec_path)
            else:
                items = parse_tsv_text(
                    rec_path.read_text(encoding="utf-8-sig"),
                    base_dir=rec_path.parent,
                )
                out_dir = args.output_dir or compute_default_output_dir(
                    [it.path for it in items], mode=args.mode
                )
                job = EditJob(
                    mode=args.mode,
                    items=items,
                    output_dir=out_dir,
                    output_name=args.output_name,
                    gap_sec=args.gap,
                    loudnorm=args.loudnorm,
                    copy_codec=args.copy,
                    bitrate=args.bitrate,
                )
        else:
            if not args.inputs:
                parser.print_help()
                return 1
            files: list[Path] = []
            for raw in args.inputs:
                files.extend(collect_audio_files(Path(raw)))
            if not files:
                print("[오류] 입력 경로에서 지원되는 오디오 파일을 찾지 못했습니다.", flush=True)
                return 1
            items = [EditItem(path=f, segments=args.segments, enabled=True) for f in files]
            out_dir = args.output_dir or compute_default_output_dir(files, mode=args.mode)
            job = EditJob(
                mode=args.mode,
                items=items,
                output_dir=out_dir,
                output_name=args.output_name,
                gap_sec=args.gap,
                loudnorm=args.loudnorm,
                copy_codec=args.copy,
                bitrate=args.bitrate,
            )

        outputs = execute_job(job)
        print(f"\n[요약] 총 {len(outputs)}개 파일 생성 완료!", flush=True)
        # 자막 생성 탭 연계 대상 경로 마커 출력
        target_for_next = outputs[0] if len(outputs) == 1 else job.output_dir
        print(f"{OUTPUT_TARGET_PREFIX}{target_for_next}", flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[오류] {exc}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
