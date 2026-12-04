"""Hardware H.264 encoder probing and cancellable FFmpeg conversion/burn-in runner."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import uuid
from typing import Callable

from tvcast.concurrency import CancellationToken, CancelledError, popen_subprocess, run_subprocess
from tvcast.config import DEFAULT_MAX_BITRATE_MBPS
from tvcast.logging_utils import VerboseLogger, format_seconds


_HW_ENCODER_CACHE: str | None = None


def detect_best_h264_encoder(ffmpeg_bin: str | None, log: VerboseLogger | None = None) -> str:
    """Detect fastest usable H.264 encoder (NVENC/QSV/AMF), falling back to libx264."""
    global _HW_ENCODER_CACHE
    if _HW_ENCODER_CACHE is not None:
        return _HW_ENCODER_CACHE
    if not ffmpeg_bin:
        _HW_ENCODER_CACHE = "libx264"
        return _HW_ENCODER_CACHE

    for enc in ("h264_nvenc", "h264_qsv", "h264_amf"):
        try:
            res = run_subprocess(
                [
                    ffmpeg_bin, "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=128x128:d=0.1",
                    "-frames:v", "1", "-c:v", enc, "-f", "null", "-",
                ],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if res.returncode == 0:
                _HW_ENCODER_CACHE = enc
                if log:
                    log.debug("ENCODER", f"Detected hardware H.264 encoder: {enc}")
                return enc
        except Exception:
            pass

    _HW_ENCODER_CACHE = "libx264"
    if log:
        log.debug("ENCODER", "No hardware H.264 encoder usable; falling back to libx264.")
    return "libx264"


_ENCODER_BASE_ARGS: dict[str, list[str]] = {
    "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p1", "-cq", "24"],
    "h264_qsv": ["-c:v", "h264_qsv", "-global_quality", "24"],
    "h264_amf": ["-c:v", "h264_amf", "-quality", "speed"],
    "libx264": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"],
}


def encoder_args(encoder: str, max_bitrate_mbps: float = DEFAULT_MAX_BITRATE_MBPS) -> list[str]:
    """Return fast streaming-friendly FFmpeg H.264 encoding arguments with VBV rate cap."""
    base = _ENCODER_BASE_ARGS.get(encoder, _ENCODER_BASE_ARGS["libx264"])
    rate = max(1.0, float(max_bitrate_mbps))
    maxrate = f"{rate:g}M"
    bufsize = f"{rate * 2:g}M"
    return [*base, "-maxrate", maxrate, "-bufsize", bufsize, "-pix_fmt", "yuv420p"]


def estimate_encode_minutes(duration_sec: float | None, encoder: str) -> tuple[int, int]:
    """Return rough (min_minutes, max_minutes) estimate for full H.264 re-encode."""
    factor = 0.45 if encoder != "libx264" else 0.85
    dur = duration_sec or 600.0
    est_min = max(1, int(dur / 60.0 * factor))
    est_max = max(est_min + 1, int(dur / 60.0 * factor * 1.8))
    return est_min, est_max


def run_ffmpeg_conversion(
    ffmpeg_bin: str,
    src_path: Path,
    *,
    remux_only: bool,
    copy_video_transcode_audio: bool,
    audio_ordinal: int = 0,
    video_stream_index: int = 0,
    width: int | None = None,
    height: int | None = None,
    burn_sub_ordinal: int | None = None,
    burn_text_sub_path: Path | None = None,
    temp_dir: Path | None = None,
    duration_sec: float | None = None,
    max_bitrate_mbps: float = DEFAULT_MAX_BITRATE_MBPS,
    progress_callback: Callable[[int, str], None] | None = None,
    log: VerboseLogger | None = None,
    token: CancellationToken | None = None,
) -> Path:
    """Remux, transcode, or burn-in a subtitle to a temporary MP4 file with live progress & cancellation."""
    if token is not None:
        token.raise_if_cancelled()

    target_dir = temp_dir or Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="cast_tmp_", suffix=".mp4", dir=str(target_dir))
    os.close(fd)
    out_path = Path(tmp_name)

    work_dir: Path | None = None
    burn_copy: Path | None = None
    enc = detect_best_h264_encoder(ffmpeg_bin, log)
    abs_src = str(src_path.resolve()) if src_path.exists() else str(src_path)
    needs_even_scale = width is None or height is None or (width % 2 != 0) or (height % 2 != 0)
    even_scale = "scale=trunc(iw/2)*2:trunc(ih/2)*2"

    cmd = [ffmpeg_bin, "-y", "-loglevel", "error"]
    if not remux_only and not copy_video_transcode_audio and burn_sub_ordinal is None and burn_text_sub_path is None:
        cmd.extend(["-hwaccel", "auto"])
    cmd.extend(["-i", abs_src])

    if burn_sub_ordinal is not None:
        vf_chain = f"[0:{video_stream_index}][0:s:{burn_sub_ordinal}]overlay"
        if needs_even_scale:
            vf_chain += f",{even_scale}"
        cmd.extend([
            "-filter_complex",
            f"{vf_chain}[v]",
            "-map", "[v]",
            "-map", f"0:a:{audio_ordinal}?",
            *encoder_args(enc, max_bitrate_mbps=max_bitrate_mbps),
            "-c:a", "aac", "-ac", "2", "-b:a", "192k",
        ])
    elif burn_text_sub_path is not None:
        work_dir = target_dir
        ext = burn_text_sub_path.suffix.lower() or ".vtt"
        burn_copy = work_dir / f"burn_sub_{uuid.uuid4().hex[:8]}{ext}"
        shutil.copyfile(burn_text_sub_path, burn_copy)
        vf = (
            f"subtitles={burn_copy.name}:force_style="
            "'FontSize=22,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,Shadow=1'"
        )
        if needs_even_scale:
            vf += f",{even_scale}"
        cmd.extend([
            "-vf", vf,
            "-map", f"0:{video_stream_index}",
            "-map", f"0:a:{audio_ordinal}?",
            *encoder_args(enc, max_bitrate_mbps=max_bitrate_mbps),
            "-c:a", "aac", "-ac", "2", "-b:a", "192k",
        ])
    elif remux_only:
        cmd.extend(["-map", f"0:{video_stream_index}", "-map", f"0:a:{audio_ordinal}?", "-sn", "-c", "copy"])
    elif copy_video_transcode_audio:
        cmd.extend([
            "-map", f"0:{video_stream_index}", "-map", f"0:a:{audio_ordinal}?", "-sn",
            "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "192k",
        ])
    else:
        if needs_even_scale:
            cmd.extend(["-vf", even_scale])
        cmd.extend([
            "-map", f"0:{video_stream_index}", "-map", f"0:a:{audio_ordinal}?", "-sn",
            *encoder_args(enc, max_bitrate_mbps=max_bitrate_mbps),
            "-c:a", "aac", "-ac", "2", "-b:a", "192k",
        ])

    cmd.extend(["-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(out_path)])

    mode_label = (
        f"Burning in subtitle ({enc}) & encoding MP4"
        if (burn_sub_ordinal is not None or burn_text_sub_path is not None)
        else (
            "Remuxing to MP4"
            if remux_only
            else (
                "Copying video + transcoding audio to AAC"
                if copy_video_transcode_audio
                else f"Transcoding ({enc} + AAC) MP4"
            )
        )
    )
    if log:
        log.debug("FFMPEG", f"cmd={' '.join(cmd)} cwd={work_dir}")
        log.info(f"\n{mode_label} -> {out_path.name}")

    proc = popen_subprocess(
        cmd,
        cwd=(str(work_dir) if work_dir else None),
        bufsize=0,
        token=token,
    )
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

    total_us = int((duration_sec or 0) * 1_000_000)
    last_pct = -1
    last_emit = time.monotonic()
    cur_speed = ""
    cur_us = 0
    try:
        if proc.stdout is not None:
            while True:
                raw_line = proc.stdout.readline()
                if not raw_line:
                    break
                if token is not None and token.is_cancelled:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if line.startswith("speed="):
                    cur_speed = line.split("=", 1)[1].strip()
                elif line.startswith("out_time_us=") and total_us > 0:
                    try:
                        cur_us = int(line.split("=", 1)[1])
                    except ValueError:
                        continue
                    pct = min(99, max(0, int((cur_us * 100) / total_us)))
                    now = time.monotonic()
                    if pct > last_pct or (now - last_emit >= 2.0):
                        last_pct = pct
                        last_emit = now
                        pos_str = format_seconds(cur_us / 1_000_000.0)
                        speed_part = f" @ {cur_speed}" if cur_speed and cur_speed != "N/A" else ""
                        status_txt = f"{mode_label} ({pos_str}{speed_part})"
                        if progress_callback is not None:
                            progress_callback(pct, status_txt)
                        if log:
                            log.debug("FFMPEG-PROG", f"{pct}% {pos_str}{speed_part} -> {out_path.name}")
        proc.wait()
        err_thread.join(timeout=2)
    finally:
        if token is not None:
            token.untrack_process(proc)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        if burn_copy is not None and burn_copy.exists():
            burn_copy.unlink(missing_ok=True)

    if token is not None and token.is_cancelled:
        out_path.unlink(missing_ok=True)
        raise CancelledError("FFmpeg conversion cancelled")

    stderr_data = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    if stderr_data and log:
        log.debug("FFMPEG-STDERR", stderr_data)
    if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        out_path.unlink(missing_ok=True)
        detail = stderr_data.splitlines()[-1] if stderr_data else f"exit code {proc.returncode}"
        raise RuntimeError(f"ffmpeg failed ({detail})")

    if progress_callback is not None:
        progress_callback(100, mode_label)
    if log:
        log.info(f"Done! Temp file ready ({out_path.stat().st_size / (1024 * 1024):.1f} MB).")
    return out_path
