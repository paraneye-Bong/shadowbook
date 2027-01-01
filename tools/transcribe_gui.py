#!/usr/bin/env python3
"""
ShadowBook 오디오북 편집 & 자막(.json) 통합 GUI 런처
- 표준 라이브러리 tkinter 기반 (추가 설치 없음)
- 2탭 구조:
    [1. MP3 자르기·합치기] (tools/audio_edit.py + FFmpeg / ffplay)
    [2. 자막(.json) 생성]  (tools/transcribe.py + WhisperX / Gemini)
- 기본 탐색 경로: .env의 SHADOWBOOK_AUDIO_DIR (미설정 시 사용자 홈 디렉터리)
- 실시간 로그 출력(상한 관리), 옵션 충돌 방지, 프로세스 트리 안전 종료 지원
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import audio_edit as ae  # noqa: E402

VENV_PYTHON = ROOT_DIR / "tools" / ".venv" / "Scripts" / "python.exe"
TRANSCRIBE_SCRIPT = ROOT_DIR / "tools" / "transcribe.py"
AUDIO_EDIT_SCRIPT = ROOT_DIR / "tools" / "audio_edit.py"
MAX_LOG_LINES = 3000
PREVIEW_DURATION_SEC = 4.0

DEFAULT_AUDIO_DIR = ae.resolve_default_audio_dir()
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


@dataclass
class TrackRow:
    iid: str
    path: Path
    duration: float | None = None
    segments: str = ""
    enabled: bool = True


class ShadowBookGUI:
    def __init__(self, root: tk.Tk, initial_target: str = "") -> None:
        self.root = root
        self.root.title("ShadowBook — 오디오북 편집 & 자막(.json) 생성기")
        self.root.geometry("900x720")
        self.root.minsize(780, 600)
        self.root.configure(bg="#F2F2F7")

        # 실행 프로세스 상태
        self.proc: subprocess.Popen[str] | None = None
        self.preview_proc: subprocess.Popen[bytes] | None = None
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.is_running = False
        self.running_kind = ""  # "edit" | "silence" | "transcribe"
        self.stop_requested = False
        self.temp_recipe_path: Path | None = None
        self.last_edit_output: Path | None = None
        self.chain_transcribe_after_edit = False

        # 탭 1: MP3 편집 상태
        self.rows: list[TrackRow] = []
        self._row_seq = 0
        self.custom_output_dir = False

        self.edit_mode_var = tk.StringVar(value="merge")
        self.edit_output_dir_var = tk.StringVar(value=str(ae.default_output_root(DEFAULT_AUDIO_DIR)))
        self.edit_output_name_var = tk.StringVar(value="")
        self.edit_gap_var = tk.StringVar(value="0.5초")
        self.edit_loudnorm_var = tk.BooleanVar(value=False)
        self.edit_copy_var = tk.BooleanVar(value=False)
        self.edit_chain_var = tk.BooleanVar(value=False)
        self.quick_file_var = tk.StringVar(value="항목을 선택하면 여기서 구간을 바로 편집할 수 있습니다.")
        self.quick_seg_var = tk.StringVar(value="")
        self.silence_min_var = tk.StringVar(value="1.2")

        # 탭 2: 자막 생성 상태
        self.target_var = tk.StringVar(value=initial_target)
        self.ignore_txt_var = tk.BooleanVar(value=False)
        self.force_var = tk.BooleanVar(value=False)
        self.translate_only_var = tk.BooleanVar(value=False)
        self.no_translate_var = tk.BooleanVar(value=False)
        self.srt_var = tk.BooleanVar(value=False)

        self.status_var = tk.StringVar(value="대기 중 — MP3를 편집하거나 자막(.json)을 생성할 대상을 선택하세요.")

        self._setup_style()
        self._build_ui()
        self._on_edit_mode_change(recompute_dir=False)
        self._on_copy_toggle()

        # 실행 인자로 대상이 넘어오면 기존 워크플로우(자막 생성 탭) 바로 표시
        if initial_target:
            self.notebook.select(self.transcribe_tab)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_logs()

    # ------------------------------------------------------------------
    # 스타일 & 레이아웃
    # ------------------------------------------------------------------
    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#F2F2F7")
        style.configure("Card.TFrame", background="#FFFFFF")
        style.configure("TLabel", background="#F2F2F7", foreground="#1C1C1E", font=("Malgun Gothic", 10))
        style.configure("Card.TLabel", background="#FFFFFF", foreground="#1C1C1E", font=("Malgun Gothic", 9))
        style.configure("CardBold.TLabel", background="#FFFFFF", foreground="#1C1C1E", font=("Malgun Gothic", 9, "bold"))
        style.configure("Sub.TLabel", background="#F2F2F7", foreground="#636366", font=("Malgun Gothic", 9))
        style.configure("CardSub.TLabel", background="#FFFFFF", foreground="#636366", font=("Malgun Gothic", 8))
        style.configure("Title.TLabel", background="#F2F2F7", foreground="#1C1C1E", font=("Malgun Gothic", 14, "bold"))
        style.configure("Card.TCheckbutton", background="#FFFFFF", foreground="#1C1C1E", font=("Malgun Gothic", 9))
        style.configure("Card.TRadiobutton", background="#FFFFFF", foreground="#1C1C1E", font=("Malgun Gothic", 9))

        style.configure("TNotebook", background="#F2F2F7", borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background="#E5E5EA",
            foreground="#3A3A3C",
            font=("Malgun Gothic", 10, "bold"),
            padding=(16, 7),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", "#FFFFFF")],
            foreground=[("selected", "#007AFF")],
        )

        style.configure(
            "Tracks.Treeview",
            background="#FFFFFF",
            fieldbackground="#FFFFFF",
            foreground="#1C1C1E",
            rowheight=26,
            font=("Malgun Gothic", 9),
        )
        style.configure(
            "Tracks.Treeview.Heading",
            background="#F2F2F7",
            foreground="#3A3A3C",
            font=("Malgun Gothic", 9, "bold"),
        )
        style.map(
            "Tracks.Treeview",
            background=[("selected", "#E8F2FF")],
            foreground=[("selected", "#0055D4")],
        )

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill=tk.BOTH, expand=True)

        # 헤더
        header = ttk.Frame(outer)
        header.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(header, text="ShadowBook 오디오북 도구", style="Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(header, text="FFmpeg MP3 편집 · RTX 3060 WhisperX + Gemini 번역", style="Sub.TLabel").pack(
            side=tk.RIGHT, pady=(4, 0)
        )

        # 2탭 Notebook
        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        self.edit_tab = ttk.Frame(self.notebook, padding=(2, 8, 2, 2))
        self.transcribe_tab = ttk.Frame(self.notebook, padding=(2, 10, 2, 2))
        self.notebook.add(self.edit_tab, text="  1. MP3 자르기 · 합치기  ")
        self.notebook.add(self.transcribe_tab, text="  2. 자막(.json) 생성  ")

        self._build_edit_tab()
        self._build_transcribe_tab()

        # 공용 실시간 로그 영역
        log_header = ttk.Frame(outer)
        log_header.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(log_header, text="실행 로그", style="Sub.TLabel").pack(side=tk.LEFT)
        self.clear_btn = tk.Button(
            log_header,
            text="로그 지우기",
            command=self._clear_log,
            font=("Malgun Gothic", 8),
            bg="#E5E5EA",
            fg="#3A3A3C",
            relief=tk.FLAT,
            padx=8,
            pady=2,
            cursor="hand2",
        )
        self.clear_btn.pack(side=tk.RIGHT)

        log_card = tk.Frame(outer, bg="#1C1C1E", bd=0, highlightthickness=1, highlightbackground="#D1D1D6")
        log_card.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        self.log_box = scrolledtext.ScrolledText(
            log_card,
            height=9,
            font=("Consolas", 9),
            bg="#1C1C1E",
            fg="#F2F2F7",
            insertbackground="#FFFFFF",
            relief=tk.FLAT,
            padx=10,
            pady=8,
            wrap=tk.WORD,
            state=tk.DISABLED,
        )
        self.log_box.pack(fill=tk.BOTH, expand=True)

        # 하단 상태바
        ttk.Label(outer, textvariable=self.status_var, style="Sub.TLabel").pack(anchor=tk.W)

    # ------------------------------------------------------------------
    # 탭 1: MP3 자르기·합치기
    # ------------------------------------------------------------------
    def _build_edit_tab(self) -> None:
        tab = self.edit_tab

        # 1) 입력 & 목록표 카드
        list_card = tk.Frame(tab, bg="#FFFFFF", bd=0, highlightthickness=1, highlightbackground="#E5E5EA", padx=12, pady=10)
        list_card.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        top_bar = tk.Frame(list_card, bg="#FFFFFF")
        top_bar.pack(fill=tk.X, pady=(0, 6))

        self.edit_add_folder_btn = self._mk_btn(top_bar, "폴더 추가", self._edit_add_folder, "#E8F2FF", "#007AFF", bold=True)
        self.edit_add_folder_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.edit_add_files_btn = self._mk_btn(top_bar, "파일 추가", self._edit_add_files, "#EFEFF4", "#1C1C1E", bold=True)
        self.edit_add_files_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.edit_tsv_paste_btn = self._mk_btn(top_bar, "TSV 붙여넣기", self._open_tsv_paste_dialog, "#EFEFF4", "#1C1C1E")
        self.edit_tsv_paste_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.edit_load_recipe_btn = self._mk_btn(top_bar, "작업표 열기", self._load_recipe_file, "#EFEFF4", "#1C1C1E")
        self.edit_load_recipe_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.edit_save_recipe_btn = self._mk_btn(top_bar, "작업표 저장", self._save_recipe_file, "#EFEFF4", "#1C1C1E")
        self.edit_save_recipe_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.edit_clear_list_btn = self._mk_btn(top_bar, "목록 비우기", self._clear_track_list, "#F2F2F7", "#636366")
        self.edit_clear_list_btn.pack(side=tk.RIGHT)

        # 목록 Treeview
        tree_wrap = tk.Frame(list_card, bg="#FFFFFF")
        tree_wrap.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        cols = ("use", "order", "name", "dur", "segments")
        self.tree = ttk.Treeview(
            tree_wrap,
            columns=cols,
            show="headings",
            selectmode="browse",
            height=6,
            style="Tracks.Treeview",
        )
        self.tree.heading("use", text="사용")
        self.tree.heading("order", text="#")
        self.tree.heading("name", text="파일명")
        self.tree.heading("dur", text="길이")
        self.tree.heading("segments", text="유지 구간 (비우면 전체 · 예: 0:12-2:10, 2:45-끝)")

        self.tree.column("use", width=46, minwidth=42, anchor=tk.CENTER, stretch=False)
        self.tree.column("order", width=36, minwidth=32, anchor=tk.CENTER, stretch=False)
        self.tree.column("name", width=270, minwidth=160, anchor=tk.W, stretch=True)
        self.tree.column("dur", width=70, minwidth=60, anchor=tk.CENTER, stretch=False)
        self.tree.column("segments", width=340, minwidth=180, anchor=tk.W, stretch=True)

        y_scroll = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=y_scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        y_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<space>", self._on_tree_space)

        # 선택 항목 빠른 구간 입력 + 순서/보조 버튼 바
        edit_bar = tk.Frame(list_card, bg="#F8F8FA", highlightthickness=1, highlightbackground="#E5E5EA", padx=8, pady=6)
        edit_bar.pack(fill=tk.X)

        row_top = tk.Frame(edit_bar, bg="#F8F8FA")
        row_top.pack(fill=tk.X, pady=(0, 5))

        tk.Label(
            row_top,
            textvariable=self.quick_file_var,
            bg="#F8F8FA",
            fg="#3A3A3C",
            font=("Malgun Gothic", 8, "bold"),
            anchor=tk.W,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._mk_btn(row_top, "▲", lambda: self._move_selected(-1), "#E5E5EA", "#1C1C1E", padx=7, pady=2).pack(
            side=tk.LEFT, padx=(6, 3)
        )
        self._mk_btn(row_top, "▼", lambda: self._move_selected(1), "#E5E5EA", "#1C1C1E", padx=7, pady=2).pack(
            side=tk.LEFT, padx=(0, 3)
        )
        self._mk_btn(row_top, "체크 토글", self._toggle_selected_enabled, "#E5E5EA", "#1C1C1E", padx=8, pady=2).pack(
            side=tk.LEFT, padx=(0, 3)
        )
        self._mk_btn(row_top, "삭제", self._delete_selected_row, "#FFE5E5", "#FF3B30", padx=8, pady=2).pack(side=tk.LEFT)

        row_mid = tk.Frame(edit_bar, bg="#F8F8FA")
        row_mid.pack(fill=tk.X)

        tk.Label(row_mid, text="유지 구간:", bg="#F8F8FA", fg="#1C1C1E", font=("Malgun Gothic", 9)).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self.quick_seg_entry = tk.Entry(
            row_mid,
            textvariable=self.quick_seg_var,
            font=("Malgun Gothic", 9),
            bg="#FFFFFF",
            fg="#1C1C1E",
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground="#D1D1D6",
            highlightcolor="#007AFF",
        )
        self.quick_seg_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3, padx=(0, 6))
        self.quick_seg_entry.bind("<Return>", lambda _e: self._apply_quick_segment())

        self._mk_btn(row_mid, "구간 적용", self._apply_quick_segment, "#007AFF", "#FFFFFF", bold=True, padx=10, pady=3).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self.silence_btn = self._mk_btn(
            row_mid, "무음 경계 찾기", self._run_detect_silence, "#E8F2FF", "#007AFF", bold=True, padx=9, pady=3
        )
        self.silence_btn.pack(side=tk.LEFT, padx=(0, 4))

        tk.Label(row_mid, text="기준(초):", bg="#F8F8FA", fg="#636366", font=("Malgun Gothic", 8)).pack(side=tk.LEFT)
        tk.Entry(
            row_mid,
            textvariable=self.silence_min_var,
            width=4,
            justify=tk.CENTER,
            font=("Malgun Gothic", 8),
            bg="#FFFFFF",
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground="#D1D1D6",
        ).pack(side=tk.LEFT, ipady=2, padx=(2, 6))

        self._mk_btn(row_mid, "▶ 시작 4초", lambda: self._preview_boundary("start"), "#EFEFF4", "#1C1C1E", padx=8, pady=3).pack(
            side=tk.LEFT, padx=(0, 3)
        )
        self._mk_btn(row_mid, "▶ 끝 4초", lambda: self._preview_boundary("end"), "#EFEFF4", "#1C1C1E", padx=8, pady=3).pack(
            side=tk.LEFT, padx=(0, 3)
        )
        self._mk_btn(row_mid, "■", self._stop_preview, "#FFE5E5", "#FF3B30", padx=6, pady=3).pack(side=tk.LEFT)

        # 2) 출력 & 옵션 카드
        opt_card = tk.Frame(tab, bg="#FFFFFF", bd=0, highlightthickness=1, highlightbackground="#E5E5EA", padx=12, pady=9)
        opt_card.pack(fill=tk.X, pady=(0, 8))

        # 모드 행
        mode_row = tk.Frame(opt_card, bg="#FFFFFF")
        mode_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(mode_row, text="작업 모드:", style="CardBold.TLabel").pack(side=tk.LEFT, padx=(0, 8))
        for val, label in [
            ("merge", "하나로 합치기"),
            ("trim", "파일별 개별 자르기"),
            ("split", "구간별 쪼개기"),
        ]:
            ttk.Radiobutton(
                mode_row,
                text=label,
                value=val,
                variable=self.edit_mode_var,
                command=self._on_edit_mode_change,
                style="Card.TRadiobutton",
            ).pack(side=tk.LEFT, padx=(0, 14))

        ttk.Label(mode_row, text="합치기 파일명:", style="Card.TLabel").pack(side=tk.LEFT, padx=(8, 4))
        self.output_name_entry = tk.Entry(
            mode_row,
            textvariable=self.edit_output_name_var,
            font=("Malgun Gothic", 9),
            bg="#F2F2F7",
            fg="#1C1C1E",
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground="#D1D1D6",
            highlightcolor="#007AFF",
        )
        self.output_name_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3)

        # 출력 폴더 행
        out_row = tk.Frame(opt_card, bg="#FFFFFF")
        out_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(out_row, text="출력 폴더:", style="CardBold.TLabel").pack(side=tk.LEFT, padx=(0, 8))
        self.output_dir_entry = tk.Entry(
            out_row,
            textvariable=self.edit_output_dir_var,
            font=("Malgun Gothic", 9),
            bg="#F2F2F7",
            fg="#1C1C1E",
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground="#D1D1D6",
            highlightcolor="#007AFF",
        )
        self.output_dir_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3, padx=(0, 6))
        self._mk_btn(out_row, "폴더 변경", self._choose_edit_output_dir, "#EFEFF4", "#1C1C1E", padx=9, pady=3).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        self._mk_btn(out_row, "자동 경로", self._reset_auto_output_dir, "#E8F2FF", "#007AFF", padx=9, pady=3).pack(
            side=tk.LEFT
        )

        # FFmpeg 옵션 행
        ff_row = tk.Frame(opt_card, bg="#FFFFFF")
        ff_row.pack(fill=tk.X)

        ttk.Label(ff_row, text="구간 간 무음:", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        self.gap_combo = ttk.Combobox(
            ff_row,
            textvariable=self.edit_gap_var,
            values=["0초", "0.5초", "1.0초", "1.5초"],
            width=6,
            state="readonly",
            font=("Malgun Gothic", 9),
        )
        self.gap_combo.pack(side=tk.LEFT, padx=(0, 14))

        self.loudnorm_chk = ttk.Checkbutton(
            ff_row,
            text="음량 균일화 (loudnorm)",
            variable=self.edit_loudnorm_var,
            style="Card.TCheckbutton",
        )
        self.loudnorm_chk.pack(side=tk.LEFT, padx=(0, 14))

        self.copy_chk = ttk.Checkbutton(
            ff_row,
            text="빠른 무손실 복사 (-c copy)",
            variable=self.edit_copy_var,
            command=self._on_copy_toggle,
            style="Card.TCheckbutton",
        )
        self.copy_chk.pack(side=tk.LEFT, padx=(0, 14))

        ttk.Checkbutton(
            ff_row,
            text="완료 후 바로 자막 생성 이어서 실행",
            variable=self.edit_chain_var,
            style="Card.TCheckbutton",
        ).pack(side=tk.LEFT)

        # 3) 실행 버튼 행
        action_row = ttk.Frame(tab)
        action_row.pack(fill=tk.X)

        self.edit_start_btn = self._mk_btn(
            action_row, "▶  MP3 편집 시작", self._start_edit_job, "#007AFF", "#FFFFFF", bold=True, padx=18, pady=7
        )
        self.edit_start_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.edit_stop_btn = self._mk_btn(
            action_row, "■  중지", self._stop_job, "#FFE5E5", "#FF3B30", bold=True, padx=14, pady=7
        )
        self.edit_stop_btn.configure(state=tk.DISABLED)
        self.edit_stop_btn.pack(side=tk.LEFT, padx=(0, 10))

        self.send_to_transcribe_btn = self._mk_btn(
            action_row,
            "→ 결과물로 자막 생성 탭 열기",
            self._send_output_to_transcribe,
            "#E8F8EE",
            "#1B8A4B",
            bold=True,
            padx=12,
            pady=7,
        )
        self.send_to_transcribe_btn.configure(state=tk.DISABLED)
        self.send_to_transcribe_btn.pack(side=tk.RIGHT)

    # ------------------------------------------------------------------
    # 탭 2: 자막(.json) 생성 (기존 기능 유지)
    # ------------------------------------------------------------------
    def _build_transcribe_tab(self) -> None:
        tab = self.transcribe_tab

        path_card = tk.Frame(tab, bg="#FFFFFF", bd=0, highlightthickness=1, highlightbackground="#E5E5EA", padx=14, pady=12)
        path_card.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(path_card, text="변환 대상 (폴더 또는 MP3 / JSON 파일)", style="CardBold.TLabel").pack(
            anchor=tk.W, pady=(0, 6)
        )

        path_row = tk.Frame(path_card, bg="#FFFFFF")
        path_row.pack(fill=tk.X)

        self.path_entry = tk.Entry(
            path_row,
            textvariable=self.target_var,
            font=("Malgun Gothic", 10),
            bg="#F2F2F7",
            fg="#1C1C1E",
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground="#D1D1D6",
            highlightcolor="#007AFF",
        )
        self.path_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(0, 8))

        self.folder_btn = self._mk_btn(path_row, "폴더 선택", self._choose_folder, "#E8F2FF", "#007AFF", bold=True, padx=12, pady=6)
        self.folder_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.file_btn = self._mk_btn(path_row, "파일 선택", self._choose_file, "#EFEFF4", "#1C1C1E", bold=True, padx=12, pady=6)
        self.file_btn.pack(side=tk.LEFT)

        opt_card = tk.Frame(tab, bg="#FFFFFF", bd=0, highlightthickness=1, highlightbackground="#E5E5EA", padx=14, pady=10)
        opt_card.pack(fill=tk.X, pady=(0, 10))

        opt_grid = tk.Frame(opt_card, bg="#FFFFFF")
        opt_grid.pack(fill=tk.X)

        ttk.Checkbutton(
            opt_grid,
            text="기존 원문(.txt/.pdf 등) 무시하고 WhisperX 단독 생성 (--ignore-txt)",
            variable=self.ignore_txt_var,
            style="Card.TCheckbutton",
        ).grid(row=0, column=0, sticky=tk.W, pady=2, padx=(0, 16))

        ttk.Checkbutton(
            opt_grid,
            text="이미 있는 JSON 덮어쓰기 (--force)",
            variable=self.force_var,
            style="Card.TCheckbutton",
        ).grid(row=0, column=1, sticky=tk.W, pady=2)

        ttk.Checkbutton(
            opt_grid,
            text="기존 JSON에 누락된 한글 번역만 채우기 (--translate-only)",
            variable=self.translate_only_var,
            command=self._on_option_toggle,
            style="Card.TCheckbutton",
        ).grid(row=1, column=0, sticky=tk.W, pady=2, padx=(0, 16))

        ttk.Checkbutton(
            opt_grid,
            text="Subtitle Edit용 .srt 파일도 함께 저장 (--srt)",
            variable=self.srt_var,
            style="Card.TCheckbutton",
        ).grid(row=1, column=1, sticky=tk.W, pady=2)

        ttk.Checkbutton(
            opt_grid,
            text="한글 번역 건너뛰고 영문 자막만 생성 (--no-translate)",
            variable=self.no_translate_var,
            command=self._on_option_toggle,
            style="Card.TCheckbutton",
        ).grid(row=2, column=0, sticky=tk.W, pady=2, padx=(0, 16))

        action_row = ttk.Frame(tab)
        action_row.pack(fill=tk.X)

        self.start_btn = self._mk_btn(
            action_row, "▶  변환 시작", self._start_transcribe_job, "#007AFF", "#FFFFFF", bold=True, padx=20, pady=8
        )
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.stop_btn = self._mk_btn(
            action_row, "■  중지", self._stop_job, "#FFE5E5", "#FF3B30", bold=True, padx=14, pady=8
        )
        self.stop_btn.configure(state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT)

    def _mk_btn(
        self,
        parent: tk.Misc,
        text: str,
        command: object,
        bg: str,
        fg: str,
        bold: bool = False,
        padx: int = 10,
        pady: int = 4,
    ) -> tk.Button:
        font = ("Malgun Gothic", 9, "bold") if bold else ("Malgun Gothic", 9)
        return tk.Button(
            parent,
            text=text,
            command=command,  # type: ignore[arg-type]
            font=font,
            bg=bg,
            fg=fg,
            activebackground=bg,
            activeforeground=fg,
            relief=tk.FLAT,
            padx=padx,
            pady=pady,
            cursor="hand2",
        )

    # ------------------------------------------------------------------
    # 탭 1: 목록 관리 / 구간 편집 / 보조 기능
    # ------------------------------------------------------------------
    def _edit_initial_dir(self) -> str:
        if self.rows and self.rows[-1].path.parent.is_dir():
            return str(self.rows[-1].path.parent)
        if DEFAULT_AUDIO_DIR.is_dir():
            return str(DEFAULT_AUDIO_DIR)
        return str(Path.home())

    def _edit_add_folder(self) -> None:
        selected = filedialog.askdirectory(
            title="편집할 오디오북 폴더 선택",
            initialdir=self._edit_initial_dir(),
        )
        if not selected:
            return
        files = ae.collect_audio_files(Path(selected))
        if not files:
            messagebox.showinfo("파일 없음", "선택한 폴더 바로 아래에 지원되는 오디오 파일이 없습니다.")
            return
        self._add_track_items([ae.EditItem(path=f) for f in files])

    def _edit_add_files(self) -> None:
        selected = filedialog.askopenfilenames(
            title="편집할 오디오 파일 선택",
            initialdir=self._edit_initial_dir(),
            filetypes=[
                ("오디오 파일", "*.mp3 *.m4a *.m4b *.wav *.ogg *.flac *.aac *.opus"),
                ("모든 파일", "*.*"),
            ],
        )
        if not selected:
            return
        files = sorted((Path(p) for p in selected), key=ae.natural_key)
        self._add_track_items([ae.EditItem(path=f) for f in files])

    def _add_track_items(self, items: list[ae.EditItem], replace: bool = False) -> None:
        if replace:
            self.rows.clear()
            for child in self.tree.get_children():
                self.tree.delete(child)
            self.custom_output_dir = False

        added_rows: list[TrackRow] = []
        for it in items:
            self._row_seq += 1
            iid = f"r{self._row_seq}"
            row = TrackRow(
                iid=iid,
                path=it.path,
                duration=None,
                segments=it.segments,
                enabled=it.enabled,
            )
            self.rows.append(row)
            added_rows.append(row)

        self._refresh_tree()
        self._update_auto_output_fields()
        if added_rows:
            self.tree.selection_set(added_rows[0].iid)
            self._sync_quick_editor()
            threading.Thread(target=self._probe_rows_worker, args=(added_rows,), daemon=True).start()

    def _probe_rows_worker(self, rows: list[TrackRow]) -> None:
        for row in rows:
            try:
                info = ae.probe_audio(row.path)
                dur = info.duration
            except Exception:  # noqa: BLE001
                dur = -1.0
            self.root.after(0, self._apply_row_duration, row.iid, dur)

    def _apply_row_duration(self, iid: str, dur: float) -> None:
        row = self._find_row(iid)
        if not row:
            return
        row.duration = dur if dur >= 0 else None
        if self.tree.exists(iid):
            dur_str = ae.format_time(row.duration) if row.duration is not None else "오류"
            self.tree.set(iid, "dur", dur_str)
        self._sync_quick_editor()

    def _refresh_tree(self) -> None:
        selected = self.tree.selection()
        sel_iid = selected[0] if selected else None
        for child in self.tree.get_children():
            self.tree.delete(child)
        for idx, row in enumerate(self.rows, 1):
            dur_str = "..." if row.duration is None else ae.format_time(row.duration)
            seg_disp = row.segments if row.segments else "(전체)"
            self.tree.insert(
                "",
                tk.END,
                iid=row.iid,
                values=("☑" if row.enabled else "☐", idx, row.path.name, dur_str, seg_disp),
            )
        if sel_iid and self.tree.exists(sel_iid):
            self.tree.selection_set(sel_iid)

    def _find_row(self, iid: str) -> TrackRow | None:
        for r in self.rows:
            if r.iid == iid:
                return r
        return None

    def _selected_row(self) -> TrackRow | None:
        sel = self.tree.selection()
        if not sel:
            return None
        return self._find_row(sel[0])

    def _on_tree_select(self, _event: object = None) -> None:
        self._sync_quick_editor()

    def _on_tree_click(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        col = self.tree.identify_column(event.x)
        iid = self.tree.identify_row(event.y)
        if col == "#1" and iid:
            row = self._find_row(iid)
            if row:
                row.enabled = not row.enabled
                self.tree.set(iid, "use", "☑" if row.enabled else "☐")

    def _on_tree_double_click(self, _event: object = None) -> None:
        self._sync_quick_editor()
        self.quick_seg_entry.focus_set()
        self.quick_seg_entry.selection_range(0, tk.END)

    def _on_tree_space(self, _event: object = None) -> str:
        self._toggle_selected_enabled()
        return "break"

    def _sync_quick_editor(self) -> None:
        row = self._selected_row()
        if not row:
            self.quick_file_var.set("항목을 선택하면 여기서 구간을 바로 편집할 수 있습니다.")
            self.quick_seg_var.set("")
            return
        dur_str = ae.format_time(row.duration) if row.duration is not None else "확인 중"
        self.quick_file_var.set(f"선택 파일: {row.path.name}  (전체 길이: {dur_str})")
        self.quick_seg_var.set(row.segments)

    def _apply_quick_segment(self) -> None:
        row = self._selected_row()
        if not row:
            return
        raw = self.quick_seg_var.get().strip()
        if raw:
            try:
                ae.parse_segments_spec(raw, duration=row.duration)
            except ValueError as exc:
                messagebox.showwarning("구간 형식 확인", str(exc))
                return
        row.segments = raw
        if self.tree.exists(row.iid):
            self.tree.set(row.iid, "segments", raw if raw else "(전체)")
        self.status_var.set(f"구간 적용됨: {row.path.name} → {raw or '전체'}")

    def _toggle_selected_enabled(self) -> None:
        row = self._selected_row()
        if not row:
            return
        row.enabled = not row.enabled
        if self.tree.exists(row.iid):
            self.tree.set(row.iid, "use", "☑" if row.enabled else "☐")

    def _move_selected(self, delta: int) -> None:
        row = self._selected_row()
        if not row:
            return
        idx = self.rows.index(row)
        new_idx = idx + delta
        if not (0 <= new_idx < len(self.rows)):
            return
        self.rows[idx], self.rows[new_idx] = self.rows[new_idx], self.rows[idx]
        self._refresh_tree()
        self.tree.selection_set(row.iid)

    def _delete_selected_row(self) -> None:
        row = self._selected_row()
        if not row:
            return
        self.rows.remove(row)
        self._refresh_tree()
        self._update_auto_output_fields()
        self._sync_quick_editor()

    def _clear_track_list(self) -> None:
        if not self.rows:
            return
        self.rows.clear()
        self.custom_output_dir = False
        self._refresh_tree()
        self._update_auto_output_fields()
        self._sync_quick_editor()

    def _on_edit_mode_change(self, recompute_dir: bool = True) -> None:
        is_merge = self.edit_mode_var.get() == "merge"
        self.output_name_entry.configure(state=tk.NORMAL if is_merge else tk.DISABLED)
        if recompute_dir:
            self._update_auto_output_fields()

    def _on_copy_toggle(self) -> None:
        is_copy = self.edit_copy_var.get()
        if is_copy:
            self.gap_combo.configure(state="disabled")
            self.loudnorm_chk.configure(state=tk.DISABLED)
        else:
            self.gap_combo.configure(state="readonly")
            self.loudnorm_chk.configure(state=tk.NORMAL)

    def _update_auto_output_fields(self) -> None:
        paths = [r.path for r in self.rows]
        if not self.custom_output_dir:
            auto_dir = ae.compute_default_output_dir(
                paths,
                mode=self.edit_mode_var.get(),
                base_audio_dir=DEFAULT_AUDIO_DIR,
            )
            self.edit_output_dir_var.set(str(auto_dir))
        if paths and not self.edit_output_name_var.get().strip():
            self.edit_output_name_var.set(ae.suggest_merge_filename(paths))
        elif not paths:
            self.edit_output_name_var.set("")

    def _choose_edit_output_dir(self) -> None:
        cur = self.edit_output_dir_var.get().strip()
        init = cur if cur and Path(cur).is_dir() else str(ae.default_output_root(DEFAULT_AUDIO_DIR))
        if not Path(init).is_dir():
            init = str(DEFAULT_AUDIO_DIR)
        selected = filedialog.askdirectory(title="편집 결과물 저장 폴더 선택", initialdir=init)
        if selected:
            self.custom_output_dir = True
            self.edit_output_dir_var.set(str(Path(selected)))

    def _reset_auto_output_dir(self) -> None:
        self.custom_output_dir = False
        self.edit_output_name_var.set(ae.suggest_merge_filename([r.path for r in self.rows]) if self.rows else "")
        self._update_auto_output_fields()

    # ------------------------------------------------------------------
    # TSV / JSON 작업표 입출력
    # ------------------------------------------------------------------
    def _open_tsv_paste_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("TSV 작업표 붙여넣기")
        dlg.geometry("640x360")
        dlg.configure(bg="#F2F2F7")
        dlg.transient(self.root)
        dlg.grab_set()

        ttk.Label(
            dlg,
            text="엑셀·구글시트·메모장에서 '파일경로[TAB]유지구간[TAB]사용(Y/N)' 형식으로 붙여넣으세요.",
            style="Sub.TLabel",
        ).pack(anchor=tk.W, padx=12, pady=(10, 4))

        txt = scrolledtext.ScrolledText(dlg, font=("Consolas", 9), wrap=tk.NONE, height=14)
        txt.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 8))

        btn_row = ttk.Frame(dlg)
        btn_row.pack(fill=tk.X, padx=12, pady=(0, 10))

        def apply_tsv(replace: bool) -> None:
            raw = txt.get("1.0", tk.END)
            items = ae.parse_tsv_text(raw, base_dir=DEFAULT_AUDIO_DIR)
            if not items:
                messagebox.showwarning("입력 확인", "유효한 TSV 행을 찾지 못했습니다.", parent=dlg)
                return
            self._add_track_items(items, replace=replace)
            dlg.destroy()

        self._mk_btn(btn_row, "기존 목록에 추가", lambda: apply_tsv(False), "#007AFF", "#FFFFFF", bold=True).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self._mk_btn(btn_row, "목록 교체", lambda: apply_tsv(True), "#E8F2FF", "#007AFF", bold=True).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self._mk_btn(btn_row, "현재 목록 TSV 복사", self._copy_current_tsv, "#EFEFF4", "#1C1C1E").pack(side=tk.LEFT)
        self._mk_btn(btn_row, "닫기", dlg.destroy, "#E5E5EA", "#3A3A3C").pack(side=tk.RIGHT)

    def _copy_current_tsv(self) -> None:
        if not self.rows:
            messagebox.showinfo("목록 비어 있음", "복사할 항목이 없습니다.")
            return
        tsv = ae.dump_tsv_text([ae.EditItem(r.path, r.segments, r.enabled) for r in self.rows])
        self.root.clipboard_clear()
        self.root.clipboard_append(tsv)
        self.status_var.set("현재 목록을 TSV 형식으로 클립보드에 복사했습니다.")

    def _load_recipe_file(self) -> None:
        selected = filedialog.askopenfilename(
            title="작업표 파일 불러오기 (JSON / TSV)",
            initialdir=self._edit_initial_dir(),
            filetypes=[("작업표 파일", "*.json *.tsv *.txt"), ("모든 파일", "*.*")],
        )
        if not selected:
            return
        p = Path(selected)
        try:
            if p.suffix.lower() == ".json":
                job = ae.load_recipe_json(p)
                self.edit_mode_var.set(job.mode)
                self._on_edit_mode_change(recompute_dir=False)
                self.custom_output_dir = True
                self.edit_output_dir_var.set(str(job.output_dir))
                self.edit_output_name_var.set(job.output_name)
                gap_str = f"{job.gap_sec:g}초"
                if gap_str in {"0초", "0.5초", "1초", "1.0초", "1.5초"}:
                    self.edit_gap_var.set("1.0초" if gap_str == "1초" else gap_str)
                self.edit_loudnorm_var.set(job.loudnorm)
                self.edit_copy_var.set(job.copy_codec)
                self._on_copy_toggle()
                self._add_track_items(job.items, replace=True)
            else:
                items = ae.parse_tsv_text(p.read_text(encoding="utf-8-sig"), base_dir=p.parent)
                if not items:
                    messagebox.showwarning("불러오기 실패", "유효한 TSV 항목이 없습니다.")
                    return
                self._add_track_items(items, replace=True)
            self.status_var.set(f"작업표를 불러왔습니다: {p.name}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("불러오기 오류", str(exc))

    def _save_recipe_file(self) -> None:
        if not self.rows:
            messagebox.showwarning("목록 확인", "저장할 파일 목록이 비어 있습니다.")
            return
        selected = filedialog.asksaveasfilename(
            title="작업표 저장 (JSON 또는 TSV)",
            initialdir=self._edit_initial_dir(),
            defaultextension=".json",
            filetypes=[("JSON 작업표", "*.json"), ("TSV 표 파일", "*.tsv")],
        )
        if not selected:
            return
        p = Path(selected)
        try:
            job = self._build_edit_job()
            if p.suffix.lower() == ".tsv":
                p.write_text(ae.dump_tsv_text(job.items), encoding="utf-8")
            else:
                ae.save_recipe_json(p, job)
            self.status_var.set(f"작업표 저장 완료: {p.name}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("저장 오류", str(exc))

    # ------------------------------------------------------------------
    # 경계 미리듣기 (ffplay) & 무음 경계 탐지
    # ------------------------------------------------------------------
    def _stop_preview(self) -> None:
        proc = self.preview_proc
        self.preview_proc = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

    def _preview_boundary(self, which: str) -> None:
        row = self._selected_row()
        if not row:
            messagebox.showinfo("선택 필요", "미리듣기할 파일을 목록에서 먼저 선택하세요.")
            return
        ffplay = shutil.which("ffplay")
        if not ffplay:
            messagebox.showwarning("ffplay 없음", "ffplay.exe를 찾을 수 없어 미리듣기를 실행할 수 없습니다.")
            return

        # 입력칸에 수정 중인 값이 있으면 우선 반영해서 미리듣기
        raw = self.quick_seg_var.get().strip()
        try:
            ranges = ae.parse_segments_spec(raw, duration=row.duration)
        except ValueError as exc:
            messagebox.showwarning("구간 형식 확인", str(exc))
            return

        if which == "start":
            start_t = ranges[0][0]
            dur_t = PREVIEW_DURATION_SEC
            if ranges[0][1] is not None:
                dur_t = min(dur_t, max(0.3, ranges[0][1] - start_t))
            desc = f"시작 지점 ({ae.format_time(start_t, True)} ~ +{dur_t:.1f}초)"
        else:
            last_s, last_e = ranges[-1]
            end_t = last_e if last_e is not None else (row.duration or 0.0)
            if end_t <= 0:
                messagebox.showinfo("길이 확인 중", "파일 길이 분석이 끝난 뒤 다시 시도하세요.")
                return
            start_t = max(last_s, end_t - PREVIEW_DURATION_SEC)
            dur_t = max(0.3, end_t - start_t)
            desc = f"끝 지점 ({ae.format_time(start_t, True)} ~ {ae.format_time(end_t, True)})"

        self._stop_preview()
        cmd = [
            ffplay,
            "-nodisp",
            "-autoexit",
            "-loglevel",
            "error",
            "-ss",
            f"{start_t:.3f}",
            "-t",
            f"{dur_t:.3f}",
            str(row.path),
        ]
        try:
            self.preview_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
            self.status_var.set(f"미리듣기 재생 중: {row.path.name} — {desc}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("미리듣기 실패", str(exc))

    def _run_detect_silence(self) -> None:
        if self.is_running:
            return
        row = self._selected_row()
        if not row:
            messagebox.showinfo("선택 필요", "무음 경계를 찾을 파일을 목록에서 먼저 선택하세요.")
            return
        try:
            min_s = float(self.silence_min_var.get().strip())
            if min_s <= 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning("입력 확인", "무음 기준(초)은 0보다 큰 숫자로 입력하세요. (예: 1.2)")
            return

        if not VENV_PYTHON.is_file():
            messagebox.showerror("환경 오류", f"가상환경 Python을 찾을 수 없습니다:\n{VENV_PYTHON}")
            return

        cmd = [
            str(VENV_PYTHON),
            "-u",
            str(AUDIO_EDIT_SCRIPT),
            "--detect-silence",
            str(row.path),
            "--min-silence",
            str(min_s),
        ]
        self._launch_subprocess(
            cmd=cmd,
            kind="silence",
            banner=f"[무음 탐지] {row.path.name} (최소 {min_s}초)",
            status_text=f"무음 경계 분석 중... ({row.path.name})",
        )

    # ------------------------------------------------------------------
    # 탭 1: MP3 편집 실행 & 자막 탭 연계
    # ------------------------------------------------------------------
    def _parse_gap_sec(self) -> float:
        raw = self.edit_gap_var.get().replace("초", "").strip()
        try:
            return max(0.0, float(raw))
        except ValueError:
            return 0.5

    def _build_edit_job(self) -> ae.EditJob:
        # 현재 선택 행의 미적용 입력이 있으면 먼저 반영
        sel = self._selected_row()
        if sel is not None:
            raw = self.quick_seg_var.get().strip()
            if raw != sel.segments:
                ae.parse_segments_spec(raw, duration=sel.duration)
                sel.segments = raw
                if self.tree.exists(sel.iid):
                    self.tree.set(sel.iid, "segments", raw if raw else "(전체)")

        items = [ae.EditItem(path=r.path, segments=r.segments, enabled=r.enabled) for r in self.rows]
        active = [it for it in items if it.enabled]
        if not active:
            raise ValueError("편집할 파일이 없거나 모두 체크 해제되어 있습니다.")

        # 실행 전 구간 문법 사전 검증
        for r in self.rows:
            if r.enabled and r.segments.strip():
                ae.parse_segments_spec(r.segments, duration=r.duration)

        out_dir_str = self.edit_output_dir_var.get().strip()
        if not out_dir_str:
            raise ValueError("출력 폴더를 지정하세요.")

        return ae.EditJob(
            mode=self.edit_mode_var.get(),
            items=items,
            output_dir=Path(out_dir_str),
            output_name=self.edit_output_name_var.get().strip(),
            gap_sec=0.0 if self.edit_copy_var.get() else self._parse_gap_sec(),
            loudnorm=False if self.edit_copy_var.get() else self.edit_loudnorm_var.get(),
            copy_codec=self.edit_copy_var.get(),
            bitrate="192k",
        )

    def _start_edit_job(self) -> None:
        if self.is_running:
            return
        if not VENV_PYTHON.is_file():
            messagebox.showerror("환경 오류", f"가상환경 Python을 찾을 수 없습니다:\n{VENV_PYTHON}")
            return
        try:
            job = self._build_edit_job()
        except ValueError as exc:
            messagebox.showwarning("입력 확인", str(exc))
            return

        self._stop_preview()
        self.last_edit_output = None
        self.send_to_transcribe_btn.configure(state=tk.DISABLED)
        self.chain_transcribe_after_edit = self.edit_chain_var.get()

        fd, tmp_name = tempfile.mkstemp(prefix="sb_recipe_", suffix=".json")
        os.close(fd)
        self.temp_recipe_path = Path(tmp_name)
        ae.save_recipe_json(self.temp_recipe_path, job)

        cmd = [str(VENV_PYTHON), "-u", str(AUDIO_EDIT_SCRIPT), "--recipe", str(self.temp_recipe_path)]
        self._launch_subprocess(
            cmd=cmd,
            kind="edit",
            banner=f"[MP3 편집] 모드={job.mode} | 파일={sum(1 for i in job.items if i.enabled)}개 → {job.output_dir}",
            status_text="FFmpeg MP3 편집 진행 중...",
        )

    def _send_output_to_transcribe(self) -> None:
        if not self.last_edit_output or not self.last_edit_output.exists():
            messagebox.showinfo("결과 없음", "먼저 MP3 편집을 완료해주세요.")
            return
        self.target_var.set(str(self.last_edit_output))
        self.notebook.select(self.transcribe_tab)
        self.status_var.set(f"자막 생성 대상 설정됨: {self.last_edit_output}")

    # ------------------------------------------------------------------
    # 탭 2: 자막 생성 실행 (기존 동작 유지)
    # ------------------------------------------------------------------
    def _get_initial_dir(self) -> str:
        cur = self.target_var.get().strip().strip('"')
        if cur:
            p = Path(cur)
            if p.is_dir():
                return str(p)
            if p.parent.is_dir():
                return str(p.parent)
        if DEFAULT_AUDIO_DIR.is_dir():
            return str(DEFAULT_AUDIO_DIR)
        return str(Path.home())

    def _choose_folder(self) -> None:
        selected = filedialog.askdirectory(
            title="변환할 오디오북 폴더 선택",
            initialdir=self._get_initial_dir(),
        )
        if selected:
            self.target_var.set(str(Path(selected)))

    def _choose_file(self) -> None:
        selected = filedialog.askopenfilename(
            title="변환할 오디오 또는 JSON 파일 선택",
            initialdir=self._get_initial_dir(),
            filetypes=[
                ("오디오 / JSON 파일", "*.mp3 *.m4a *.m4b *.wav *.ogg *.flac *.json"),
                ("모든 파일", "*.*"),
            ],
        )
        if selected:
            self.target_var.set(str(Path(selected)))

    def _on_option_toggle(self) -> None:
        if self.translate_only_var.get():
            if self.no_translate_var.get():
                self.no_translate_var.set(False)
            if self.force_var.get():
                self.force_var.set(False)

    def _start_transcribe_job(self) -> None:
        if self.is_running:
            return
        target = self.target_var.get().strip().strip('"')
        target_p = Path(target) if target else None
        if not target_p or not target_p.exists():
            messagebox.showwarning("경로 확인", "변환할 폴더 또는 파일을 먼저 선택해주세요.")
            return
        if not VENV_PYTHON.is_file():
            messagebox.showerror("환경 오류", f"가상환경 Python을 찾을 수 없습니다:\n{VENV_PYTHON}")
            return

        if target_p.is_file() and target_p.suffix.lower() == ".json" and not self.translate_only_var.get():
            if messagebox.askyesno(
                "옵션 확인",
                "JSON 파일을 선택했습니다. '기존 JSON에 누락된 한글 번역만 채우기(--translate-only)' 옵션으로 실행할까요?",
            ):
                self.translate_only_var.set(True)
                self._on_option_toggle()
            else:
                return

        if self.translate_only_var.get() and self.no_translate_var.get():
            messagebox.showwarning("옵션 충돌", "--translate-only와 --no-translate는 함께 사용할 수 없습니다.")
            return

        cmd = [str(VENV_PYTHON), "-u", str(TRANSCRIBE_SCRIPT), target]
        if self.ignore_txt_var.get():
            cmd.append("--ignore-txt")
        if self.force_var.get() and not self.translate_only_var.get():
            cmd.append("--force")
        if self.translate_only_var.get():
            cmd.append("--translate-only")
        if self.no_translate_var.get():
            cmd.append("--no-translate")
        if self.srt_var.get():
            cmd.append("--srt")

        self._launch_subprocess(
            cmd=cmd,
            kind="transcribe",
            banner=f"[자막 생성] {target}",
            status_text="변환 진행 중... (GPU 및 Gemini 번역 실행)",
        )

    # ------------------------------------------------------------------
    # 공용 서브프로세스 실행 · 로그 · 안전 중지
    # ------------------------------------------------------------------
    def _launch_subprocess(self, cmd: list[str], kind: str, banner: str, status_text: str) -> None:
        self.stop_requested = False
        self.running_kind = kind
        self._set_running_ui(True)
        self.status_var.set(status_text)
        self._append_log(f"\n{'=' * 64}\n{banner}\n{'=' * 64}\n")
        threading.Thread(target=self._run_worker, args=(cmd,), daemon=True).start()

    def _run_worker(self, cmd: list[str]) -> None:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(ROOT_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=CREATE_NO_WINDOW,
            )
            self.proc = proc
            if self.stop_requested:
                self._kill_process_tree(proc)
            assert proc.stdout is not None
            for line in proc.stdout:
                self.log_queue.put(line)
            rc = proc.wait()
            self.log_queue.put(f"__DONE__:{rc}")
        except Exception as exc:  # noqa: BLE001
            self.log_queue.put(f"[오류] 실행 실패: {exc}\n")
            self.log_queue.put("__DONE__:-1")
        finally:
            self.proc = None

    def _set_running_ui(self, running: bool) -> None:
        self.is_running = running
        run_state = tk.DISABLED if running else tk.NORMAL
        stop_state = tk.NORMAL if running else tk.DISABLED

        self.start_btn.configure(state=run_state)
        self.stop_btn.configure(state=stop_state)
        self.folder_btn.configure(state=run_state)
        self.file_btn.configure(state=run_state)

        self.edit_start_btn.configure(state=run_state)
        self.edit_stop_btn.configure(state=stop_state)
        self.edit_add_folder_btn.configure(state=run_state)
        self.edit_add_files_btn.configure(state=run_state)
        self.edit_tsv_paste_btn.configure(state=run_state)
        self.edit_load_recipe_btn.configure(state=run_state)
        self.edit_clear_list_btn.configure(state=run_state)
        self.silence_btn.configure(state=run_state)

    def _kill_process_tree(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=5,
                )
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def _stop_job(self) -> None:
        self.stop_requested = True
        self.chain_transcribe_after_edit = False
        proc = self.proc
        if proc and proc.poll() is None:
            self.status_var.set("중지 요청 중... (프로세스 종료 확인 중)")
            self.log_queue.put("\n[중지 요청] 실행 중인 프로세스 트리를 종료합니다...\n")
            threading.Thread(target=self._kill_process_tree, args=(proc,), daemon=True).start()

    def _cleanup_temp_recipe(self) -> None:
        if self.temp_recipe_path and self.temp_recipe_path.exists():
            try:
                self.temp_recipe_path.unlink()
            except OSError:
                pass
        self.temp_recipe_path = None

    def _append_log(self, text: str) -> None:
        if not text:
            return
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.insert(tk.END, text)
        try:
            line_count = int(self.log_box.index("end-1c").split(".")[0])
            if line_count > MAX_LOG_LINES:
                excess = line_count - MAX_LOG_LINES
                self.log_box.delete("1.0", f"{excess + 1}.0")
        except Exception:  # noqa: BLE001
            pass
        self.log_box.see(tk.END)
        self.log_box.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.delete("1.0", tk.END)
        self.log_box.configure(state=tk.DISABLED)

    def _poll_logs(self) -> None:
        chunks: list[str] = []
        done_rc: int | None = None
        processed = 0
        try:
            while processed < 150:
                msg = self.log_queue.get_nowait()
                processed += 1
                if msg.startswith("__DONE__:"):
                    done_rc = int(msg.split(":", 1)[1])
                    break
                if msg.startswith(ae.OUTPUT_TARGET_PREFIX):
                    out_str = msg[len(ae.OUTPUT_TARGET_PREFIX) :].strip()
                    if out_str:
                        self.last_edit_output = Path(out_str)
                    continue
                chunks.append(msg)
        except queue.Empty:
            pass

        if chunks:
            self._append_log("".join(chunks))

        if done_rc is not None:
            finished_kind = self.running_kind
            self.running_kind = ""
            self._cleanup_temp_recipe()
            self._set_running_ui(False)

            if self.stop_requested:
                self.status_var.set("작업이 사용자 요청으로 중단되었습니다.")
            elif finished_kind == "edit":
                if done_rc == 0:
                    if self.last_edit_output and self.last_edit_output.exists():
                        self.send_to_transcribe_btn.configure(state=tk.NORMAL)
                    self.status_var.set(f"MP3 편집 완료! 결과: {self.last_edit_output or self.edit_output_dir_var.get()}")
                    self.root.bell()
                    if self.chain_transcribe_after_edit and self.last_edit_output and self.last_edit_output.exists():
                        self.chain_transcribe_after_edit = False
                        self._send_output_to_transcribe()
                        self.root.after(150, self._start_transcribe_job)
                else:
                    self.chain_transcribe_after_edit = False
                    self.status_var.set(f"MP3 편집 실패 (코드 {done_rc}) — 위 로그를 확인해주세요.")
            elif finished_kind == "silence":
                if done_rc == 0:
                    self.status_var.set("무음 경계 분석 완료! 위 로그의 타임스탬프를 구간 입력칸에 활용하세요.")
                else:
                    self.status_var.set(f"무음 경계 분석 실패 (코드 {done_rc}) — 위 로그를 확인해주세요.")
            else:
                if done_rc == 0:
                    self.status_var.set("완료! 생성된 .json 파일을 ShadowBook 플레이어에서 열어보세요.")
                    self.root.bell()
                elif done_rc == 2:
                    self.status_var.set("부분 완료 / 일부 실패 — 위 요약 로그를 확인하세요. (재실행 시 이어하기 가능)")
                    self.root.bell()
                else:
                    self.status_var.set(f"종료됨 (코드 {done_rc}) — 위 로그를 확인해주세요.")

        self.root.after(100, self._poll_logs)

    def _on_close(self) -> None:
        if self.is_running:
            if not messagebox.askyesno("종료 확인", "현재 작업이 진행 중입니다. 중단하고 창을 닫을까요?"):
                return
            self.stop_requested = True
            proc = self.proc
            if proc and proc.poll() is None:
                self._kill_process_tree(proc)
        self._stop_preview()
        self._cleanup_temp_recipe()
        self.root.destroy()


def main() -> int:
    initial = sys.argv[1] if len(sys.argv) > 1 else ""
    root = tk.Tk()
    ShadowBookGUI(root, initial_target=initial)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
