"""Optional on-demand HLS stream generator for rapid startup and audio switching."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import threading
import time

from tvcast.concurrency import CancellationToken, CancelledError, popen_subprocess
from tvcast.config import DEFAULT_HLS_SEGMENT_SEC, DEFAULT_MAX_BITRATE_MBPS, SAFE_VIDEO_CODECS
from tvcast.logging_utils import VerboseLogger, get_free_disk_bytes
from tvcast.media.ffmpeg import detect_best_h264_encoder, encoder_args
from tvcast.models import AudioTrack, MediaInfo


class HlsStreamManager:
    """Runs ffmpeg HLS segmenter on demand so playback starts within ~2 seconds."""

    def __init__(
        self,
        src_path: Path,
        info: MediaInfo,
        temp_dir: Path,
        ffmpeg_bin: str | None,
        log: VerboseLogger,
        segment_sec: int = DEFAULT_HLS_SEGMENT_SEC,
        force_video_transcode: bool = False,
        max_bitrate_mbps: float = DEFAULT_MAX_BITRATE_MBPS,
    ) -> None:
        self.src_path = src_path
        self.info = info
        self.hls_root = temp_dir / "hls"
        self.hls_root.mkdir(parents=True, exist_ok=True)
        self.ffmpeg_bin = ffmpeg_bin
        self.log = log
        self.segment_sec = segment_sec
        self.force_video_transcode = force_video_transcode
        self.max_bitrate_mbps = max_bitrate_mbps

        self._lock = threading.Lock()
        self._active_token: CancellationToken | None = None
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._stream_seq = 0
        self._current_stream_id: str | None = None
        self.last_error: str | None = None

    def stop(self, purge_files: bool = False) -> None:
        with self._lock:
            tok = self._active_token
            self._active_token = None
            if purge_files:
                self._current_stream_id = None
        if tok is not None:
            tok.cancel()
        if purge_files and self.hls_root.exists():
            shutil.rmtree(self.hls_root, ignore_errors=True)

    def purge_old_streams(self, keep_stream_ids: str | set[str] | None = None) -> None:
        """Delete previous HLS stream directories except those in keep_stream_ids."""
        if not self.hls_root.is_dir():
            return
        if keep_stream_ids is None:
            keep_set: set[str] = set()
        elif isinstance(keep_stream_ids, str):
            keep_set = {keep_stream_ids}
        else:
            keep_set = keep_stream_ids
        try:
            for entry in self.hls_root.iterdir():
                if entry.is_dir() and entry.name not in keep_set:
                    shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass

    def _purge_old_streams(self, keep_stream_id: str | None = None) -> None:
        """Backward-compatible wrapper for purge_old_streams."""
        self.purge_old_streams(keep_stream_id)

    def start_stream(
        self,
        target_audio: AudioTrack | None,
        transcode_to_aac: bool,
        start_time_sec: float = 0.0,
        ready_timeout: float = 10.0,
        token: CancellationToken | None = None,
        defer_purge: bool = False,
    ) -> tuple[str, Path]:
        """Start an HLS stream at start_time_sec and wait until the first segment is ready."""
        if not self.ffmpeg_bin:
            raise RuntimeError("ffmpeg is required for HLS streaming mode")
        if token is not None:
            token.raise_if_cancelled()

        # Stop only the previous HLS stream via its own child token (never cancelling parent session token)
        self.stop()
        local_tok = CancellationToken(parent=token)
        with self._lock:
            prev_stream_id = self._current_stream_id
            self._stream_seq += 1
            stream_id = f"s{self._stream_seq}"
            self._current_stream_id = stream_id
            self._active_token = local_tok
            self.last_error = None

        self.hls_root.mkdir(parents=True, exist_ok=True)
        keep_ids = {stream_id, prev_stream_id} if (defer_purge and prev_stream_id) else {stream_id}
        self.purge_old_streams(keep_ids)
        free_bytes = get_free_disk_bytes(self.hls_root)
        if free_bytes < 512 * 1024**2 and len(keep_ids) > 1:
            self.purge_old_streams({stream_id})
            free_bytes = get_free_disk_bytes(self.hls_root)
        if free_bytes < 256 * 1024**2:
            raise RuntimeError(
                f"Insufficient free disk space in {self.hls_root} ({free_bytes // (1024**2)} MB free); "
                "need at least 256 MB for HLS streaming."
            )

        stream_dir = self.hls_root / stream_id
        if stream_dir.exists():
            shutil.rmtree(stream_dir, ignore_errors=True)
        stream_dir.mkdir(parents=True, exist_ok=True)

        playlist_path = stream_dir / "index.m3u8"
        seg_pattern = stream_dir / "seg_%05d.ts"

        vcodec = (self.info.video_codec or "").lower()
        need_v_transcode = self.force_video_transcode or (vcodec not in SAFE_VIDEO_CODECS and vcodec not in {"hevc", "h265"})

        cmd = [self.ffmpeg_bin, "-y", "-loglevel", "error"]
        if need_v_transcode:
            cmd.extend(["-hwaccel", "auto"])
        if start_time_sec and start_time_sec > 0.5:
            cmd.extend(["-ss", f"{start_time_sec:.3f}"])
        cmd.extend(["-i", str(self.src_path), "-map", f"0:{self.info.video_stream_index}"])
        if target_audio is not None:
            cmd.extend(["-map", f"0:a:{target_audio.audio_ordinal}"])
        else:
            cmd.extend(["-map", "0:a:0?"])
        cmd.append("-sn")

        if need_v_transcode:
            enc = detect_best_h264_encoder(self.ffmpeg_bin, self.log)
            w, h = self.info.width, self.info.height
            if w is None or h is None or (w % 2 != 0) or (h % 2 != 0):
                cmd.extend(["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"])
            cmd.extend(encoder_args(enc, max_bitrate_mbps=self.max_bitrate_mbps))
            cmd.extend(["-g", "48", "-keyint_min", "48", "-sc_threshold", "0"])
        else:
            cmd.extend(["-c:v", "copy"])

        if transcode_to_aac or need_v_transcode:
            cmd.extend(["-c:a", "aac", "-ac", "2", "-b:a", "192k", "-ar", "48000"])
        else:
            cmd.extend(["-c:a", "copy"])

        cmd.extend([
            "-f", "hls",
            "-hls_time", str(self.segment_sec),
            "-hls_list_size", "0",
            "-hls_playlist_type", "event",
            "-hls_flags", "temp_file",
            "-hls_segment_filename", str(seg_pattern),
            str(playlist_path),
        ])

        self.log.debug("HLS", f"Starting HLS stream {stream_id}: {' '.join(cmd)}")
        proc = popen_subprocess(cmd, token=local_tok)
        stderr_chunks: list[bytes] = []

        def wait_and_cleanup() -> None:
            try:
                if proc.stderr is not None:
                    while True:
                        chunk = proc.stderr.read(4096)
                        if not chunk:
                            break
                        stderr_chunks.append(chunk)
                proc.wait()
            finally:
                local_tok.untrack_process(proc)
                err_txt = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
                if err_txt:
                    self.log.debug("HLS-STDERR", err_txt)
                    if proc.returncode not in (0, None) and not local_tok.is_cancelled:
                        last_line = err_txt.splitlines()[-1].strip()
                        self.last_error = last_line
                        self.log.info(f"[HLS Error] {stream_id}: {last_line}")
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

        threading.Thread(target=wait_and_cleanup, name=f"hls-{stream_id}", daemon=True).start()

        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            if local_tok.is_cancelled:
                raise CancelledError("HLS stream cancelled")
            if playlist_path.exists() and any(stream_dir.glob("seg_*.ts")):
                return stream_id, playlist_path
            if proc.poll() is not None:
                err_txt = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"HLS ffmpeg exited early: {err_txt[-300:]}")
            time.sleep(0.1)

        raise RuntimeError(f"HLS playlist/segments did not become ready within {ready_timeout:.0f}s")

    def is_stream_finished(self, stream_id: str) -> bool:
        """Return True once FFmpeg has written #EXT-X-ENDLIST (completed VOD playlist)."""
        playlist = self.hls_root / stream_id / "index.m3u8"
        if not playlist.is_file():
            return False
        try:
            return "#EXT-X-ENDLIST" in playlist.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False

    def get_encoded_duration_sec(self, stream_id: str) -> float:
        """Sum #EXTINF segment durations already written to index.m3u8."""
        playlist = self.hls_root / stream_id / "index.m3u8"
        if not playlist.is_file():
            return 0.0
        total = 0.0
        try:
            for line in playlist.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("#EXTINF:"):
                    val_str = line.split(":", 1)[1].split(",", 1)[0].strip()
                    try:
                        total += float(val_str)
                    except ValueError:
                        pass
        except OSError:
            pass
        return total
