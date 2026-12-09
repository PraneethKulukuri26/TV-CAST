"""Tkinter Remote Control GUI view bound to CastController."""

from __future__ import annotations

import base64
import io
import queue
import shutil
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any

import segno

from tvcast.config import (
    DEFAULT_HTTP_PORT,
    DEFAULT_MAX_BITRATE_MBPS,
    QUALITY_PRESETS,
    SAFE_AUDIO_CODECS,
    SAFE_PIX_FMTS,
    SAFE_VIDEO_CODECS,
)
from tvcast.gui.controller import CastController, CastStartRequest, PromptRequest
from tvcast.gui.theme import (
    BG,
    BORDER,
    CARD_BG,
    DANGER,
    FG,
    MUTED,
    SUCCESS,
    WARN,
    ACCENT,
    configure_styles,
    make_button,
)
from tvcast.logging_utils import format_seconds, parse_seek_arg
from tvcast.media.ffmpeg import detect_best_h264_encoder, estimate_encode_minutes
from tvcast.media.probe import (
    assess_compatibility,
    format_audio_entry,
    format_sub_entry,
    resolve_initial_audio,
    resolve_initial_subtitle,
)
from tvcast.models import CompatibilityReport, MediaInfo


def build_qr_png_bytes(url: str, scale: int = 6) -> bytes:
    """Render a QR code PNG byte buffer in pure Python using segno (zero Pillow)."""
    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=scale, border=2, dark="#000000", light="#ffffff")
    return buf.getvalue()


def build_qr_photoimage(url: str, scale: int = 6) -> tk.PhotoImage:
    """Build a Tk PhotoImage QR code directly from PNG bytes (Tk 8.6+)."""
    b64 = base64.b64encode(build_qr_png_bytes(url, scale=scale)).decode("ascii")
    return tk.PhotoImage(data=b64)


class CastRemoteGUI:
    """Tkinter remote controller UI delegating background/Cast operations to CastController."""

    def __init__(self, root: tk.Tk, controller: CastController | None = None) -> None:
        self.root = root
        self.root.title("Laptop-to-TV Cast Controller")
        self.root.geometry("940x830")
        self.root.minsize(800, 740)
        self.root.configure(bg=BG)

        self.ctrl = controller or CastController()
        self._user_dragging_slider = False
        self._seek_preview_sec: float | None = None
        self._seek_debounce_id: str | None = None
        self._suppress_track_callbacks = False
        self._suppress_volume_callbacks = False
        self._vol_after_id: str | None = None
        self._delay_after_id: str | None = None
        self._pending_delay_delta: float = 0.0
        self._closing = False
        self._current_duration: float | None = None
        self._qr_window: tk.Toplevel | None = None

        # Tk variables
        self.source_var = tk.StringVar()
        self.tv_choice_var = tk.StringVar()
        self.manual_ip_var = tk.StringVar()
        self._auto_filled_manual_ip = False
        self._suppress_manual_ip_trace = False
        self.manual_ip_var.trace_add("write", self._on_manual_ip_edited)
        self.port_var = tk.StringVar(value=str(DEFAULT_HTTP_PORT))
        self.container_var = tk.StringVar(value="auto")
        self.stream_mode_var = tk.StringVar(value="file")
        self.quality_var = tk.StringVar(value="Balanced (4M)")
        self.direct_stream_var = tk.BooleanVar(value=False)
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

        configure_styles(self.root)
        self._build_ui()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(120, self._poll_ui_queue)
        self.root.after(500, self._poll_playback_state)

        self.ctrl.run_startup_network_check(DEFAULT_HTTP_PORT)
        self._append_log(f"Local diagnostic log: {self.ctrl.log_file_path}")
        self.discover_tvs()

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

        make_button(src_row, "Browse File...", self.browse_file).pack(side="left", padx=(0, 6))
        make_button(src_row, "Detect Format & Tracks", self.inspect_source, bg=ACCENT, fg="#ffffff").pack(side="left")

        self.video_fmt_label = tk.Label(
            src_card,
            textvariable=self.video_fmt_var,
            bg=CARD_BG,
            fg=FG,
            font=("Segoe UI", 10),
            anchor="w",
            justify="left",
            wraplength=880,
        )
        self.video_fmt_label.pack(fill="x", pady=(4, 2))
        self.compat_label = tk.Label(
            src_card,
            textvariable=self.compat_var,
            bg=CARD_BG,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=880,
        )
        self.compat_label.pack(fill="x")

        # 2. TV Device & Cast Card
        tv_card = tk.Frame(outer, bg=CARD_BG, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        tv_card.pack(fill="x", pady=(0, 8))
        ttk.Label(tv_card, text="2. Target TV (Chromecast / Google TV)", style="CardTitle.TLabel").pack(anchor="w")

        tv_row = tk.Frame(tv_card, bg=CARD_BG)
        tv_row.pack(fill="x", pady=(6, 0))
        self.tv_combo = ttk.Combobox(
            tv_row, textvariable=self.tv_choice_var, state="readonly", width=34,
            style="Dark.TCombobox", font=("Segoe UI", 9),
        )
        self.tv_combo.bind("<<ComboboxSelected>>", self._on_tv_combo_selected)
        self.tv_combo.pack(side="left", fill="x", expand=True, padx=(0, 8))

        ttk.Label(tv_row, text="or IP:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        tk.Entry(
            tv_row,
            textvariable=self.manual_ip_var,
            bg="#0f131c",
            fg=FG,
            insertbackground=FG,
            relief="flat",
            width=15,
            font=("Segoe UI", 9),
        ).pack(side="left", ipady=4, padx=(0, 6))

        ttk.Label(tv_row, text="Port:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        tk.Entry(
            tv_row,
            textvariable=self.port_var,
            bg="#0f131c",
            fg=FG,
            insertbackground=FG,
            relief="flat",
            width=6,
            font=("Segoe UI", 9),
        ).pack(side="left", ipady=4, padx=(0, 8))

        make_button(tv_row, "Discover TVs", self.discover_tvs).pack(side="left", padx=(0, 6))
        self.cast_btn = make_button(tv_row, "Cast to TV", self.start_cast, bg=SUCCESS, fg="#0b130e")
        self.cast_btn.pack(side="left", padx=(0, 6))
        self.stop_btn = make_button(tv_row, "Stop", self.stop_cast, bg=DANGER, fg="#ffffff")
        self.stop_btn.pack(side="left")

        # Streaming options row (container, delivery mode, fast-start pass-through)
        opts_row = tk.Frame(tv_card, bg=CARD_BG)
        opts_row.pack(fill="x", pady=(8, 0))
        ttk.Label(opts_row, text="Container:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        ttk.Combobox(
            opts_row,
            textvariable=self.container_var,
            values=["auto", "mp4", "mkv"],
            state="readonly",
            width=7,
            style="Dark.TCombobox",
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(0, 14))

        ttk.Label(opts_row, text="Stream Mode:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        ttk.Combobox(
            opts_row,
            textvariable=self.stream_mode_var,
            values=["file", "hls"],
            state="readonly",
            width=6,
            style="Dark.TCombobox",
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(0, 14))

        ttk.Label(opts_row, text="Quality:", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        ttk.Combobox(
            opts_row,
            textvariable=self.quality_var,
            values=list(QUALITY_PRESETS.keys()),
            state="readonly",
            width=15,
            style="Dark.TCombobox",
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(0, 14))

        ttk.Checkbutton(
            opts_row,
            text="Fast Start (skip remux on safe default audio)",
            variable=self.direct_stream_var,
        ).pack(side="left")

        # 3. Audio Languages & Subtitles Card
        trk_card = tk.Frame(outer, bg=CARD_BG, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        trk_card.pack(fill="x", pady=(0, 8))
        ttk.Label(trk_card, text="3. Detected Audio Languages & Subtitles", style="CardTitle.TLabel").pack(anchor="w")

        grid = tk.Frame(trk_card, bg=CARD_BG)
        grid.pack(fill="x", pady=(6, 0))
        grid.columnconfigure(1, weight=1)

        ttk.Label(grid, textvariable=self.audio_count_var, width=28).grid(row=0, column=0, sticky="w", pady=4)
        self.audio_combo = ttk.Combobox(
            grid, textvariable=self.audio_choice_var, state="readonly",
            style="Dark.TCombobox", font=("Segoe UI", 9),
        )
        self.audio_combo.grid(row=0, column=1, sticky="ew", padx=(8, 8), pady=4)
        self.audio_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_audio_selected())
        make_button(grid, "Apply Audio", self.on_audio_selected).grid(row=0, column=2, pady=4)

        ttk.Label(grid, textvariable=self.sub_count_var, width=28).grid(row=1, column=0, sticky="w", pady=4)
        self.sub_combo = ttk.Combobox(
            grid, textvariable=self.sub_choice_var, state="readonly",
            style="Dark.TCombobox", font=("Segoe UI", 9),
        )
        self.sub_combo.grid(row=1, column=1, sticky="ew", padx=(8, 8), pady=4)
        self.sub_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_subtitle_selected())

        delay_frame = tk.Frame(grid, bg=CARD_BG)
        delay_frame.grid(row=1, column=2, sticky="e", pady=4)
        self.sub_minus_btn = make_button(delay_frame, "-0.5s", lambda: self.shift_sub_delay(-0.5))
        self.sub_minus_btn.pack(side="left", padx=(0, 3))
        tk.Label(
            delay_frame,
            textvariable=self.sub_delay_var,
            bg="#0f131c",
            fg=FG,
            width=6,
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left", ipady=5, padx=2)
        self.sub_plus_btn = make_button(delay_frame, "+0.5s", lambda: self.shift_sub_delay(0.5))
        self.sub_plus_btn.pack(side="left", padx=(3, 0))

        prog_row = tk.Frame(trk_card, bg=CARD_BG)
        prog_row.pack(fill="x", pady=(6, 0))
        self.remux_progress = ttk.Progressbar(prog_row, mode="determinate", maximum=100)
        self.remux_progress.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Label(prog_row, textvariable=self.remux_status_var, style="Muted.TLabel", width=36).pack(side="right")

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
        make_button(ctrl_hdr, "Phone Remote (QR)", self.open_phone_remote_qr).pack(side="right", padx=(0, 12))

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
            command=self._on_slider_motion,
        )
        self.seek_scale.pack(fill="x", pady=(8, 6))
        self.seek_scale.bind("<ButtonPress-1>", self._on_slider_press)
        self.seek_scale.bind("<ButtonRelease-1>", self._on_slider_release)

        btn_row = tk.Frame(ctrl_card, bg=CARD_BG)
        btn_row.pack(fill="x", pady=(2, 4))

        left_btns = tk.Frame(btn_row, bg=CARD_BG)
        left_btns.pack(side="left")
        make_button(left_btns, "-30s", lambda: self.seek_relative(-30)).pack(side="left", padx=(0, 4))
        make_button(left_btns, "-5s", lambda: self.seek_relative(-5)).pack(side="left", padx=(0, 4))
        self.play_pause_btn = make_button(
            left_btns, "Play / Pause", self.ctrl.toggle_play_pause, bg=ACCENT, fg="#ffffff", width=13
        )
        self.play_pause_btn.pack(side="left", padx=(0, 4))
        make_button(left_btns, "+5s", lambda: self.seek_relative(5)).pack(side="left", padx=(0, 4))
        make_button(left_btns, "+30s", lambda: self.seek_relative(30)).pack(side="left", padx=(0, 12))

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
        make_button(left_btns, "Go", self.seek_exact).pack(side="left")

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
        self.mute_btn = make_button(vol_frame, "Mute", self.toggle_mute)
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
    # UI Queue & Periodic State Polling
    # ------------------------------------------------------------------

    def _append_log(self, msg: str) -> None:
        if not msg:
            return
        self.log_box.configure(state="normal")
        self.log_box.insert("end", msg + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _toggle_verbose(self) -> None:
        self.ctrl.set_verbose(bool(self.verbose_var.get()))

    def _poll_ui_queue(self) -> None:
        if self._closing:
            return
        while True:
            try:
                kind, payload = self.ctrl.ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(str(payload))
            elif kind == "warn":
                messagebox.showwarning(payload[0], payload[1])
            elif kind == "error":
                messagebox.showerror(payload[0], payload[1])
            elif kind == "prompt_request":
                req: PromptRequest = payload
                req.accepted = messagebox.askyesno(req.title, req.message)
                req.result_event.set()
            elif kind == "inspect_done":
                self._apply_inspected_media(payload)
            elif kind == "chain_cast":
                fn = payload
                fn(self.ctrl.media_info, self.ctrl.compat_report)
            elif kind == "inspect_err":
                messagebox.showerror("Inspection Failed", str(payload))
                self.compat_var.set(f"Inspection error: {payload}")
            elif kind == "discover_done":
                self._apply_discovered_devices(payload)
            elif kind == "cast_ready":
                vol, muted = payload
                if vol is not None:
                    self._suppress_volume_callbacks = True
                    try:
                        self.volume_var.set(round(float(vol) * 100.0))
                    finally:
                        self._suppress_volume_callbacks = False
                if muted is not None:
                    self.muted_var.set(bool(muted))
                    self.mute_btn.configure(text=("Unmute" if muted else "Mute"))
                self._append_log("Playback started on TV! Use the GUI buttons to control.")
                if self.ctrl.session and self.ctrl.session.active_audio:
                    self.remux_status_var.set(f"Playing: {self.ctrl.session.active_audio.label}")
            elif kind == "cast_failed":
                self._cancel_seek_preview()
                self.state_var.set("ERROR")
                self.remux_progress["value"] = 0
                self.remux_status_var.set("")
                messagebox.showerror("Cast Failed", str(payload))
            elif kind == "cast_dropped":
                reason, last_pos = payload
                self._cancel_seek_preview()
                self.state_var.set("DROPPED")
                self.state_badge.configure(bg="#5a2e0d", fg=WARN)
                self.remux_progress["value"] = 0
                self.remux_status_var.set(f"Dropped at {format_seconds(last_pos)} — press Cast to TV")
                self._append_log(f"[WARN] {reason} Last position: {format_seconds(last_pos)}.")
            elif kind == "session_ended":
                self._cancel_seek_preview()
                self.state_var.set("IDLE")
                self.time_var.set("00:00 / 00:00")
                self.seek_slider_var.set(0.0)
                self._current_duration = None
                self.remux_progress["value"] = 0
                self.remux_status_var.set("")
                self._append_log("Playback finished on TV.")
            elif kind == "remux_progress":
                pct, label = payload
                self.remux_progress["value"] = pct
                self.remux_status_var.set(f"Preparing {label}: {pct}%")
            elif kind == "remux_done":
                self.remux_progress["value"] = 100
                self.remux_status_var.set(f"Active audio: {payload}")
            elif kind == "remux_err":
                active_audio, err = payload
                self.remux_progress["value"] = 0
                self.remux_status_var.set("Audio switch failed")
                self._sync_audio_combo_to(active_audio)
                self._append_log(f"Audio switch failed: {err}")
            elif kind == "sub_delay":
                self.sub_delay_var.set(f"{payload:+.1f}s")
            elif kind == "sub_revert":
                self._sync_sub_combo_to(payload)
            elif kind == "audio_sync":
                self._sync_audio_combo_to(payload)
            elif kind == "sub_sync":
                self._sync_sub_combo_to(payload)
            elif kind == "vol_sync":
                vol, muted = payload
                if vol is not None:
                    self._suppress_volume_callbacks = True
                    try:
                        self.volume_var.set(round(float(vol) * 100.0))
                    finally:
                        self._suppress_volume_callbacks = False
                if muted is not None:
                    self.muted_var.set(bool(muted))
                    self.mute_btn.configure(text=("Unmute" if muted else "Mute"))
            elif kind == "burned_subs_active":
                self._suppress_track_callbacks = True
                try:
                    self.sub_combo["values"] = ["(Burned into video)"]
                    self.sub_combo.current(0)
                    self.sub_combo.configure(state="disabled")
                    self.sub_minus_btn.configure(state="disabled")
                    self.sub_plus_btn.configure(state="disabled")
                finally:
                    self._suppress_track_callbacks = False
        self.root.after(120, self._poll_ui_queue)

    def _apply_playback_display(self, state: str, pos: float, dur: float | None) -> None:
        self._current_duration = dur
        self.state_var.set(state)
        if state == "SEEKING":
            self.state_badge.configure(bg="#1f4e79", fg="#ffffff")
        elif state == "PLAYING":
            self.state_badge.configure(bg="#1f3b2c", fg="#7ee787")
        elif state == "DROPPED":
            self.state_badge.configure(bg="#5a2e0d", fg=WARN)
        else:
            self.state_badge.configure(bg="#252e42", fg=FG)
        self.time_var.set(f"{format_seconds(pos)} / {format_seconds(dur)}")
        if dur and dur > 0:
            self.seek_scale.configure(state="normal", to=dur)
            if not self._user_dragging_slider:
                self.seek_slider_var.set(pos)
        else:
            self.seek_scale.configure(state="disabled")

    def _poll_playback_state(self) -> None:
        if self._closing:
            return
        state, pos, dur = self.ctrl.poll_playback()
        if not self._user_dragging_slider and self._seek_preview_sec is None:
            if not (self.ctrl.session is None and self.state_var.get() in ("DROPPED", "ERROR")):
                self._apply_playback_display(state, pos, dur)
        self.root.after(500, self._poll_playback_state)

    # ------------------------------------------------------------------
    # Source Inspection & Compatibility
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
        self.video_fmt_var.set("Inspecting video format, audio languages, and subtitles...")
        self.compat_var.set("")
        if not self.ctrl.inspect_source(self.source_var.get()):
            self.video_fmt_var.set("No video loaded")

    def _update_compat_banner(self, info: MediaInfo, selected_audio: Any) -> None:
        report = assess_compatibility(info, selected_audio)
        self.ctrl.compat_report = report
        if report.is_safe:
            self.compat_label.configure(fg=SUCCESS)
            self.compat_var.set("Playable directly on TV (safe container & codecs).")
        else:
            self.compat_label.configure(fg=WARN)
            self.compat_var.set("Risks: " + " | ".join(report.risks))

    def _apply_inspected_media(self, payload: tuple[MediaInfo, CompatibilityReport]) -> None:
        info, _report = payload
        res_str = f"{info.width}x{info.height}" if info.width and info.height else "?"
        self.video_fmt_var.set(
            f"Format: .{info.container_ext or '?'} ({info.format_name})  |  "
            f"Video: {info.video_codec or 'none'} ({info.pix_fmt or '?'}, {res_str})  |  "
            f"Duration: {format_seconds(info.duration)}"
        )

        a_tracks = info.audio_tracks
        self.audio_count_var.set(f"Audio Languages ({len(a_tracks)} found):")
        self._suppress_track_callbacks = True
        default_a = resolve_initial_audio(info, None)
        try:
            if a_tracks:
                self.audio_combo["values"] = [format_audio_entry(a) for a in a_tracks]
                def_idx = next(
                    (i for i, a in enumerate(a_tracks) if default_a and a.num == default_a.num),
                    0,
                )
                self.audio_combo.current(def_idx)
            else:
                self.audio_combo["values"] = ["(No audio tracks)"]
                self.audio_combo.current(0)

            if info.is_remote:
                self.sub_count_var.set("Subtitles (remote URL):")
                self.sub_combo["values"] = ["(Unavailable for remote URLs)"]
                self.sub_combo.current(0)
                self.sub_combo.configure(state="disabled")
                self.sub_minus_btn.configure(state="disabled")
                self.sub_plus_btn.configure(state="disabled")
            else:
                s_tracks = info.subtitle_tracks
                self.sub_count_var.set(f"Subtitles ({len(s_tracks)} found):")
                self.sub_combo["values"] = ["0) Off"] + [format_sub_entry(s) for s in s_tracks]
                self.sub_combo.configure(state="readonly")
                self.sub_minus_btn.configure(state="normal")
                self.sub_plus_btn.configure(state="normal")
                default_s = resolve_initial_subtitle(info, None, default_a)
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

        self._update_compat_banner(info, default_a)
        label = info.source_url or info.path.name or "source"
        self._append_log(
            f"Inspected {label}: {len(a_tracks)} audio track(s), {len(info.subtitle_tracks)} subtitle track(s)."
        )

    def _sync_audio_combo_to(self, audio: Any) -> None:
        info = self.ctrl.media_info
        if not info or not info.audio_tracks or audio is None:
            return
        idx = next((i for i, a in enumerate(info.audio_tracks) if a.audio_ordinal == audio.audio_ordinal), 0)
        self._suppress_track_callbacks = True
        try:
            self.audio_combo.current(idx)
        finally:
            self._suppress_track_callbacks = False

    def _sync_sub_combo_to(self, track_id: int | None) -> None:
        info = self.ctrl.media_info
        if not info or info.is_remote:
            return
        self._suppress_track_callbacks = True
        try:
            if track_id is None:
                self.sub_combo.current(0)
            else:
                idx = next(
                    (i + 1 for i, s in enumerate(info.subtitle_tracks) if s.track_id == track_id),
                    0,
                )
                self.sub_combo.current(idx)
        finally:
            self._suppress_track_callbacks = False

    # ------------------------------------------------------------------
    # TV Discovery, Casting & Track Selection
    # ------------------------------------------------------------------

    def _on_manual_ip_edited(self, *_args: Any) -> None:
        if not self._suppress_manual_ip_trace:
            self._auto_filled_manual_ip = False

    def _set_manual_ip_programmatic(self, value: str, *, auto_filled: bool) -> None:
        self._suppress_manual_ip_trace = True
        try:
            self.manual_ip_var.set(value)
            self._auto_filled_manual_ip = auto_filled
        finally:
            self._suppress_manual_ip_trace = False

    def _on_tv_combo_selected(self, _event: Any = None) -> None:
        # Choosing a discovered TV from the dropdown takes precedence over any stale/auto-filled IP
        if self.ctrl.discovered_devices and self.manual_ip_var.get().strip():
            self._set_manual_ip_programmatic("", auto_filled=False)
            self._append_log("Selected discovered TV from list; cleared manual IP field.")

    def discover_tvs(self) -> None:
        self.ctrl.discover_tvs()

    def _apply_discovered_devices(self, devices: list[Any]) -> None:
        if not devices:
            self.tv_combo["values"] = ["(No TVs found — enter IP manually)"]
            self.tv_combo.current(0)
            self._append_log("No Cast devices found on the network. Enter the TV IP manually or check Wi-Fi.")
            return
        labels = [d.display_label for d in devices]
        self.tv_combo["values"] = labels
        self.tv_combo.current(0)
        if self._auto_filled_manual_ip:
            self._set_manual_ip_programmatic("", auto_filled=False)
        elif self.manual_ip_var.get().strip():
            self._append_log(
                f"Note: manual IP '{self.manual_ip_var.get().strip()}' will override the dropdown unless cleared."
            )
        self._append_log(f"Found {len(devices)} Cast device(s): {', '.join(labels)}")

    def _get_selected_audio(self):
        info = self.ctrl.media_info
        if not info or not info.audio_tracks:
            return None
        idx = self.audio_combo.current()
        if 0 <= idx < len(info.audio_tracks):
            return info.audio_tracks[idx]
        return info.audio_tracks[0]

    def _get_selected_subtitle(self):
        info = self.ctrl.media_info
        if not info or info.is_remote or not info.subtitle_tracks:
            return None
        idx = self.sub_combo.current()
        if idx <= 0:
            return None
        sub_idx = idx - 1
        if 0 <= sub_idx < len(info.subtitle_tracks):
            return info.subtitle_tracks[sub_idx]
        return None

    def _prompt_incompatible_video(
        self,
        info: MediaInfo,
        report: CompatibilityReport,
        ffmpeg_bin: str,
        stream_mode: str,
        multi_audio: bool,
    ) -> tuple[str, str] | None:
        """Ask how to handle risky video codecs, returning (video_transcode_mode, stream_mode) or None."""
        enc = detect_best_h264_encoder(ffmpeg_bin, self.ctrl.log)
        est_min, est_max = estimate_encode_minutes(info.duration, enc)
        if stream_mode == "hls":
            if messagebox.askyesno(
                "Live HLS Transcode",
                "Risks detected:\n• " + "\n• ".join(report.risks)
                + f"\n\nTranscode to H.264 + AAC live via HLS ({enc}, starts in ~3s)?\n"
                "(Choose No to copy original video stream.)",
            ):
                return "full", "hls"
            return "as_is", "hls"

        no_label = (
            "Copy video stream (fast; works if your TV decodes HEVC natively)"
            if multi_audio
            else "Cast video as-is (fast; works if your TV decodes it natively)"
        )
        ans = messagebox.askyesnocancel(
            "Video Compatibility Warning",
            "Risks detected:\n• " + "\n• ".join(report.risks)
            + f"\n\nFull offline MP4 transcode ({enc}) will take ~{est_min}-{est_max} min before playback starts.\n\n"
            "• Yes = Switch to Live HLS Transcode (starts in ~3s)\n"
            f"• No  = {no_label}\n"
            "• Cancel = Abort cast",
        )
        if ans is None:
            return None
        if ans is True:
            self.stream_mode_var.set("hls")
            return "full", "hls"
        return "as_is", stream_mode

    def _prompt_pre_cast_options(self, info: MediaInfo, chosen_audio: Any, chosen_sub: Any) -> CastStartRequest | None:
        manual_ip = self.manual_ip_var.get().strip()
        raw_port = self.port_var.get().strip()
        try:
            requested_port = int(raw_port) if raw_port else DEFAULT_HTTP_PORT
            if not (1024 <= requested_port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showwarning("Invalid Port", "Enter a TCP port between 1024 and 65535 (e.g. 8765).")
            return None

        if manual_ip:
            from tvcast.models import CastDeviceInfo

            device = CastDeviceInfo(
                friendly_name="Manual IP",
                model_name="Manual IP",
                host=manual_ip,
                port=8009,
            )
        else:
            idx = self.tv_combo.current()
            if 0 <= idx < len(self.ctrl.discovered_devices):
                device = self.ctrl.discovered_devices[idx]
            else:
                messagebox.showwarning("No TV Selected", "Click 'Discover TVs' or enter your TV's IP address.")
                return None

        ffmpeg_bin = shutil.which("ffmpeg")
        burn_image_sub = False
        if not info.is_remote and chosen_sub and chosen_sub.is_image:
            enc = detect_best_h264_encoder(ffmpeg_bin, self.ctrl.log)
            est_min, est_max = estimate_encode_minutes(info.duration, enc)
            burn_image_sub = bool(
                ffmpeg_bin
                and messagebox.askyesno(
                    "Image Subtitle Burn-In",
                    f"Subtitle '{chosen_sub.label}' is image-based ({chosen_sub.codec}) and cannot be shown as a live text track.\n\n"
                    f"Burn it into the video via ffmpeg ({enc})? (Rough estimate: ~{est_min}-{est_max} min)",
                )
            )

        video_transcode_mode = "as_is"
        transcode_initial_audio = False
        stream_mode = self.stream_mode_var.get() or "file"
        report = assess_compatibility(info, chosen_audio)
        if not info.is_remote and not burn_image_sub and not report.is_safe and ffmpeg_bin:
            video_is_safe = bool(
                info.video_codec
                and info.video_codec.lower() in SAFE_VIDEO_CODECS
                and (not info.pix_fmt or info.pix_fmt.lower() in SAFE_PIX_FMTS)
            )
            multi_audio = len(info.audio_tracks) > 1
            if not multi_audio:
                if report.container_only_issue:
                    if messagebox.askyesno(
                        "Container Compatibility",
                        f"Container .{info.container_ext or '?'} may fail on Chromecast.\n\n"
                        "Remux to a temporary MP4 file (-c copy, fast & lossless)?",
                    ):
                        video_transcode_mode = "remux"
                elif video_is_safe:
                    if messagebox.askyesno(
                        "Audio Codec Compatibility",
                        f"Audio track uses {(chosen_audio.codec if chosen_audio else info.audio_codec or '?').upper()}.\n\n"
                        "Copy H.264 video and transcode audio to AAC?",
                    ):
                        video_transcode_mode = "copy_aac"
                else:
                    picked = self._prompt_incompatible_video(info, report, ffmpeg_bin, stream_mode, multi_audio=False)
                    if picked is None:
                        return None
                    video_transcode_mode, stream_mode = picked
            else:
                if not video_is_safe:
                    picked = self._prompt_incompatible_video(info, report, ffmpeg_bin, stream_mode, multi_audio=True)
                    if picked is None:
                        return None
                    video_transcode_mode, stream_mode = picked
                if (
                    video_transcode_mode == "as_is"
                    and chosen_audio is not None
                    and chosen_audio.codec.lower() not in SAFE_AUDIO_CODECS
                ):
                    transcode_initial_audio = messagebox.askyesno(
                        "Audio Codec Compatibility",
                        f"Audio track '{chosen_audio.label}' uses {chosen_audio.codec.upper()}, which some TVs don't decode.\n\n"
                        "Transcode just this audio track to AAC (-c:a aac -ac 2)?\n"
                        "(Choose No to copy the original audio stream as-is.)",
                    )

        return CastStartRequest(
            device=device,
            port=requested_port,
            audio=chosen_audio,
            subtitle=chosen_sub,
            container_pref=self.container_var.get() or "auto",
            stream_mode=stream_mode,
            direct_stream=bool(self.direct_stream_var.get()),
            burn_image_sub=burn_image_sub,
            transcode_initial_audio=transcode_initial_audio,
            video_transcode_mode=video_transcode_mode,
            max_bitrate_mbps=QUALITY_PRESETS.get(self.quality_var.get(), DEFAULT_MAX_BITRATE_MBPS),
        )

    def start_cast(self) -> None:
        raw_src = self.source_var.get()
        if self.ctrl.needs_inspection(raw_src):
            self.video_fmt_var.set("Inspecting video format, audio languages, and subtitles...")
            self.compat_var.set("")
            self.ctrl.inspect_source(
                raw_src,
                after_inspect=lambda _i, _r: self.start_cast(),
            )
            return

        info = self.ctrl.media_info
        if info is None:
            return
        chosen_audio = self._get_selected_audio()
        chosen_sub = self._get_selected_subtitle()
        req = self._prompt_pre_cast_options(info, chosen_audio, chosen_sub)
        if req is None:
            return
        self.remux_progress["value"] = 0
        self.remux_status_var.set("Starting...")
        self.state_var.set("PREPARING")
        self.ctrl.start_cast(req)

    def stop_cast(self) -> None:
        self._cancel_seek_preview()
        self.ctrl.stop_cast(disconnect_tv=True, blocking=False)
        self.state_var.set("IDLE")
        self.state_badge.configure(bg="#252e42", fg=FG)
        self.time_var.set("00:00 / 00:00")
        self.seek_slider_var.set(0.0)
        self._current_duration = None
        self.remux_progress["value"] = 0
        self.remux_status_var.set("")
        self._append_log("Stopped playback on TV.")

    def on_audio_selected(self) -> None:
        if self._suppress_track_callbacks:
            return
        info = self.ctrl.media_info
        target = self._get_selected_audio()
        if info is not None and target is not None:
            self._update_compat_banner(info, target)
        sess = self.ctrl.session
        if sess is None or target is None:
            return
        if self.ctrl.source_is_remote:
            self._append_log("Audio track switching requires a local video file.")
            return
        if sess.active_audio and target.audio_ordinal == sess.active_audio.audio_ordinal:
            return

        transcode_aac = sess.audio_transcode_prefs.get(target.audio_ordinal)
        if transcode_aac is None:
            transcode_aac = False
            if target.codec.lower() not in SAFE_AUDIO_CODECS:
                transcode_aac = messagebox.askyesno(
                    "Audio Codec Compatibility",
                    f"Audio track '{target.label}' uses {target.codec.upper()}, which some TVs don't decode.\n\n"
                    "Transcode just this audio track to AAC (-c:a aac -ac 2)?",
                )
        self.ctrl.select_audio(target, transcode_aac)

    def on_subtitle_selected(self) -> None:
        if self._suppress_track_callbacks or self.ctrl.session is None:
            return
        if self.ctrl.source_is_remote:
            self._append_log("Subtitle extraction requires a local video file.")
            return
        target = self._get_selected_subtitle()
        self.ctrl.select_subtitle(target)

    def shift_sub_delay(self, delta: float) -> None:
        if self.ctrl.session is None or self.ctrl.source_is_remote:
            return
        self._pending_delay_delta = round(self._pending_delay_delta + delta, 2)
        if self._delay_after_id is not None:
            self.root.after_cancel(self._delay_after_id)

        def flush_delay() -> None:
            self._delay_after_id = None
            total = self._pending_delay_delta
            self._pending_delay_delta = 0.0
            if abs(total) >= 1e-6:
                self.ctrl.shift_sub_delay(total)

        self._delay_after_id = self.root.after(250, flush_delay)

    def _cancel_seek_preview(self) -> None:
        if self._seek_debounce_id is not None:
            self.root.after_cancel(self._seek_debounce_id)
            self._seek_debounce_id = None
        self._seek_preview_sec = None
        self._user_dragging_slider = False

    def seek_relative(self, delta_sec: float) -> None:
        sess = self.ctrl.session
        if sess is None:
            return
        dur = self._current_duration or (self.ctrl.media_info.duration if self.ctrl.media_info else None)
        if self._seek_preview_sec is not None:
            anchor = self._seek_preview_sec
        else:
            pending = self.ctrl.get_pending_seek_target()
            anchor = pending if pending is not None else float(self.seek_slider_var.get())
        target = max(0.0, anchor + delta_sec)
        if dur and dur > 0:
            target = min(dur, target)
        self._seek_preview_sec = target
        self._apply_playback_display("SEEKING", target, dur)

        if self._seek_debounce_id is not None:
            self.root.after_cancel(self._seek_debounce_id)

        def flush_seek() -> None:
            self._seek_debounce_id = None
            t = self._seek_preview_sec
            self._seek_preview_sec = None
            if t is not None and self.ctrl.session is not None:
                self.ctrl.seek_to(t)
                state, pos, d = self.ctrl.poll_playback()
                self._apply_playback_display(state, pos, d)

        self._seek_debounce_id = self.root.after(180, flush_seek)

    def seek_exact(self) -> None:
        if self.ctrl.session is None:
            return
        target = parse_seek_arg(self.seek_entry_var.get())
        if target is None:
            messagebox.showwarning("Invalid Time", "Enter seconds (e.g. 120) or MM:SS (e.g. 02:30).")
            return
        self._cancel_seek_preview()
        self.ctrl.seek_to(target)
        state, pos, dur = self.ctrl.poll_playback()
        self._apply_playback_display(state, pos, dur)

    def _on_slider_motion(self, val: str) -> None:
        if not self._user_dragging_slider:
            return
        try:
            pos = float(val)
        except ValueError:
            return
        self.time_var.set(f"{format_seconds(pos)} / {format_seconds(self._current_duration)}")

    def _on_slider_press(self, _event: tk.Event) -> None:
        self._cancel_seek_preview()
        self._user_dragging_slider = True

    def _on_slider_release(self, _event: tk.Event) -> None:
        self._user_dragging_slider = False
        if self.ctrl.session is None or not self._current_duration or self._current_duration <= 0:
            return
        target = float(self.seek_slider_var.get())
        self.ctrl.seek_to(target)
        state, pos, dur = self.ctrl.poll_playback()
        self._apply_playback_display(state, pos, dur)

    def _on_volume_change(self, val: str) -> None:
        if self._suppress_volume_callbacks or self.ctrl.active_cast is None:
            return
        if self._vol_after_id is not None:
            self.root.after_cancel(self._vol_after_id)
        self._vol_after_id = self.root.after(120, lambda v=val: self._flush_volume(v))

    def _flush_volume(self, val: str) -> None:
        self._vol_after_id = None
        try:
            self.ctrl.set_volume(float(val))
        except ValueError:
            pass

    def toggle_mute(self) -> None:
        if self.ctrl.active_cast is None:
            return
        new_muted = not bool(self.muted_var.get())
        self.muted_var.set(new_muted)
        self.mute_btn.configure(text=("Unmute" if new_muted else "Mute"))
        self.ctrl.set_muted(new_muted)

    def open_phone_remote_qr(self) -> None:
        """Show a scannable QR popup linking the phone browser to /remote?token=..."""
        raw_port = self.port_var.get().strip()
        try:
            requested_port = int(raw_port) if raw_port else DEFAULT_HTTP_PORT
            if not (1024 <= requested_port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showwarning("Invalid Port", "Enter a TCP port between 1024 and 65535 (e.g. 8765).")
            return

        try:
            url = self.ctrl.get_remote_url(requested_port)
            qr_img = build_qr_photoimage(url, scale=6)
        except Exception as err:
            self.ctrl.log.info(f"[Remote Error] {err}")
            self.ctrl.log.debug("REMOTE-ERR", repr(err))
            messagebox.showerror("Phone Remote Unavailable", f"Could not start Phone Remote:\n{err}")
            return

        self.ctrl.log.debug("REMOTE", f"Opened Phone Remote QR dialog ({url})")
        self._append_log(f"Phone Remote ready: {url}")

        if self._qr_window is not None and self._qr_window.winfo_exists():
            self._qr_window.destroy()

        win = tk.Toplevel(self.root)
        win.title("Phone Remote (QR)")
        win.configure(bg=BG)
        win.resizable(False, False)
        self._qr_window = win

        body = tk.Frame(win, bg=CARD_BG, padx=18, pady=16, highlightbackground=BORDER, highlightthickness=1)
        body.pack(padx=14, pady=14)

        ttk.Label(body, text="Scan with your phone camera", style="CardTitle.TLabel").pack(pady=(0, 8))
        ttk.Label(
            body,
            text="Connect your phone to the same Wi-Fi or Windows Hotspot.",
            style="Muted.TLabel",
        ).pack(pady=(0, 12))

        qr_lbl = tk.Label(body, image=qr_img, bg="#ffffff", padx=6, pady=6)
        qr_lbl.image = qr_img
        qr_lbl.pack(pady=(0, 12))

        url_var = tk.StringVar(value=url)
        url_entry = tk.Entry(
            body,
            textvariable=url_var,
            bg="#0f131c",
            fg=FG,
            relief="flat",
            width=46,
            font=("Consolas", 9),
            readonlybackground="#0f131c",
            state="readonly",
        )
        url_entry.pack(fill="x", ipady=5, pady=(0, 10))

        btn_row = tk.Frame(body, bg=CARD_BG)
        btn_row.pack(fill="x")

        def copy_url() -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            copy_btn.configure(text="Copied!")
            self.ctrl.log.debug("REMOTE", "Copied Phone Remote URL to clipboard.")

        copy_btn = make_button(btn_row, "Copy URL", copy_url, bg=ACCENT, fg="#ffffff")
        copy_btn.pack(side="left", fill="x", expand=True, padx=(0, 6))
        make_button(btn_row, "Close", win.destroy).pack(side="left", fill="x", expand=True)

    def on_close(self) -> None:
        self._closing = True
        if self._vol_after_id is not None:
            self.root.after_cancel(self._vol_after_id)
        if self._delay_after_id is not None:
            self.root.after_cancel(self._delay_after_id)
        self.ctrl.close()
        self.root.destroy()


def main() -> int:
    root = tk.Tk()
    CastRemoteGUI(root)
    root.mainloop()
    return 0
