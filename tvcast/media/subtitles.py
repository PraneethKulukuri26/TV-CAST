"""WebVTT cleaning, delay shifting, and background/prioritized subtitle conversion."""

from __future__ import annotations

from pathlib import Path
import re
import threading
import time
from typing import Callable

from tvcast.concurrency import CancellationToken, CancelledError, run_subprocess
from tvcast.logging_utils import VerboseLogger
from tvcast.models import SubtitleTrack


_VTT_CUE_RE = re.compile(
    r"^(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})(.*)$"
)
_ASS_OVERRIDE_RE = re.compile(r"\{[^}]*\}")


def _hms_to_ms(hrs: str | None, mins: str, secs: str, ms: str) -> int:
    h = int(hrs) if hrs else 0
    return ((h * 3600) + (int(mins) * 60) + int(secs)) * 1000 + int(ms)


def _ms_to_vtt_ts(total_ms: int) -> str:
    if total_ms < 0:
        total_ms = 0
    hrs, rem = divmod(total_ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{ms:03d}"


def shift_webvtt_text(vtt_text: str, delay_sec: float, *, drop_before_zero: bool = False) -> str:
    """Shift WebVTT cue timestamps by delay_sec seconds, optionally dropping cues ending <= 0."""
    if abs(delay_sec) < 1e-6 and not drop_before_zero:
        return vtt_text
    shift_ms = int(round(delay_sec * 1000))
    blocks = re.split(r"\n{2,}", vtt_text.replace("\r\n", "\n").replace("\r", "\n").strip())
    out_blocks: list[str] = []

    for blk in blocks:
        lines = blk.split("\n")
        ts_idx = next((i for i, ln in enumerate(lines) if _VTT_CUE_RE.match(ln.strip())), None)
        if ts_idx is None:
            out_blocks.append(blk)
            continue

        m = _VTT_CUE_RE.match(lines[ts_idx].strip())
        assert m is not None
        h1, m1, s1, ms1, h2, m2, s2, ms2, tail = m.groups()
        t1 = _hms_to_ms(h1, m1, s1, ms1) + shift_ms
        t2 = _hms_to_ms(h2, m2, s2, ms2) + shift_ms
        if t2 <= 0:
            if drop_before_zero:
                continue
            t1, t2 = 0, 1
        else:
            t1 = max(0, t1)
            t2 = max(t1 + 1, t2)

        new_lines = list(lines)
        new_lines[ts_idx] = f"{_ms_to_vtt_ts(t1)} --> {_ms_to_vtt_ts(t2)}{tail}"
        out_blocks.append("\n".join(new_lines))

    return "\n\n".join(out_blocks) + "\n"


def clean_webvtt_text(raw_text: str) -> str:
    """Ensure WEBVTT header, normalize cue timestamps, strip ASS override tags, and drop blank cues."""
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not text.lstrip().startswith("WEBVTT"):
        text = "WEBVTT\n\n" + text.lstrip()

    blocks = re.split(r"\n{2,}", text.strip())
    cleaned_blocks: list[str] = []
    for idx, blk in enumerate(blocks):
        if idx == 0 and blk.startswith("WEBVTT"):
            cleaned_blocks.append(blk)
            continue
        lines = blk.split("\n")
        ts_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if ts_idx is None:
            cleaned_blocks.append(blk)
            continue
        header_lines = list(lines[: ts_idx + 1])
        m_cue = _VTT_CUE_RE.match(header_lines[-1].strip())
        if m_cue:
            h1, m1, s1, ms1, h2, m2, s2, ms2, tail = m_cue.groups()
            t1 = _hms_to_ms(h1, m1, s1, ms1)
            t2 = max(t1 + 1, _hms_to_ms(h2, m2, s2, ms2))
            header_lines[-1] = f"{_ms_to_vtt_ts(t1)} --> {_ms_to_vtt_ts(t2)}{tail}"
        payload_lines = []
        for pl in lines[ts_idx + 1 :]:
            stripped = _ASS_OVERRIDE_RE.sub("", pl).strip()
            if re.match(r"^[mlbs]\s+-?\d+(\s+[mlbs]?\s*-?\d+)+\s*$", stripped):
                continue
            if stripped:
                payload_lines.append(stripped)
        if payload_lines:
            cleaned_blocks.append("\n".join(header_lines + payload_lines))

    return "\n\n".join(cleaned_blocks) + "\n"


def _first_vtt_cue_summary(vtt_text: str) -> str:
    blocks = re.split(r"\n{2,}", vtt_text.strip())
    for blk in blocks[1:]:
        if "-->" in blk:
            return " | ".join(ln.strip() for ln in blk.splitlines()[:3])
    return "<no cues>"


class SubtitleManager:
    """Converts text subtitles to clean WebVTT with priority extraction and delay shifting."""

    def __init__(
        self,
        src_path: Path,
        tracks: list[SubtitleTrack],
        temp_dir: Path,
        ffmpeg_bin: str | None,
        log: VerboseLogger,
    ) -> None:
        self.src_path = src_path
        self.tracks = tracks
        self.temp_dir = temp_dir
        self.ffmpeg_bin = ffmpeg_bin
        self.log = log
        self.delay_sec = 0.0
        self.timestamp_compensation_sec = 0.0
        self.hls_offset_sec = 0.0
        self._lock = threading.Lock()
        self._bg_thread: threading.Thread | None = None

        for t in self.tracks:
            if not t.is_convertible:
                t.ready_event.set()

    def get_track(self, track_id: int) -> SubtitleTrack | None:
        return next((t for t in self.tracks if t.track_id == track_id), None)

    def convertible_tracks(self) -> list[SubtitleTrack]:
        return [
            t for t in self.tracks
            if t.is_convertible and not t.failed and t.vtt_path and t.vtt_path.exists()
        ]

    def _finalize_vtt_file(self, track: SubtitleTrack, out_path: Path) -> None:
        raw = out_path.read_text(encoding="utf-8", errors="replace")
        cleaned = clean_webvtt_text(raw)
        out_path.write_text(cleaned, encoding="utf-8")
        track.vtt_path = out_path
        size_b = out_path.stat().st_size
        first_cue = _first_vtt_cue_summary(cleaned)
        self.log.debug(
            "SUB",
            f"Track #{track.track_id} ({track.label}) ready: {size_b} bytes | first cue: {first_cue}",
        )

    def _convert_external_track(self, track: SubtitleTrack, token: CancellationToken | None = None) -> None:
        assert track.external_path is not None
        out_path = self.temp_dir / f"sub_{track.track_id}.vtt"
        try:
            if track.external_path.suffix.lower() == ".vtt":
                raw = track.external_path.read_bytes()
                for codec in ("utf-8-sig", "utf-16", "cp1252"):
                    try:
                        text = raw.decode(codec)
                        break
                    except UnicodeDecodeError:
                        continue
                else:
                    text = raw.decode("utf-8", errors="replace")
                out_path.write_text(text, encoding="utf-8")
                self._finalize_vtt_file(track, out_path)
                return

            if not self.ffmpeg_bin:
                raise RuntimeError("ffmpeg not installed to convert external subtitle")

            for enc in ("UTF-8", "UTF-16", "cp1252"):
                cmd = [
                    self.ffmpeg_bin, "-y", "-loglevel", "error",
                    "-sub_charenc", enc, "-i", str(track.external_path),
                    "-c:s", "webvtt", str(out_path),
                ]
                self.log.debug("SUB", f"Running: {' '.join(cmd)}")
                res = run_subprocess(cmd, capture_output=True, text=True, token=token)
                if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                    self._finalize_vtt_file(track, out_path)
                    return

            raise RuntimeError("ffmpeg failed to convert external subtitle (encoding or format error)")
        except CancelledError:
            track.failed = True
            track.error_msg = "cancelled"
        except Exception as err:
            track.failed = True
            track.error_msg = str(err)
            self.log.info(f"[WARN] Skipping subtitle #{track.track_id} ({track.label}): {err}")
        finally:
            track.ready_event.set()

    def _extract_single_embedded(
        self, track: SubtitleTrack, token: CancellationToken | None = None
    ) -> None:
        assert self.ffmpeg_bin is not None
        out_path = self.temp_dir / f"sub_{track.track_id}.vtt"
        single_cmd = [
            self.ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(self.src_path),
            "-map", f"0:{track.stream_index}", "-c:s", "webvtt", str(out_path),
        ]
        self.log.debug("SUB", f"Single subtitle extraction: {' '.join(single_cmd)}")
        try:
            r = run_subprocess(single_cmd, capture_output=True, text=True, token=token)
            if r.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                self._finalize_vtt_file(track, out_path)
            else:
                track.failed = True
                err_txt = (r.stderr or "").strip()
                track.error_msg = err_txt.splitlines()[-1] if err_txt else "conversion failed"
                self.log.info(f"[WARN] Skipping subtitle #{track.track_id} ({track.label}): {track.error_msg}")
        except CancelledError:
            track.failed = True
            track.error_msg = "cancelled"
        finally:
            track.ready_event.set()

    def _convert_embedded_batch(
        self,
        embedded: list[SubtitleTrack],
        priority_track_id: int | None = None,
        token: CancellationToken | None = None,
        on_late_ready: Callable[[], None] | None = None,
    ) -> None:
        if not embedded:
            return
        if not self.ffmpeg_bin:
            for t in embedded:
                t.failed = True
                t.error_msg = "ffmpeg not installed"
                t.ready_event.set()
            return

        # Extract explicitly selected track first when multiple tracks exist, so playback isn't delayed
        ordered = list(embedded)
        if priority_track_id is not None and len(ordered) > 1:
            prio = [t for t in ordered if t.track_id == priority_track_id]
            rest = [t for t in ordered if t.track_id != priority_track_id]
            if prio:
                self._extract_single_embedded(prio[0], token=token)
                ordered = rest

        if not ordered:
            return

        cmd = [self.ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(self.src_path)]
        outputs: list[tuple[SubtitleTrack, Path]] = []
        for t in ordered:
            out_path = self.temp_dir / f"sub_{t.track_id}.vtt"
            cmd.extend(["-map", f"0:{t.stream_index}", "-c:s", "webvtt", str(out_path)])
            outputs.append((t, out_path))

        self.log.debug("SUB", f"Batch subtitle extraction: {' '.join(cmd)}")
        t0 = time.monotonic()
        try:
            res = run_subprocess(cmd, capture_output=True, text=True, token=token)
        except CancelledError:
            for t, _ in outputs:
                t.failed = True
                t.error_msg = "cancelled"
                t.ready_event.set()
            return

        elapsed = time.monotonic() - t0
        if res.returncode == 0 and all(p.exists() and p.stat().st_size > 0 for _, p in outputs):
            for t, p in outputs:
                self._finalize_vtt_file(t, p)
                t.ready_event.set()
            self.log.debug("SUB", f"Converted {len(outputs)} embedded subtitle track(s) in {elapsed:.2f}s.")
            if on_late_ready is not None:
                on_late_ready()
            return

        self.log.debug("SUB", "Batch subtitle extraction failed; falling back to per-track extraction.")
        for t, _ in outputs:
            if token is not None and token.is_cancelled:
                t.failed = True
                t.error_msg = "cancelled"
                t.ready_event.set()
                continue
            self._extract_single_embedded(t, token=token)
        if on_late_ready is not None:
            on_late_ready()

    def start_background_conversion(
        self,
        *,
        priority_track_id: int | None = None,
        token: CancellationToken | None = None,
        on_complete: Callable[[], None] | None = None,
    ) -> threading.Thread | None:
        """Start converting external + embedded subtitles asynchronously (returns worker thread)."""
        ext_tracks = [t for t in self.tracks if t.source == "external" and t.is_convertible]
        emb_tracks = [t for t in self.tracks if t.source == "embedded" and t.is_convertible]
        if not ext_tracks and not emb_tracks:
            return None

        def worker() -> None:
            for t in ext_tracks:
                if token is not None and token.is_cancelled:
                    t.failed = True
                    t.ready_event.set()
                    continue
                self._convert_external_track(t, token=token)
            if emb_tracks:
                self._convert_embedded_batch(
                    emb_tracks,
                    priority_track_id=priority_track_id,
                    token=token,
                    on_late_ready=on_complete,
                )
            elif on_complete is not None:
                on_complete()

        bg = threading.Thread(target=worker, name="subtitle-converter", daemon=True)
        self._bg_thread = bg
        bg.start()
        return bg

    def convert_all_sync(
        self,
        max_wait: float = 15.0,
        priority_track_id: int | None = None,
        token: CancellationToken | None = None,
    ) -> None:
        """Convert external and embedded subtitles synchronously up to max_wait seconds."""
        ext_tracks = [t for t in self.tracks if t.source == "external" and t.is_convertible]
        for t in ext_tracks:
            if token is not None and token.is_cancelled:
                raise CancelledError("Subtitle conversion cancelled")
            self._convert_external_track(t, token=token)

        emb_tracks = [t for t in self.tracks if t.source == "embedded" and t.is_convertible]
        if not emb_tracks:
            return

        self.log.info(f"Preparing {len(emb_tracks)} subtitle track(s)...")
        t_start = time.monotonic()
        bg = threading.Thread(
            target=self._convert_embedded_batch,
            args=(emb_tracks,),
            kwargs={"priority_track_id": priority_track_id, "token": token},
            name="subtitle-converter",
            daemon=True,
        )
        self._bg_thread = bg
        bg.start()

        deadline = t_start + max_wait
        last_dot = t_start
        while bg.is_alive() and time.monotonic() < deadline:
            if token is not None and token.is_cancelled:
                raise CancelledError("Subtitle conversion cancelled")
            bg.join(timeout=0.3)
            if bg.is_alive() and time.monotonic() - last_dot >= 2.0:
                elapsed = int(time.monotonic() - t_start)
                self.log.info(f"  still extracting subtitles ({elapsed}s)...")
                last_dot = time.monotonic()

        if bg.is_alive():
            self.log.info(f"[WARN] Subtitle extraction exceeded {max_wait:.0f}s; continuing with ready tracks.")
        else:
            ready_cnt = len(self.convertible_tracks())
            self.log.info(
                f"Subtitles ready ({ready_cnt}/{len(emb_tracks) + len(ext_tracks)} tracks in {time.monotonic() - t_start:.1f}s)."
            )

    def start_conversion(self) -> None:
        """Compatibility alias for convert_all_sync."""
        self.convert_all_sync(max_wait=15.0)

    def set_timestamp_compensation(self, offset_sec: float) -> None:
        with self._lock:
            self.timestamp_compensation_sec = offset_sec

    def set_hls_offset(self, offset_sec: float) -> None:
        with self._lock:
            self.hls_offset_sec = max(0.0, float(offset_sec))

    def wait_for_track(self, track_id: int, timeout: float = 2.0) -> SubtitleTrack | None:
        t = self.get_track(track_id)
        if not t:
            return None
        t.ready_event.wait(timeout=timeout)
        if t.failed or not t.vtt_path or not t.vtt_path.exists():
            return None
        return t

    def get_vtt_bytes(self, track_id: int, hls_offset_sec: float | None = None) -> bytes | None:
        t = self.wait_for_track(track_id, timeout=1.0)
        if not t or not t.vtt_path:
            return None
        text = t.vtt_path.read_text(encoding="utf-8", errors="replace")
        with self._lock:
            eff_hls_offset = self.hls_offset_sec if hls_offset_sec is None else max(0.0, float(hls_offset_sec))
            total_shift = self.delay_sec + self.timestamp_compensation_sec - eff_hls_offset
        if abs(total_shift) >= 1e-6 or eff_hls_offset > 0:
            text = shift_webvtt_text(text, total_shift, drop_before_zero=(eff_hls_offset > 0))
        return text.encode("utf-8")

    def shift_delay(self, delta_sec: float) -> float:
        with self._lock:
            self.delay_sec = round(self.delay_sec + delta_sec, 2)
            return self.delay_sec

    def get_delay(self) -> float:
        with self._lock:
            return self.delay_sec
