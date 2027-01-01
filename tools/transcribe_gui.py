#!/usr/bin/env python3
"""
ShadowBook 오디오북 자막(.json) 미니 GUI 런처
- 표준 라이브러리 tkinter 기반 (추가 설치 없음)
- 기본 탐색 경로: .env의 SHADOWBOOK_AUDIO_DIR (미설정 시 사용자 홈 디렉터리)
- 실시간 로그 출력(상한 관리), 옵션 충돌 방지, 프로세스 트리 안전 종료 지원
"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

ROOT_DIR = Path(__file__).resolve().parent.parent
VENV_PYTHON = ROOT_DIR / "tools" / ".venv" / "Scripts" / "python.exe"
TRANSCRIBE_SCRIPT = ROOT_DIR / "tools" / "transcribe.py"
MAX_LOG_LINES = 3000


def _resolve_default_audio_dir() -> Path:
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
    return Path.home()


DEFAULT_AUDIO_DIR = _resolve_default_audio_dir()


class ShadowBookGUI:
    def __init__(self, root: tk.Tk, initial_target: str = "") -> None:
        self.root = root
        self.root.title("ShadowBook — 오디오북 자막(.json) 생성기")
        self.root.geometry("760x560")
        self.root.minsize(640, 460)
        self.root.configure(bg="#F2F2F7")

        self.proc: subprocess.Popen[str] | None = None
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.is_running = False
        self.stop_requested = False

        self.target_var = tk.StringVar(value=initial_target)
        self.ignore_txt_var = tk.BooleanVar(value=False)
        self.force_var = tk.BooleanVar(value=False)
        self.translate_only_var = tk.BooleanVar(value=False)
        self.no_translate_var = tk.BooleanVar(value=False)
        self.srt_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="대기 중 — 변환할 폴더나 오디오 파일을 선택하세요.")

        self._setup_style()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_logs()

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#F2F2F7")
        style.configure("Card.TFrame", background="#FFFFFF")
        style.configure("TLabel", background="#F2F2F7", foreground="#1C1C1E", font=("Malgun Gothic", 10))
        style.configure("Card.TLabel", background="#FFFFFF", foreground="#1C1C1E", font=("Malgun Gothic", 10))
        style.configure("Sub.TLabel", background="#F2F2F7", foreground="#636366", font=("Malgun Gothic", 9))
        style.configure("Title.TLabel", background="#F2F2F7", foreground="#1C1C1E", font=("Malgun Gothic", 14, "bold"))
        style.configure("Card.TCheckbutton", background="#FFFFFF", foreground="#1C1C1E", font=("Malgun Gothic", 9))

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=16)
        outer.pack(fill=tk.BOTH, expand=True)

        # 헤더
        header = ttk.Frame(outer)
        header.pack(fill=tk.X, pady=(0, 12))
        ttk.Label(header, text="ShadowBook 오디오북 자막 생성기", style="Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(header, text="RTX 3060 · WhisperX + Gemini 번역", style="Sub.TLabel").pack(side=tk.RIGHT, pady=(4, 0))

        # 대상 경로 선택 카드
        path_card = tk.Frame(outer, bg="#FFFFFF", bd=0, highlightthickness=1, highlightbackground="#E5E5EA", padx=14, pady=12)
        path_card.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(path_card, text="변환 대상 (폴더 또는 MP3 / JSON 파일)", style="Card.TLabel").pack(anchor=tk.W, pady=(0, 6))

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

        self.folder_btn = tk.Button(
            path_row,
            text="폴더 선택",
            command=self._choose_folder,
            font=("Malgun Gothic", 9, "bold"),
            bg="#E8F2FF",
            fg="#007AFF",
            activebackground="#D6E8FF",
            activeforeground="#0055D4",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            cursor="hand2",
        )
        self.folder_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.file_btn = tk.Button(
            path_row,
            text="파일 선택",
            command=self._choose_file,
            font=("Malgun Gothic", 9, "bold"),
            bg="#EFEFF4",
            fg="#1C1C1E",
            activebackground="#E5E5EA",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            cursor="hand2",
        )
        self.file_btn.pack(side=tk.LEFT)

        # 옵션 체크박스 카드
        opt_card = tk.Frame(outer, bg="#FFFFFF", bd=0, highlightthickness=1, highlightbackground="#E5E5EA", padx=14, pady=10)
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

        # 실행/중지 버튼 행
        action_row = ttk.Frame(outer)
        action_row.pack(fill=tk.X, pady=(0, 10))

        self.start_btn = tk.Button(
            action_row,
            text="▶  변환 시작",
            command=self._start_job,
            font=("Malgun Gothic", 10, "bold"),
            bg="#007AFF",
            fg="#FFFFFF",
            activebackground="#0066D6",
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            padx=20,
            pady=8,
            cursor="hand2",
        )
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.stop_btn = tk.Button(
            action_row,
            text="■  중지",
            command=self._stop_job,
            font=("Malgun Gothic", 10, "bold"),
            bg="#FFE5E5",
            fg="#FF3B30",
            activebackground="#FFD1D1",
            activeforeground="#D70015",
            relief=tk.FLAT,
            padx=14,
            pady=8,
            state=tk.DISABLED,
            cursor="hand2",
        )
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 10))

        self.clear_btn = tk.Button(
            action_row,
            text="로그 지우기",
            command=self._clear_log,
            font=("Malgun Gothic", 9),
            bg="#E5E5EA",
            fg="#3A3A3C",
            relief=tk.FLAT,
            padx=10,
            pady=8,
            cursor="hand2",
        )
        self.clear_btn.pack(side=tk.RIGHT)

        # 실시간 로그창
        log_card = tk.Frame(outer, bg="#1C1C1E", bd=0, highlightthickness=1, highlightbackground="#D1D1D6")
        log_card.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        self.log_box = scrolledtext.ScrolledText(
            log_card,
            font=("Consolas", 10),
            bg="#1C1C1E",
            fg="#F2F2F7",
            insertbackground="#FFFFFF",
            relief=tk.FLAT,
            padx=10,
            pady=10,
            wrap=tk.WORD,
            state=tk.DISABLED,
        )
        self.log_box.pack(fill=tk.BOTH, expand=True)

        # 하단 상태바
        ttk.Label(outer, textvariable=self.status_var, style="Sub.TLabel").pack(anchor=tk.W)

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

    def _append_log(self, text: str) -> None:
        if not text:
            return
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.insert(tk.END, text)
        # 장시간 대량 변환 시 메모리·UI 프리징 방지를 위해 최근 MAX_LOG_LINES줄만 유지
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

    def _set_running_ui(self, running: bool) -> None:
        self.is_running = running
        self.start_btn.configure(state=tk.DISABLED if running else tk.NORMAL)
        self.stop_btn.configure(state=tk.NORMAL if running else tk.DISABLED)
        self.folder_btn.configure(state=tk.DISABLED if running else tk.NORMAL)
        self.file_btn.configure(state=tk.DISABLED if running else tk.NORMAL)

    def _kill_process_tree(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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

    def _start_job(self) -> None:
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

        self.stop_requested = False
        self._set_running_ui(True)
        self.status_var.set("변환 진행 중... (GPU 및 Gemini 번역 실행)")
        self._append_log(f"\n{'=' * 60}\n[실행] {target}\n{'=' * 60}\n")

        thread = threading.Thread(target=self._run_worker, args=(cmd,), daemon=True)
        thread.start()

    def _run_worker(self, cmd: list[str]) -> None:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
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
                creationflags=creationflags,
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

    def _stop_job(self) -> None:
        self.stop_requested = True
        proc = self.proc
        if proc and proc.poll() is None:
            self.status_var.set("중지 요청 중... (프로세스 종료 확인 중)")
            self.log_queue.put("\n[중지 요청] 실행 중인 프로세스 트리를 종료합니다...\n")
            threading.Thread(target=self._kill_process_tree, args=(proc,), daemon=True).start()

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
                chunks.append(msg)
        except queue.Empty:
            pass

        if chunks:
            self._append_log("".join(chunks))

        if done_rc is not None:
            self._set_running_ui(False)
            if self.stop_requested:
                self.status_var.set("작업이 사용자 요청으로 중단되었습니다. (진행된 체크포인트는 저장됨)")
            elif done_rc == 0:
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
            if not messagebox.askyesno("종료 확인", "현재 변환이 진행 중입니다. 중단하고 창을 닫을까요?"):
                return
            self.stop_requested = True
            proc = self.proc
            if proc and proc.poll() is None:
                self._kill_process_tree(proc)
        self.root.destroy()


def main() -> int:
    initial = sys.argv[1] if len(sys.argv) > 1 else ""
    root = tk.Tk()
    ShadowBookGUI(root, initial_target=initial)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
