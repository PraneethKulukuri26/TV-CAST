"""Tkinter Remote Control GUI for Laptop-to-TV Cast (track inspector + TV controller)."""

from __future__ import annotations

import os
from pathlib import Path
import queue
import shutil
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

import cast as core


BG = "#12161f"
CARD_BG = "#1b2130"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
SUCCESS = "#22c55e"
WARN = "#f59e0b"
DANGER = "#ef4444"
FG = "#e5e7eb"
MUTED = "#9ca3af"
BORDER = "#2a3347"


def normalize_source_input(raw: str) -> tuple[str, bool]:
    """Normalize a file path or URL (strips quotes, converts file:/// URLs to local paths)."""
    text = raw.strip()
    if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")):
        text = text[1:-1].strip()
    if not text:
        return "", False
    parsed = urlparse(text)
    scheme = parsed.scheme.lower()
    if scheme == "file":
        local = url2pathname(unquote(parsed.path))
        if parsed.netloc:
            local = f"\\\\{parsed.netloc}{local}"
        return local, False
    if scheme in ("http", "https", "rtsp", "rtmp"):
        return text, True
    return text, False


class CastRemoteGUI:
    """GUI for inspecting video/audio/subtitle tracks and remote-controlling Cast playback."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Laptop-to-TV Cast Controller")
        self.root.geometry("900x800")
        self.root.minsize(780, 720)
        self.root.configure(bg=BG)

        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.log = core.VerboseLogger(verbose=False, sink=self._on_log_message)

        # Runtime state
        self.temp_dir = Path(tempfile.mkdtemp(prefix="cast_gui_"))
        self.extra_temp_files: list[Path] = []
        self.media_info: core.MediaInfo | None = None
        self.source_is_remote: bool = False
        self.source_str: str = ""
        self.compat_report: core.CompatibilityReport | None = None

        self.discovered_devices: list[Any] = []
        self.browser: Any = None
        self.active_cast: Any = None
        self.media_server: core.MediaServer | None = None
        self.sub_manager: core.SubtitleManager | None = None
        self.audio_manager: core.AudioManager | None = None
        self.session: core.PlaybackSession | None = None
        self.tracker: core.CastEventTracker | None = None

        self._user_dragging_slider = False
        self._suppress_track_callbacks = False
        self._audio_swap_in_flight = False
        self._cast_generation = 0
        self._closing = False

        # Tk variables
        self.source_var = tk.StringVar()
        self.tv_choice_var = tk.StringVar()
        self.manual_ip_var = tk.StringVar()
        self.port_var = tk.StringVar(value=str(core.DEFAULT_HTTP_PORT))
        self.verbose_var = tk.BooleanVar(value=False)

        self.video_fmt_var = tk.StringVar(value="No video loaded")
        self.compat_var = tk.StringVar(value="Load a video file or URL to inspect its format & tracks.")
        self.audio_count_var = tk.StringVar(value="Audio Languages: -")
        self.sub_count_var = tk.StringVar(value="Subtitles: -")

        self.audio_choice_var = tk.StringVar()
        self.sub_choice_var = tk.StringVar()
        self.sub_delay_var = tk.StringVar(value="0.0s")
        self.remux_status_var = tk.StringVar(value="")

        self.state_var = tk.StringVar(value="IDLE")
        self.time_var = tk.StringVar(value="00:00 / 00:00")
        self.seek_entry_var = tk.StringVar()
        self.seek_slider_var = tk.DoubleVar(value=0.0)
        self.volume_var = tk.DoubleVar(value=50.0)
        self.muted_var = tk.BooleanVar(value=False)

        self._configure_styles()
        self._build_ui()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(150, self._poll_ui_queue)
        self.root.after(500, self._poll_playback_state)

        # Auto-discover TVs on startup
        self.discover_tvs()

    def _configure_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=CARD_BG)
        style.configure("TLabel", background=CARD_BG, foreground=FG, font=("Segoe UI", 10))
        style.configure("Header.TLabel", background=BG, foreground=FG, font=("Segoe UI", 13, "bold"))
        style.configure("CardTitle.TLabel", background=CARD_BG, foreground="#93c5fd", font=("Segoe UI", 10, "bold"))
        style.configure("Muted.TLabel", background=CARD_BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure(
            "TCheckbutton",
            background=CARD_BG,
            foreground=FG,
            indicatorbackground="#0f131c",
            indicatorforeground=FG,
            font=("Segoe UI", 9),
        )
        style.map(
            "TCheckbutton",
            background=[("active", CARD_BG), ("selected", CARD_BG)],
            foreground=[("active", FG), ("disabled", MUTED)],
            indicatorbackground=[("selected", ACCENT), ("active", "#1e293b")],
            indicatorforeground=[("selected", "#ffffff")],
        )
        style.configure(
            "Dark.TCombobox",
            fieldbackground="#0f131c",
            background="#252e42",
            foreground=FG,
            arrowcolor=FG,
            bordercolor=BORDER,
            darkcolor=BORDER,
            lightcolor=BORDER,
            selectbackground="#0f131c",
            selectforeground=FG,
            insertcolor=FG,
            padding=(8, 5),
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", "#0f131c"), ("focus", "#0f131c"), ("disabled", "#161b26")],
            foreground=[("readonly", FG), ("focus", FG), ("disabled", MUTED)],
            background=[("active", "#334155"), ("pressed", "#334155"), ("readonly", "#252e42")],
            arrowcolor=[("readonly", FG), ("active", "#ffffff"), ("disabled", MUTED)],
            selectbackground=[("readonly", "#0f131c"), ("focus", "#0f131c")],
            selectforeground=[("readonly", FG), ("focus", FG)],
            bordercolor=[("focus", ACCENT), ("!focus", BORDER)],
        )
        # Ensure dropdown popdown Listbox matches the dark theme with crisp contrast
        self.root.option_add("*TCombobox*Listbox.background", "#0f131c")
        self.root.option_add("*TCombobox*Listbox.foreground", FG)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 10))
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor="#0f131c",
            background=ACCENT,
            bordercolor=BORDER,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
        )

    def _make_button(
        self,
        parent: tk.Misc,
        text: str,
        command: Any,
        bg: str = "#252e42",
        fg: str = FG,
        width: int | None = None,
    ) -> tk.Button:
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=ACCENT_HOVER,
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=12,
            pady=6,
            cursor="hand2",
            font=("Segoe UI", 9, "bold"),
        )
        if width is not None:
            btn.configure(width=width)
        return btn

    def _build_ui(self) -> None:
        outer = tk.Frame(self.root, bg=BG, padx=14, pady=12)
        outer.pack(fill="both", expand=True)

        # Title row
        top_row = tk.Frame(outer, bg=BG)
        top_row.pack(fill="x", pady=(0, 8))
        ttk.Label(top_row, text="Laptop-to-TV Cast Controller", style="Header.TLabel").pack(side="left")
        ttk.Label(
            top_row,
            text="(Remote Controller Only — Video plays on TV)",
            background=BG,
            foreground=MUTED,
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(10, 0), pady=(3, 0))

        # 1. Video Source Card
        src_card = tk.Frame(outer, bg=CARD_BG, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        src_card.pack(fill="x", pady=(0, 8))
        ttk.Label(src_card, text="1. Video File or URL", style="CardTitle.TLabel").pack(anchor="w")

        src_row = tk.Frame(src_card, bg=CARD_BG)
        src_row.pack(fill="x", pady=(6, 4))
        src_entry = tk.Entry(
            src_row,
            textvariable=self.source_var,
            bg="#0f131c",
            fg=FG,
            insertbackground=FG,
            relief="flat",
            font=("Segoe UI", 10),
        )
        src_entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))
        src_entry.bind("<Return>", lambda _e: self.inspect_source())

        self._make_button(src_row, "Browse File...", self.browse_file).pack(side="left", padx=(0, 6))
        self._make_button(src_row, "Detect Format & Tracks", self.inspect_source, bg=ACCENT, fg="#ffffff").pack(side="left")

        ttk.Label(src_card, textvariable=self.video_fmt_var).pack(anchor="w", pady=(4, 2))
        self.compat_label = tk.Label(
            src_card,
            textvariable=self.compat_var,
            bg=CARD_BG,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=820,
        )
        self.compat_label.pack(fill="x")

        # 2. TV Device & Cast Card
        tv_card = tk.Frame(outer, bg=CARD_BG, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        tv_card.pack(fill="x", pady=(0, 8))
        ttk.Label(tv_card, text="2. Target TV (Chromecast / Google TV)", style="CardTitle.TLabel").pack(anchor="w")

        tv_row = tk.Frame(tv_card, bg=CARD_BG)
        tv_row.pack(fill="x", pady=(6, 0))
        self.tv_combo = ttk.Combobox(
            tv_row, textvariable=self.tv_choice_var, state="readonly", width=36,
            style="Dark.TCombobox", font=("Segoe UI", 9),
        )
        self.tv_combo.pack(side="left", fill="x", expand=True, padx=(0, 8))

        ttk.Label(tv_row, text="or IP:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        ip_entry = tk.Entry(
            tv_row,
            textvariable=self.manual_ip_var,
            bg="#0f131c",
            fg=FG,
            insertbackground=FG,
            relief="flat",
            width=15,
            font=("Segoe UI", 9),
        )
        ip_entry.pack(side="left", ipady=4, padx=(0, 6))

        ttk.Label(tv_row, text="Port:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        port_entry = tk.Entry(
            tv_row,
            textvariable=self.port_var,
            bg="#0f131c",
            fg=FG,
            insertbackground=FG,
            relief="flat",
            width=6,
            font=("Segoe UI", 9),
        )
        port_entry.pack(side="left", ipady=4, padx=(0, 8))

        self._make_button(tv_row, "Discover TVs", self.discover_tvs).pack(side="left", padx=(0, 6))
        self.cast_btn = self._make_button(tv_row, "Cast to TV", self.start_cast, bg=SUCCESS, fg="#0b130e")
        self.cast_btn.pack(side="left", padx=(0, 6))
        self.stop_btn = self._make_button(tv_row, "Stop", self.stop_cast, bg=DANGER, fg="#ffffff")
        self.stop_btn.pack(side="left")

        # 3. Audio Languages & Subtitles Card
        trk_card = tk.Frame(outer, bg=CARD_BG, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        trk_card.pack(fill="x", pady=(0, 8))
        ttk.Label(trk_card, text="3. Detected Audio Languages & Subtitles", style="CardTitle.TLabel").pack(anchor="w")

        grid = tk.Frame(trk_card, bg=CARD_BG)
        grid.pack(fill="x", pady=(6, 0))
        grid.columnconfigure(1, weight=1)

        # Audio row
        ttk.Label(grid, textvariable=self.audio_count_var, width=28).grid(row=0, column=0, sticky="w", pady=4)
        self.audio_combo = ttk.Combobox(
            grid, textvariable=self.audio_choice_var, state="readonly",
            style="Dark.TCombobox", font=("Segoe UI", 9),
        )
        self.audio_combo.grid(row=0, column=1, sticky="ew", padx=(8, 8), pady=4)
        self.audio_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_audio_selected())
        self._make_button(grid, "Apply Audio", self.on_audio_selected).grid(row=0, column=2, pady=4)

        # Subtitle row
        ttk.Label(grid, textvariable=self.sub_count_var, width=28).grid(row=1, column=0, sticky="w", pady=4)
        self.sub_combo = ttk.Combobox(
            grid, textvariable=self.sub_choice_var, state="readonly",
            style="Dark.TCombobox", font=("Segoe UI", 9),
        )
        self.sub_combo.grid(row=1, column=1, sticky="ew", padx=(8, 8), pady=4)
        self.sub_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_subtitle_selected())

        delay_frame = tk.Frame(grid, bg=CARD_BG)
        delay_frame.grid(row=1, column=2, sticky="e", pady=4)
        self._make_button(delay_frame, "-0.5s", lambda: self.shift_sub_delay(-0.5)).pack(side="left", padx=(0, 3))
        tk.Label(
            delay_frame,
            textvariable=self.sub_delay_var,
            bg="#0f131c",
            fg=FG,
            width=6,
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left", ipady=5, padx=2)
        self._make_button(delay_frame, "+0.5s", lambda: self.shift_sub_delay(0.5)).pack(side="left", padx=(3, 0))

        # Audio remux progress row
        prog_row = tk.Frame(trk_card, bg=CARD_BG)
        prog_row.pack(fill="x", pady=(6, 0))
        self.remux_progress = ttk.Progressbar(prog_row, mode="determinate", maximum=100)
        self.remux_progress.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Label(prog_row, textvariable=self.remux_status_var, style="Muted.TLabel", width=34).pack(side="right")

        # 4. Playback Remote Controls Card
        ctrl_card = tk.Frame(outer, bg=CARD_BG, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        ctrl_card.pack(fill="x", pady=(0, 8))

        ctrl_hdr = tk.Frame(ctrl_card, bg=CARD_BG)
        ctrl_hdr.pack(fill="x")
        ttk.Label(ctrl_hdr, text="4. TV Playback Controls", style="CardTitle.TLabel").pack(side="left")
        self.state_badge = tk.Label(
            ctrl_hdr,
            textvariable=self.state_var,
            bg="#252e42",
            fg=FG,
            font=("Segoe UI", 9, "bold"),
            padx=8,
            pady=2,
        )
        self.state_badge.pack(side="left", padx=(10, 0))
        ttk.Label(ctrl_hdr, textvariable=self.time_var, font=("Consolas", 10, "bold")).pack(side="right")

        # Timeline seek slider
        self.seek_scale = tk.Scale(
            ctrl_card,
            from_=0,
            to=100,
            orient="horizontal",
            variable=self.seek_slider_var,
            showvalue=False,
            bg=CARD_BG,
            fg=FG,
            troughcolor="#0f131c",
            highlightthickness=0,
            activebackground=ACCENT,
            sliderrelief="flat",
        )
        self.seek_scale.pack(fill="x", pady=(8, 6))
        self.seek_scale.bind("<ButtonPress-1>", self._on_slider_press)
        self.seek_scale.bind("<ButtonRelease-1>", self._on_slider_release)

        # Transport & skip buttons
        btn_row = tk.Frame(ctrl_card, bg=CARD_BG)
        btn_row.pack(fill="x", pady=(2, 4))

        left_btns = tk.Frame(btn_row, bg=CARD_BG)
        left_btns.pack(side="left")
        self._make_button(left_btns, "-30s", lambda: self.seek_relative(-30)).pack(side="left", padx=(0, 4))
        self._make_button(left_btns, "-5s", lambda: self.seek_relative(-5)).pack(side="left", padx=(0, 4))
        self.play_pause_btn = self._make_button(
            left_btns, "Play / Pause", self.toggle_play_pause, bg=ACCENT, fg="#ffffff", width=13
        )
        self.play_pause_btn.pack(side="left", padx=(0, 4))
        self._make_button(left_btns, "+5s", lambda: self.seek_relative(5)).pack(side="left", padx=(0, 4))
        self._make_button(left_btns, "+30s", lambda: self.seek_relative(30)).pack(side="left", padx=(0, 12))

        # Exact timestamp seek
        ttk.Label(left_btns, text="Jump:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        jump_entry = tk.Entry(
            left_btns,
            textvariable=self.seek_entry_var,
            bg="#0f131c",
            fg=FG,
            insertbackground=FG,
            relief="flat",
            width=9,
            font=("Segoe UI", 9),
        )
        jump_entry.pack(side="left", ipady=4, padx=(0, 4))
        jump_entry.bind("<Return>", lambda _e: self.seek_exact())
        self._make_button(left_btns, "Go", self.seek_exact).pack(side="left")

        # Volume right side
        vol_frame = tk.Frame(btn_row, bg=CARD_BG)
        vol_frame.pack(side="right")
        ttk.Label(vol_frame, text="Vol:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        self.vol_scale = tk.Scale(
            vol_frame,
            from_=0,
            to=100,
            orient="horizontal",
            variable=self.volume_var,
            showvalue=False,
            length=100,
            bg=CARD_BG,
            troughcolor="#0f131c",
            highlightthickness=0,
            command=self._on_volume_change,
        )
        self.vol_scale.pack(side="left", padx=(0, 4))
        self.mute_btn = self._make_button(vol_frame, "Mute", self.toggle_mute)
        self.mute_btn.pack(side="left")

        # 5. Activity Log Card
        log_card = tk.Frame(outer, bg=CARD_BG, padx=12, pady=8, highlightbackground=BORDER, highlightthickness=1)
        log_card.pack(fill="both", expand=True)
        log_hdr = tk.Frame(log_card, bg=CARD_BG)
        log_hdr.pack(fill="x")
        ttk.Label(log_hdr, text="Status & Diagnostic Log", style="CardTitle.TLabel").pack(side="left")
        ttk.Checkbutton(
            log_hdr,
            text="Verbose logging",
            variable=self.verbose_var,
            command=self._toggle_verbose,
        ).pack(side="right")

        self.log_box = scrolledtext.ScrolledText(
            log_card,
            height=7,
            bg="#0f131c",
            fg="#cbd5e1",
            insertbackground=FG,
            relief="flat",
            font=("Consolas", 9),
            state="disabled",
        )
        self.log_box.pack(fill="both", expand=True, pady=(6, 0))

    # ------------------------------------------------------------------
    # Thread-safe UI queue & logging
    # ------------------------------------------------------------------

    def _on_log_message(self, msg: str) -> None:
        self._ui_queue.put(("log", msg.strip("\n")))

    def _append_log(self, msg: str) -> None:
        if not msg:
            return
        self.log_box.configure(state="normal")
        self.log_box.insert("end", msg + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _toggle_verbose(self) -> None:
        self.log.verbose = bool(self.verbose_var.get())

    def _poll_ui_queue(self) -> None:
        if self._closing:
            return
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(str(payload))
            elif kind == "inspect_done":
                self._apply_inspected_media(payload)
            elif kind == "inspect_err":
                messagebox.showerror("Inspection Failed", str(payload))
                self.compat_var.set(f"Inspection error: {payload}")
            elif kind == "discover_done":
                self._apply_discovered_devices(payload)
            elif kind == "cast_ready":
                self._append_log("Playback started on TV! Use the GUI buttons to control.")
            elif kind == "cast_failed":
                messagebox.showerror("Cast Failed", str(payload))
            elif kind == "remux_progress":
                pct, label = payload
                self.remux_progress["value"] = pct
                self.remux_status_var.set(f"Preparing {label}: {pct}%")
            elif kind == "remux_done":
                self.remux_progress["value"] = 100
                self.remux_status_var.set(f"Active audio: {payload}")
            elif kind == "sub_delay":
                self.sub_delay_var.set(f"{payload:+.1f}s")
        self.root.after(120, self._poll_ui_queue)

    def _poll_playback_state(self) -> None:
        if self._closing:
            return
        if self.session is not None:
            if (
                not self._audio_swap_in_flight
                and self.audio_manager is not None
                and not self.audio_manager.ready_queue.empty()
            ):
                self._audio_swap_in_flight = True
                sess = self.session

                def swap_worker() -> None:
                    try:
                        sess.poll_pending_audio_swap()
                        if sess.active_audio:
                            self._ui_queue.put(("remux_done", sess.active_audio.label))
                    finally:
                        self._audio_swap_in_flight = False

                threading.Thread(target=swap_worker, daemon=True).start()
            self.session.check_subtitle_fetch_diagnostic()
            pos, dur, state = core.get_position_and_duration(
                self.session.mc,
                self.media_info.duration if self.media_info else None,
            )
            self.state_var.set(state)
            self.time_var.set(f"{core.format_seconds(pos)} / {core.format_seconds(dur)}")
            if dur and dur > 0 and not self._user_dragging_slider:
                self.seek_scale.configure(to=dur)
                self.seek_slider_var.set(pos)
            # Keep track dropdown labels synced with actual active tracks
            if (
                self.session.active_audio
                and self.audio_manager is not None
                and not self.audio_manager.busy
                and not self._audio_swap_in_flight
            ):
                self.remux_status_var.set(f"Playing: {self.session.active_audio.label}")
        self.root.after(500, self._poll_playback_state)

    # ------------------------------------------------------------------
    # Source inspection (local file or URL) — does NOT play locally
    # ------------------------------------------------------------------

    def browse_file(self) -> None:
        path = filedialog.askopenfilename(
            title="Select a video file",
            filetypes=[
                ("Video files", "*.mp4 *.mkv *.m4v *.webm *.mov *.avi *.ts"),
                ("All files", "*.*"),
            ],
        )
        if path:
            self.source_var.set(path)
            self.inspect_source()

    def inspect_source(self) -> None:
        normalized, is_remote = normalize_source_input(self.source_var.get())
        if not normalized:
            messagebox.showwarning("No Video Source", "Paste a video file path or URL, or click Browse File.")
            return
        if not is_remote and not Path(normalized).is_file():
            messagebox.showerror("File Not Found", f"Video file not found:\n{normalized}")
            return

        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin:
            messagebox.showerror(
                "ffprobe Missing",
                "ffprobe (FFmpeg) is not installed on PATH.\nInstall with: winget install Gyan.FFmpeg",
            )
            return

        self.source_str = normalized
        self.source_is_remote = is_remote
        self.video_fmt_var.set("Inspecting video format, audio languages, and subtitles...")
        self.compat_var.set("")

        def worker() -> None:
            try:
                target: Path | str = normalized if is_remote else Path(normalized).resolve()
                info = core.inspect_media(target, ffprobe_bin, self.log)
                report = core.assess_compatibility(info)
                self._ui_queue.put(("inspect_done", (info, report)))
            except Exception as err:
                self._ui_queue.put(("inspect_err", str(err)))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_inspected_media(self, payload: tuple[core.MediaInfo, core.CompatibilityReport]) -> None:
        info, report = payload
        self.media_info = info
        self.compat_report = report

        res_str = f"{info.width}x{info.height}" if info.width and info.height else "?"
        self.video_fmt_var.set(
            f"Format: .{info.container_ext or '?'} ({info.format_name})  |  "
            f"Video: {info.video_codec or 'none'} ({info.pix_fmt or '?'}, {res_str})  |  "
            f"Duration: {core.format_seconds(info.duration)}"
        )

        if report.is_safe:
            self.compat_label.configure(fg=SUCCESS)
            self.compat_var.set("Playable directly on TV (safe container & codecs).")
        else:
            self.compat_label.configure(fg=WARN)
            self.compat_var.set("Risks: " + " | ".join(report.risks))

        # Populate Audio Languages dropdown + count
        a_tracks = info.audio_tracks
        self.audio_count_var.set(f"Audio Languages ({len(a_tracks)} found):")
        self._suppress_track_callbacks = True
        try:
            if a_tracks:
                a_items = [core._format_audio_entry(a) for a in a_tracks]
                self.audio_combo["values"] = a_items
                default_a = core.resolve_initial_audio(info, None)
                def_idx = next(
                    (i for i, a in enumerate(a_tracks) if default_a and a.num == default_a.num),
                    0,
                )
                self.audio_combo.current(def_idx)
            else:
                self.audio_combo["values"] = ["(No audio tracks)"]
                self.audio_combo.current(0)

            # Populate Subtitles dropdown + count
            s_tracks = info.subtitle_tracks
            self.sub_count_var.set(f"Subtitles ({len(s_tracks)} found):")
            s_items = ["0) Off"] + [core._format_sub_entry(s) for s in s_tracks]
            self.sub_combo["values"] = s_items
            default_a = core.resolve_initial_audio(info, None)
            default_s = core.resolve_initial_subtitle(info, None, default_a)
            if default_s:
                s_idx = next(
                    (i + 1 for i, s in enumerate(s_tracks) if s.track_id == default_s.track_id),
                    0,
                )
                self.sub_combo.current(s_idx)
            else:
                self.sub_combo.current(0)
        finally:
            self._suppress_track_callbacks = False

        self._append_log(
            f"Inspected {info.path.name}: {len(a_tracks)} audio track(s), {len(info.subtitle_tracks)} subtitle track(s)."
        )

    # ------------------------------------------------------------------
    # TV discovery & Cast lifecycle
    # ------------------------------------------------------------------

    def discover_tvs(self) -> None:
        self._append_log("Discovering Chromecast / Google TV devices...")

        def worker() -> None:
            try:
                old_browser = self.browser
                devices, browser = core.discover_cast_devices(None, 6.0, self.log)
                if old_browser is not None:
                    try:
                        old_browser.stop_discovery()
                    except Exception:
                        pass
                self.browser = browser
                self._ui_queue.put(("discover_done", devices))
            except Exception as err:
                self._ui_queue.put(("log", f"Discovery error: {err}"))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_discovered_devices(self, devices: list[Any]) -> None:
        self.discovered_devices = devices
        if not devices:
            self.tv_combo["values"] = ["(No TVs found — enter IP manually)"]
            self.tv_combo.current(0)
            self._append_log("No Cast devices found via mDNS. You can enter TV IP manually.")
            return
        labels = [
            f"{d.cast_info.friendly_name or '<unnamed>'} ({d.cast_info.host})"
            for d in devices
        ]
        self.tv_combo["values"] = labels
        self.tv_combo.current(0)
        self._append_log(f"Found {len(devices)} Cast device(s): {', '.join(labels)}")

    def _stop_active_session(self) -> None:
        self._cast_generation += 1
        if self.audio_manager is not None:
            self.audio_manager.cancel()
            self.audio_manager = None
        if self.active_cast is not None:
            try:
                mc = self.active_cast.media_controller
                sid = getattr(getattr(mc, "status", None), "media_session_id", None)
                if sid is not None:
                    mc.stop()
            except Exception:
                pass
            try:
                self.active_cast.disconnect(timeout=3)
            except Exception:
                pass
            self.active_cast = None
        if self.media_server is not None:
            try:
                self.media_server.stop()
            except Exception:
                pass
            self.media_server = None
        self.session = None
        self.sub_manager = None

    def _get_selected_audio(self) -> core.AudioTrack | None:
        if not self.media_info or not self.media_info.audio_tracks:
            return None
        idx = self.audio_combo.current()
        if 0 <= idx < len(self.media_info.audio_tracks):
            return self.media_info.audio_tracks[idx]
        return self.media_info.audio_tracks[0]

    def _get_selected_subtitle(self) -> core.SubtitleTrack | None:
        if not self.media_info or not self.media_info.subtitle_tracks:
            return None
        idx = self.sub_combo.current()
        if idx <= 0:
            return None
        sub_idx = idx - 1
        if 0 <= sub_idx < len(self.media_info.subtitle_tracks):
            return self.media_info.subtitle_tracks[sub_idx]
        return None

    def _gui_confirm_audio_transcode(self, target: core.AudioTrack) -> bool:
        return messagebox.askyesno(
            "Audio Codec Compatibility",
            f"Audio track '{target.label}' uses {target.codec.upper()}, which some TVs don't decode.\n\n"
            "Transcode just this audio track to AAC (-c:a aac -ac 2)?\n"
            "(Choose No to copy the original audio stream as-is.)",
        )

    def _gui_confirm_image_burn(self, track: core.SubtitleTrack) -> bool:
        est_min = max(1, int(((self.media_info.duration if self.media_info else 600) or 600) / 60 * 0.6))
        return messagebox.askyesno(
            "Image Subtitle Burn-In",
            f"Subtitle '{track.label}' is image-based ({track.codec}) and cannot be shown as a live text track.\n\n"
            f"Burn it into the video via full H.264 re-encode? (Rough estimate: ~{est_min}+ min)",
        )

    def start_cast(self) -> None:
        if self.media_info is None:
            self.inspect_source()
            if self.media_info is None:
                return

        manual_ip = self.manual_ip_var.get().strip()
        selected_cast = None
        if not manual_ip:
            idx = self.tv_combo.current()
            if 0 <= idx < len(self.discovered_devices):
                selected_cast = self.discovered_devices[idx]
            else:
                messagebox.showwarning("No TV Selected", "Click 'Discover TVs' or enter your TV's IP address.")
                return

        info = self.media_info
        chosen_audio = self._get_selected_audio()
        chosen_sub = self._get_selected_subtitle()
        ffmpeg_bin = shutil.which("ffmpeg")

        should_burn_image_sub = False
        burn_sub_ordinal: int | None = None
        if not self.source_is_remote and chosen_sub and chosen_sub.is_image:
            if self._gui_confirm_image_burn(chosen_sub) and ffmpeg_bin:
                should_burn_image_sub = True
                burn_sub_ordinal = chosen_sub.sub_ordinal
            chosen_sub = None

        should_transcode_initial_audio = False
        if (
            not self.source_is_remote
            and not should_burn_image_sub
            and chosen_audio is not None
            and len(info.audio_tracks) > 1
            and chosen_audio.codec.lower() not in core.SAFE_AUDIO_CODECS
        ):
            should_transcode_initial_audio = self._gui_confirm_audio_transcode(chosen_audio)

        raw_port = self.port_var.get().strip()
        try:
            requested_port = int(raw_port) if raw_port else core.DEFAULT_HTTP_PORT
            if not (1024 <= requested_port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showwarning("Invalid Port", "Enter a TCP port between 1024 and 65535 (e.g. 8765).")
            return

        self._stop_active_session()
        gen = self._cast_generation
        self._append_log(f"Starting HTTP server (port {requested_port}) & connecting to TV...")

        def worker() -> None:
            srv: core.MediaServer | None = None
            try:
                if self._closing or gen != self._cast_generation:
                    return
                burned_subs = False
                served_path = info.path
                if should_burn_image_sub and ffmpeg_bin and burn_sub_ordinal is not None:
                    self._ui_queue.put(("log", "Burning in image subtitle & transcoding (this may take a while)..."))
                    served_path = core._run_ffmpeg_conversion(
                        ffmpeg_bin,
                        info.path,
                        remux_only=False,
                        copy_video_transcode_audio=False,
                        audio_ordinal=(chosen_audio.audio_ordinal if chosen_audio else 0),
                        burn_sub_ordinal=burn_sub_ordinal,
                    )
                    self.extra_temp_files.append(served_path)
                    burned_subs = True
                if self._closing or gen != self._cast_generation:
                    return
                if manual_ip:
                    devices, _ = core.discover_cast_devices(manual_ip, 5.0, self.log)
                    cast_obj = devices[0]
                else:
                    cast_obj = selected_cast

                sub_mgr = core.SubtitleManager(
                    info.path,
                    [] if self.source_is_remote else info.subtitle_tracks,
                    self.temp_dir,
                    ffmpeg_bin,
                    self.log,
                )
                audio_mgr = core.AudioManager(
                    info.path,
                    info,
                    self.temp_dir,
                    ffmpeg_bin,
                    self.log,
                )
                if self._closing or gen != self._cast_generation:
                    return
                self.active_cast = cast_obj
                self.sub_manager = sub_mgr
                self.audio_manager = audio_mgr
                tv_ip = cast_obj.cast_info.host
                laptop_ip = core.get_local_ip_for_target(tv_ip)

                if not burned_subs and not self.source_is_remote:
                    sub_mgr.convert_all_sync(max_wait=15.0)
                if self._closing or gen != self._cast_generation:
                    return

                def on_prog(pct: int, label: str) -> None:
                    self._ui_queue.put(("remux_progress", (pct, label)))

                actual_served = served_path
                if (
                    not self.source_is_remote
                    and not burned_subs
                    and chosen_audio is not None
                    and actual_served == info.path
                    and len(info.audio_tracks) > 1
                ):
                    self._ui_queue.put(("remux_progress", (0, chosen_audio.label)))
                    actual_served = audio_mgr.build_variant_sync(
                        chosen_audio,
                        transcode_to_aac=should_transcode_initial_audio,
                        progress_callback=on_prog,
                    )
                    if self._closing or gen != self._cast_generation:
                        return
                    var_start = audio_mgr._verify_variant_with_ffprobe(
                        actual_served, chosen_audio, should_transcode_initial_audio
                    )
                    if abs(info.start_time - var_start) > 0.05:
                        sub_mgr.set_timestamp_compensation(var_start - info.start_time)

                if self._closing or gen != self._cast_generation:
                    return
                srv = core.MediaServer(actual_served, requested_port, self.log, subtitle_manager=sub_mgr)
                srv.start()
                port = srv.port
                if self._closing or gen != self._cast_generation:
                    srv.stop()
                    return

                cast_obj.wait(timeout=10)
                if self._closing or gen != self._cast_generation:
                    srv.stop()
                    return
                tracker = core.CastEventTracker(self.log)
                cast_obj.register_status_listener(tracker)
                cast_obj.register_connection_listener(tracker)
                cast_obj.register_launch_error_listener(tracker)
                mc = cast_obj.media_controller
                mc.register_status_listener(tracker)

                self.media_server = srv
                self.tracker = tracker

                session = core.PlaybackSession(
                    mc=mc,
                    media_server=srv,
                    tracker=tracker,
                    info=info,
                    sub_manager=sub_mgr,
                    audio_manager=audio_mgr,
                    laptop_ip=laptop_ip,
                    port=port,
                    video_title=info.path.stem,
                    active_audio=chosen_audio,
                    active_sub=chosen_sub,
                    burned_subs=burned_subs,
                    log=self.log,
                    sub_mode="auto",
                    temp_dir=self.temp_dir,
                    remote_url=(self.source_str if self.source_is_remote else None),
                    confirm_audio_transcode=self._gui_confirm_audio_transcode,
                    confirm_image_burn=self._gui_confirm_image_burn,
                    audio_progress_callback=on_prog,
                )
                if chosen_audio is not None:
                    session.audio_transcode_prefs[chosen_audio.audio_ordinal] = should_transcode_initial_audio
                self.session = session

                ok = session.load_video(actual_served, chosen_audio, current_time=None, wait_timeout=25.0)
                if not ok:
                    if srv is not None:
                        try:
                            srv.stop()
                        except Exception:
                            pass
                        if self.media_server is srv:
                            self.media_server = None
                    if self._closing or gen != self._cast_generation:
                        return
                    if not self.source_is_remote and not srv.first_request_event.is_set():
                        msg = (
                            f"TV never requested the video URL on port {port}.\n"
                            "This points to a Windows Firewall or network isolation problem."
                        )
                    else:
                        msg = f"Playback failed on TV ({tracker.last_error or 'unsupported format/codec'})."
                    self._ui_queue.put(("cast_failed", msg))
                    return

                self._ui_queue.put(("cast_ready", None))
            except Exception as err:
                if srv is not None:
                    try:
                        srv.stop()
                    except Exception:
                        pass
                    if self.media_server is srv:
                        self.media_server = None
                if not self._closing and gen == self._cast_generation:
                    self._ui_queue.put(("cast_failed", str(err)))

        threading.Thread(target=worker, daemon=True).start()

    def stop_cast(self) -> None:
        self._stop_active_session()
        self.state_var.set("IDLE")
        self.time_var.set("00:00 / 00:00")
        self.seek_slider_var.set(0.0)
        self._append_log("Stopped playback on TV.")

    # ------------------------------------------------------------------
    # Live GUI Controls (Audio, Subtitles, Pause, ±5s, ±30s, Seek, Vol)
    # ------------------------------------------------------------------

    def on_audio_selected(self) -> None:
        if self._suppress_track_callbacks or self.session is None:
            return
        if self.source_is_remote:
            self._append_log("Audio track remuxing requires a local video file.")
            return
        target = self._get_selected_audio()
        if target is None:
            return
        sess = self.session
        if sess.active_audio and target.audio_ordinal == sess.active_audio.audio_ordinal:
            return
        if self._audio_swap_in_flight or (self.audio_manager is not None and self.audio_manager.busy):
            self._append_log("Audio switch already in progress; please wait.")
            return

        transcode_aac = sess.audio_transcode_prefs.get(target.audio_ordinal)
        if transcode_aac is None:
            transcode_aac = False
            if target.codec.lower() not in core.SAFE_AUDIO_CODECS:
                transcode_aac = self._gui_confirm_audio_transcode(target)
            sess.audio_transcode_prefs[target.audio_ordinal] = transcode_aac

        key = self.audio_manager.cache_key(target, transcode_aac) if self.audio_manager is not None else None
        if self.audio_manager is not None and key is not None and key in self.audio_manager.cache and self.audio_manager.cache[key].exists():
            self._audio_swap_in_flight = True
            self.remux_progress["value"] = 100
            self.remux_status_var.set(f"Switching (cached) to {target.label}...")

            def cached_worker() -> None:
                try:
                    sess.request_audio_switch(target)
                    self._ui_queue.put(("remux_done", target.label))
                finally:
                    self._audio_swap_in_flight = False

            threading.Thread(target=cached_worker, daemon=True).start()
            return

        self.remux_progress["value"] = 0
        self.remux_status_var.set(f"Preparing {target.label}: 0%")
        if self.audio_manager is not None:
            self.audio_manager.start_prepare_async(
                target,
                transcode_to_aac=transcode_aac,
                progress_callback=sess.audio_progress_callback,
            )

    def on_subtitle_selected(self) -> None:
        if self._suppress_track_callbacks or self.session is None:
            return
        if self.source_is_remote:
            self._append_log("Subtitle extraction requires a local video file.")
            return
        target = self._get_selected_subtitle()
        sess = self.session
        threading.Thread(target=sess.activate_subtitle, args=(target,), daemon=True).start()

    def shift_sub_delay(self, delta: float) -> None:
        if self.session is None:
            return
        sess = self.session
        sub_mgr = self.sub_manager

        def worker() -> None:
            sess.apply_subtitle_delay(delta)
            if sub_mgr is not None:
                self._ui_queue.put(("sub_delay", sub_mgr.get_delay()))

        threading.Thread(target=worker, daemon=True).start()

    def toggle_play_pause(self) -> None:
        if self.session is None:
            return
        _, _, state = core.get_position_and_duration(
            self.session.mc, self.media_info.duration if self.media_info else None
        )
        if state == "PAUSED":
            self.session.mc.play()
        else:
            self.session.mc.pause()
        self.session.mc.update_status()

    def seek_relative(self, delta_sec: float) -> None:
        if self.session is None:
            return
        pos, dur, _ = core.get_position_and_duration(
            self.session.mc, self.media_info.duration if self.media_info else None
        )
        target = max(0.0, pos + delta_sec)
        if dur is not None:
            target = min(dur, target)
        self.session.mc.seek(target)
        self._append_log(f"Seek {delta_sec:+.0f}s -> {core.format_seconds(target)}")

    def seek_exact(self) -> None:
        if self.session is None:
            return
        target = core.parse_seek_arg(self.seek_entry_var.get())
        if target is None:
            messagebox.showwarning("Invalid Time", "Enter seconds (e.g. 120) or MM:SS (e.g. 02:30).")
            return
        if self.media_info and self.media_info.duration is not None:
            target = min(self.media_info.duration, target)
        self.session.mc.seek(target)
        self._append_log(f"Seek -> {core.format_seconds(target)}")

    def _on_slider_press(self, _event: tk.Event) -> None:
        self._user_dragging_slider = True

    def _on_slider_release(self, _event: tk.Event) -> None:
        self._user_dragging_slider = False
        if self.session is None:
            return
        target = float(self.seek_slider_var.get())
        self.session.mc.seek(target)
        self._append_log(f"Seek -> {core.format_seconds(target)}")

    def _on_volume_change(self, val: str) -> None:
        if self.active_cast is None:
            return
        try:
            level = max(0.0, min(1.0, float(val) / 100.0))
            self.active_cast.set_volume(level)
        except Exception:
            pass

    def toggle_mute(self) -> None:
        if self.active_cast is None:
            return
        new_muted = not bool(self.muted_var.get())
        self.muted_var.set(new_muted)
        self.mute_btn.configure(text=("Unmute" if new_muted else "Mute"))
        try:
            self.active_cast.set_volume_muted(new_muted)
        except Exception:
            pass

    def on_close(self) -> None:
        self._closing = True
        self._stop_active_session()
        if self.browser is not None:
            try:
                self.browser.stop_discovery()
            except Exception:
                pass
        for tf in self.extra_temp_files:
            if tf.exists():
                tf.unlink(missing_ok=True)
        shutil.rmtree(self.temp_dir, ignore_errors=True)
        self.root.destroy()


def main() -> int:
    root = tk.Tk()
    CastRemoteGUI(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
