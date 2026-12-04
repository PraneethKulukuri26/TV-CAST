"""Cancel-and-replace single-audio variant builder and verification cache."""

from __future__ import annotations

import json
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable

from tvcast.concurrency import CancellationToken, CancelledError, popen_subprocess, run_subprocess
from tvcast.config import DEFAULT_MAX_BITRATE_MBPS, SAFE_AUDIO_CODECS, SAFE_VIDEO_CODECS
from tvcast.logging_utils import VerboseLogger, languages_match
from tvcast.media.ffmpeg import detect_best_h264_encoder, encoder_args
from tvcast.models import AudioTrack, MediaInfo


class AudioManager:
    """Remuxes/caches normalized single-audio variants with latest-wins cancel-and-replace."""

    def __init__(
        self,
        src_path: Path,
        info: MediaInfo,
        temp_dir: Path,
        ffmpeg_bin: str | None,
        log: VerboseLogger,
        container_pref: str = "auto",
        force_video_transcode: bool = False,
        max_bitrate_mbps: float = DEFAULT_MAX_BITRATE_MBPS,
    ) -> None:
        self.src_path = src_path
        self.info = info
        self.temp_dir = temp_dir
        self.ffmpeg_bin = ffmpeg_bin
        self.log = log
        self.container_pref = container_pref
        self.force_video_transcode = force_video_transcode
        self.max_bitrate_mbps = max_bitrate_mbps

        self.cache: dict[tuple[int, str, str], Path] = {}
        self.variant_start_times: dict[Path, float] = {}
        self._lock = threading.Lock()
        self.busy = False
        self.progress_pct: int = 0
        self.progress_label: str = ""
        self._active_token: CancellationToken | None = None
        self._active_thread: threading.Thread | None = None
        self.ready_queue: queue.Queue[tuple[AudioTrack, Path, str, str] | tuple[None, str, str, str]] = queue.Queue()

    def resolve_container(self, target: AudioTrack, transcode_to_aac: bool) -> str:
        if self.container_pref in ("mp4", "mkv"):
            return self.container_pref
        vcodec = (self.info.video_codec or "").lower()
        acodec = target.codec.lower()
        video_mp4_ok = self.force_video_transcode or vcodec in SAFE_VIDEO_CODECS or vcodec in {"hevc", "h265"}
        audio_mp4_ok = transcode_to_aac or acodec in SAFE_AUDIO_CODECS
        if video_mp4_ok and audio_mp4_ok:
            return "mp4"
        return "mkv"

    def cache_key(self, target: AudioTrack, transcode_to_aac: bool) -> tuple[int, str, str]:
        mode = "aac" if transcode_to_aac else "copy"
        container = self.resolve_container(target, transcode_to_aac)
        return (target.audio_ordinal, mode, container)

    def cancel(self, wait_timeout: float = 2.0) -> None:
        with self._lock:
            tok = self._active_token
            th = self._active_thread
        if tok is not None:
            tok.cancel()
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=wait_timeout)

    def _verify_variant_with_ffprobe(
        self,
        out_path: Path,
        target: AudioTrack,
        transcode_to_aac: bool,
        token: CancellationToken | None = None,
    ) -> float:
        """Run ffprobe on variant, assert 1 audio stream with matching codec/lang, return start_time."""
        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin:
            return self.info.start_time
        res = run_subprocess(
            [
                ffprobe_bin, "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", str(out_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            token=token,
        )
        if res.returncode != 0 or not (res.stdout or "").strip():
            raise RuntimeError(f"ffprobe failed verifying variant {out_path}")
        data = json.loads(res.stdout)
        streams = data.get("streams", [])
        audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
        fmt_start = float(data.get("format", {}).get("start_time") or 0.0)
        self.log.debug(
            "VARIANT-PROBE",
            f"file={out_path.name} fmt={data.get('format', {}).get('format_name')} "
            f"start_time={fmt_start} audio_streams={[(s.get('index'), s.get('codec_name'), (s.get('tags') or {}).get('language')) for s in audio_streams]}",
        )
        if len(audio_streams) != 1:
            raise RuntimeError(
                f"Variant verification failed for {out_path.name}: expected 1 audio stream, found {len(audio_streams)}."
            )
        actual_codec = str(audio_streams[0].get("codec_name") or "").lower()
        expected_codec = "aac" if transcode_to_aac else target.codec.lower()
        if actual_codec != expected_codec:
            raise RuntimeError(
                f"Variant verification failed for {out_path.name}: expected audio codec '{expected_codec}', got '{actual_codec}'."
            )
        actual_lang = ((audio_streams[0].get("tags") or {}).get("language") or "").lower()
        expected_lang = (target.language or "").lower()
        if (
            expected_lang
            and expected_lang != "und"
            and actual_lang
            and actual_lang != "und"
            and not languages_match(actual_lang, expected_lang)
        ):
            raise RuntimeError(
                f"Variant verification failed for {out_path.name}: expected language '{expected_lang}', got '{actual_lang}'."
            )
        return fmt_start

    def get_variant_start_time(self, path: Path) -> float:
        return self.variant_start_times.get(path, self.info.start_time)

    def _remux_audio_variant(
        self,
        target: AudioTrack,
        transcode_to_aac: bool,
        progress_callback: Callable[[int, str], None] | None = None,
        token: CancellationToken | None = None,
    ) -> Path:
        """Build a normalized single-audio variant with real-time progress and cancellation."""
        if not self.ffmpeg_bin:
            raise RuntimeError("ffmpeg not found on PATH")
        if token is not None:
            token.raise_if_cancelled()

        mode = "aac" if transcode_to_aac else "copy"
        container = self.resolve_container(target, transcode_to_aac)
        key = (target.audio_ordinal, mode, container)
        if key in self.cache and self.cache[key].exists():
            return self.cache[key]

        out_path = self.temp_dir / f"variant_a{target.audio_ordinal}_{mode}.{container}"
        vcodec = (self.info.video_codec or "").lower()

        cmd = [
            self.ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(self.src_path),
            "-map", f"0:{self.info.video_stream_index}",
            "-map", f"0:a:{target.audio_ordinal}",
            "-sn",
        ]
        if self.force_video_transcode:
            enc = detect_best_h264_encoder(self.ffmpeg_bin, self.log)
            w, h = self.info.width, self.info.height
            if w is None or h is None or (w % 2 != 0) or (h % 2 != 0):
                cmd.extend(["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"])
            cmd.extend(encoder_args(enc, max_bitrate_mbps=self.max_bitrate_mbps))
        else:
            cmd.extend(["-c:v", "copy"])
            if container == "mp4" and vcodec in {"hevc", "h265"}:
                cmd.extend(["-tag:v", "hvc1"])

        if transcode_to_aac:
            cmd.extend(["-c:a", "aac", "-ac", "2", "-b:a", "192k"])
        else:
            cmd.extend(["-c:a", "copy"])
        if target.language and target.language.lower() != "und":
            cmd.extend(["-metadata:s:a:0", f"language={target.language}"])
        if container == "mp4":
            cmd.extend(["-movflags", "+faststart"])
        cmd.extend(["-progress", "pipe:1", "-nostats", str(out_path)])

        self.log.debug("AUDIO", f"Audio remux: {' '.join(cmd)}")
        proc = popen_subprocess(cmd, bufsize=0, token=token)
        stderr_chunks: list[bytes] = []

        def drain_stderr() -> None:
            if proc.stderr is None:
                return
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                stderr_chunks.append(chunk)

        err_thread = threading.Thread(target=drain_stderr, daemon=True)
        err_thread.start()

        total_us = int((self.info.duration or 0) * 1_000_000)
        last_pct = -10
        last_print = time.monotonic()
        self.progress_pct = 0
        self.progress_label = target.label

        try:
            if proc.stdout is not None:
                while True:
                    raw_line = proc.stdout.readline()
                    if not raw_line:
                        break
                    if token is not None and token.is_cancelled:
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line.startswith("out_time_us=") and total_us > 0:
                        try:
                            cur_us = int(line.split("=", 1)[1])
                            pct = min(99, max(0, int((cur_us * 100) / total_us)))
                            self.progress_pct = pct
                            now = time.monotonic()
                            if pct >= last_pct + 10 or (now - last_print >= 1.5 and pct != last_pct):
                                if progress_callback is not None:
                                    progress_callback(pct, target.label)
                                elif not (sys.platform == "win32" and sys.stdin is not None and sys.stdin.isatty()):
                                    self.log.info(f"Preparing {target.label} audio... {pct}%")
                                last_pct = pct
                                last_print = now
                        except ValueError:
                            pass
            proc.wait()
            err_thread.join(timeout=2)
        finally:
            if token is not None:
                token.untrack_process(proc)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

        if token is not None and token.is_cancelled:
            out_path.unlink(missing_ok=True)
            raise CancelledError("Audio preparation cancelled")

        stderr_data = b"".join(stderr_chunks).decode("utf-8", errors="replace")
        if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
            out_path.unlink(missing_ok=True)
            raise RuntimeError((stderr_data or "ffmpeg audio remux failed").strip()[-300:])

        var_start = self._verify_variant_with_ffprobe(out_path, target, transcode_to_aac, token=token)
        self.variant_start_times[out_path] = var_start
        self.cache[key] = out_path
        self.progress_pct = 100
        if progress_callback is not None:
            progress_callback(100, target.label)
        return out_path

    def build_variant_sync(
        self,
        target: AudioTrack,
        transcode_to_aac: bool,
        progress_callback: Callable[[int, str], None] | None = None,
        token: CancellationToken | None = None,
    ) -> Path:
        """Synchronously build and verify a normalized single-audio variant."""
        key = self.cache_key(target, transcode_to_aac)
        if key in self.cache and self.cache[key].exists():
            return self.cache[key]
        self.log.info(
            f"\nPreparing normalized {key[2].upper()} variant for {target.label} "
            f"({'AAC transcode' if transcode_to_aac else 'stream copy'})..."
        )
        local_token = token or CancellationToken()
        with self._lock:
            self._active_token = local_token
        try:
            return self._remux_audio_variant(
                target,
                transcode_to_aac,
                progress_callback=progress_callback,
                token=local_token,
            )
        finally:
            with self._lock:
                if self._active_token is local_token:
                    self._active_token = None

    def start_prepare_async(
        self,
        target: AudioTrack,
        transcode_to_aac: bool,
        progress_callback: Callable[[int, str], None] | None = None,
        cancel_existing: bool = True,
    ) -> bool:
        """Start background remux/transcode, cancelling any superseded job if cancel_existing is True."""
        with self._lock:
            if self.busy:
                if not cancel_existing:
                    return False
                prev_tok = self._active_token
                prev_thread = self._active_thread
            else:
                prev_tok = None
                prev_thread = None

        if prev_tok is not None:
            self.log.debug("AUDIO", "Cancelling previous audio preparation in favor of newer selection.")
            prev_tok.cancel()
        if prev_thread is not None and prev_thread.is_alive() and threading.current_thread() is not prev_thread:
            prev_thread.join(timeout=2.5)

        # Drain stale ready events from superseded job before starting new one
        while not self.ready_queue.empty():
            try:
                self.ready_queue.get_nowait()
            except queue.Empty:
                break

        tok = CancellationToken()
        mode = "aac" if transcode_to_aac else "copy"
        container = self.resolve_container(target, transcode_to_aac)

        def worker() -> None:
            try:
                out_path = self._remux_audio_variant(
                    target,
                    transcode_to_aac,
                    progress_callback=progress_callback,
                    token=tok,
                )
                if not tok.is_cancelled:
                    self.ready_queue.put((target, out_path, mode, container))
            except CancelledError:
                self.log.debug("AUDIO", f"Cancelled audio preparation for {target.label}.")
            except Exception as err:
                if not tok.is_cancelled:
                    self.ready_queue.put((None, str(err), mode, container))
            finally:
                with self._lock:
                    if self._active_token is tok:
                        self._active_token = None
                        self._active_thread = None
                        self.busy = False

        th = threading.Thread(target=worker, name="audio-remux", daemon=True)
        with self._lock:
            self._active_token = tok
            self._active_thread = th
            self.busy = True
        th.start()
        return True
