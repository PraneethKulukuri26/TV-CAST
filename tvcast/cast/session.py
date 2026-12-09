"""Serialized Cast PlaybackSession coordinating media reloads, audio swaps, and subtitles."""

from __future__ import annotations

import hashlib
from pathlib import Path
import queue
import shutil
import tempfile
import threading
import time
from typing import Any, Callable

from tvcast.cast.tracker import CastEventTracker
from tvcast.concurrency import CancellationToken, CancelledError
from tvcast.config import SAFE_AUDIO_CODECS
from tvcast.logging_utils import VerboseLogger, format_seconds, get_content_type
from tvcast.media.audio import AudioManager
from tvcast.media.ffmpeg import detect_best_h264_encoder, estimate_encode_minutes, run_ffmpeg_conversion
from tvcast.media.hls import HlsStreamManager
from tvcast.media.subtitles import SubtitleManager
from tvcast.models import AudioTrack, MediaInfo, SubtitleTrack
from tvcast.server.http_server import MediaServer


def get_position_and_duration(
    mc: Any,
    fallback_duration: float | None,
    hls_offset_sec: float = 0.0,
) -> tuple[float, float | None, str]:
    """Safely compute current playback position, duration, and player state (ignoring negative durations)."""
    status = mc.status
    state = getattr(status, "player_state", None) or "UNKNOWN"
    raw_dur = getattr(status, "duration", None)
    duration = raw_dur if (raw_dur is not None and raw_dur > 0) else fallback_duration

    pos = getattr(status, "current_time", 0.0) or 0.0
    if state == "PLAYING" and getattr(status, "last_updated", None) is not None:
        try:
            pos = status.adjusted_current_time
        except TypeError:
            pass

    pos = float(pos) + float(hls_offset_sec)
    if pos < 0:
        pos = 0.0
    if duration is not None and duration > 0 and pos > duration:
        pos = duration
    return float(pos), (float(duration) if (duration is not None and duration > 0) else None), str(state)


def offer_image_sub_burn_cli(
    sub_track: SubtitleTrack,
    info: MediaInfo,
    selected_audio: AudioTrack | None,
    ffmpeg_bin: str | None,
    temp_dir: Path | None = None,
    log: VerboseLogger | None = None,
    token: CancellationToken | None = None,
) -> Path | None:
    """CLI prompt to burn an image-based subtitle into H.264 MP4."""
    print(
        f"\n[WARN] Subtitle #{sub_track.track_id} ({sub_track.label}) is image-based "
        f"({sub_track.codec}) and cannot be shown as a live Cast text track."
    )
    if not ffmpeg_bin:
        print("ffmpeg is required to burn subtitles into the video. Skipping subtitle.")
        return None
    enc = detect_best_h264_encoder(ffmpeg_bin, log)
    est_min, est_max = estimate_encode_minutes(info.duration, enc)
    choice = input(
        f"Burn this subtitle into the video via ffmpeg ({enc})? "
        f"(Requires full re-encode, rough estimate ~{est_min}-{est_max} min) [y/N]: "
    ).strip().lower()
    if choice != "y":
        return None
    audio_ord = selected_audio.audio_ordinal if selected_audio else 0
    return run_ffmpeg_conversion(
        ffmpeg_bin,
        info.path,
        remux_only=False,
        copy_video_transcode_audio=False,
        audio_ordinal=audio_ord,
        video_stream_index=info.video_stream_index,
        width=info.width,
        height=info.height,
        burn_sub_ordinal=sub_track.sub_ordinal,
        temp_dir=temp_dir,
        duration_sec=info.duration,
        log=log,
        token=token,
    )


def offer_text_sub_burn_cli(
    sub_track: SubtitleTrack,
    info: MediaInfo,
    selected_audio: AudioTrack | None,
    ffmpeg_bin: str | None,
    temp_dir: Path,
    log: VerboseLogger,
    auto_accept: bool = False,
    token: CancellationToken | None = None,
) -> Path | None:
    """CLI prompt (or auto-burn when --sub-mode burn) to burn a text subtitle into MP4."""
    if not ffmpeg_bin or not sub_track.vtt_path or not sub_track.vtt_path.exists():
        print("Cannot burn subtitle (ffmpeg or converted VTT missing).")
        return None
    if not auto_accept:
        enc = detect_best_h264_encoder(ffmpeg_bin, log)
        est_min, est_max = estimate_encode_minutes(info.duration, enc)
        choice = input(
            f"Burn '{sub_track.label}' into the video via ffmpeg ({enc})? "
            f"(Requires re-encode, rough estimate ~{est_min}-{est_max} min) [y/N]: "
        ).strip().lower()
        if choice != "y":
            return None
    audio_ord = selected_audio.audio_ordinal if selected_audio else 0
    return run_ffmpeg_conversion(
        ffmpeg_bin,
        info.path,
        remux_only=False,
        copy_video_transcode_audio=False,
        audio_ordinal=audio_ord,
        video_stream_index=info.video_stream_index,
        width=info.width,
        height=info.height,
        burn_text_sub_path=sub_track.vtt_path,
        temp_dir=temp_dir,
        duration_sec=info.duration,
        log=log,
        token=token,
    )


class PlaybackSession:
    """Coordinates active audio/subtitle state, Cast reloads, HLS/file streams, and track switching."""

    def __init__(
        self,
        mc: Any,
        media_server: MediaServer | None,
        tracker: CastEventTracker,
        info: MediaInfo,
        sub_manager: SubtitleManager,
        audio_manager: AudioManager,
        laptop_ip: str,
        port: int,
        video_title: str,
        active_audio: AudioTrack | None,
        active_sub: SubtitleTrack | None,
        burned_subs: bool,
        log: VerboseLogger,
        *,
        sub_mode: str = "auto",
        stream_mode: str = "file",
        hls_manager: HlsStreamManager | None = None,
        temp_dir: Path | None = None,
        remote_url: str | None = None,
        confirm_audio_transcode: Callable[[AudioTrack], bool] | None = None,
        confirm_image_burn: Callable[[SubtitleTrack], bool] | None = None,
        confirm_text_burn: Callable[[SubtitleTrack], bool] | None = None,
        audio_progress_callback: Callable[[int, str], None] | None = None,
        cancel_token: CancellationToken | None = None,
    ) -> None:
        self.mc = mc
        self.media_server = media_server
        self.tracker = tracker
        self.info = info
        self.sub_manager = sub_manager
        self.audio_manager = audio_manager
        self.laptop_ip = laptop_ip
        self.port = port
        self.video_title = video_title
        self.active_audio = active_audio
        self.active_sub = active_sub
        self.confirmed_sub_id: int | None = None
        self.sub_unconfirmed: bool = False
        self.burned_subs = burned_subs
        self.log = log
        self.sub_mode = sub_mode
        self.stream_mode = stream_mode
        self.hls_manager = hls_manager
        self.temp_dir = temp_dir
        self.remote_url = remote_url
        self.confirm_audio_transcode = confirm_audio_transcode
        self.confirm_image_burn = confirm_image_burn
        self.confirm_text_burn = confirm_text_burn
        self.audio_progress_callback = audio_progress_callback
        self.cancel_token = cancel_token

        self.current_served_path: Path = media_server.file_path if media_server else info.path
        self.current_hls_stream_id: str | None = None
        self.hls_base_offset_sec: float = 0.0
        self.registered_sub_track_ids: set[int] = set()
        self.sub_enabled_at: float | None = None
        self.sub_requests_baseline: int = 0
        self.load_sub_requests_baseline: int = 0
        self.audio_transcode_prefs: dict[int, bool] = {}
        self.generated_temp_files: list[Path] = []
        self._op_lock = threading.RLock()

    @property
    def sleep_inhibitor(self) -> Any:
        return getattr(self.tracker, "sleep_inhibitor", None)

    def build_media_info(self) -> dict[str, Any]:
        if self.burned_subs:
            return {}
        conv = self.sub_manager.convertible_tracks()
        if not conv:
            return {}
        delay_ms = int(round(self.sub_manager.get_delay() * 1000))
        hls_offset_ms = int(round(self.hls_base_offset_sec * 1000)) if self.current_hls_stream_id else 0
        tracks = []
        self.registered_sub_track_ids = {t.track_id for t in conv}
        for t in conv:
            sub_url = f"http://{self.laptop_ip}:{self.port}/sub/{t.track_id}.vtt?d={delay_ms}&o={hls_offset_ms}"
            tracks.append(
                {
                    "trackId": t.track_id,
                    "trackContentId": sub_url,
                    "type": "TEXT",
                    "subtype": "SUBTITLES",
                    "trackContentType": "text/vtt",
                    "name": t.label,
                    "language": t.bcp47_lang,
                }
            )
        self.log.debug(
            "SUB-TRACKS",
            f"Sending {len(tracks)} track(s) to TV: "
            + ", ".join(f"id={x['trackId']} ({x['name']}, {x['language']})" for x in tracks),
        )
        return {
            "tracks": tracks,
            "textTrackStyle": {
                "backgroundColor": "#00000080",
                "foregroundColor": "#FFFFFFFF",
                "edgeType": "OUTLINE",
                "edgeColor": "#000000FF",
                "fontScale": 1.0,
            },
        }

    def _wait_active_or_error(self, timeout: float = 15.0) -> None:
        """Wait for mc.session_active_event while aborting early on error or cancellation."""
        ev = getattr(self.mc, "session_active_event", None)
        if ev is None:
            self.mc.block_until_active(timeout=timeout)
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.cancel_token is not None and self.cancel_token.is_cancelled:
                raise CancelledError("Session cancelled")
            if self.tracker.error_event.is_set():
                return
            if ev.wait(timeout=0.25):
                return

    def load_video(
        self,
        file_path: Path,
        audio_track: AudioTrack | None,
        current_time: float | None = None,
        wait_timeout: float = 25.0,
        hls_stream_id: str | None = None,
        autoplay: bool = True,
    ) -> bool:
        with self._op_lock:
            if self.cancel_token is not None and self.cancel_token.is_cancelled:
                return False
            if self.sleep_inhibitor is not None:
                self.sleep_inhibitor.acquire(reason="load_video")
            old_session_id = self.tracker.current_session_id
            if self.remote_url:
                video_url = self.remote_url
                content_type = get_content_type(file_path, self.info.format_name)
                media_info: dict[str, Any] = {}
                load_token = self.tracker.begin_load(video_url, old_session_id)
                effective_current_time = current_time
            elif hls_stream_id is not None:
                self.current_hls_stream_id = hls_stream_id
                self.sub_manager.set_hls_offset(self.hls_base_offset_sec)
                next_token = self.tracker.load_token + 1
                video_url = (
                    f"http://{self.laptop_ip}:{self.port}/hls/{hls_stream_id}/index.m3u8"
                    f"?load={next_token}"
                )
                content_type = "application/x-mpegURL"
                media_info = self.build_media_info()
                load_token = self.tracker.begin_load(video_url, old_session_id)
                effective_current_time = 0.0
            else:
                self.current_hls_stream_id = None
                self.sub_manager.set_hls_offset(0.0)
                self.current_served_path = file_path
                audio_ord = audio_track.audio_ordinal if audio_track else 0
                audio_key = str(audio_ord)
                if self.media_server is not None:
                    self.media_server.register_video_variant(audio_key, file_path)

                stat = file_path.stat()
                delay_ms = int(round(self.sub_manager.get_delay() * 1000))
                media_id = hashlib.sha1(
                    f"{file_path}:{stat.st_size}:{stat.st_mtime_ns}:{delay_ms}".encode("utf-8")
                ).hexdigest()[:10]
                next_token = self.tracker.load_token + 1
                video_url = (
                    f"http://{self.laptop_ip}:{self.port}/video"
                    f"?a={audio_ord}&v={media_id}&load={next_token}"
                )
                load_token = self.tracker.begin_load(video_url, old_session_id)
                content_type = get_content_type(file_path, self.info.format_name if file_path == self.info.path else None)
                media_info = self.build_media_info()
                effective_current_time = current_time

            load_payload = {
                "loadToken": load_token,
                "contentId": video_url,
                "contentType": content_type,
                "currentTime": effective_current_time,
                "streamType": "BUFFERED",
                "autoplay": autoplay,
                "title": self.video_title,
                "media_info": media_info,
            }
            self.log.debug("CAST-LOAD", str(load_payload))

            self.confirmed_sub_id = None
            self.sub_unconfirmed = False
            self.sub_enabled_at = None
            if not media_info:
                self.registered_sub_track_ids = set()

            self.load_sub_requests_baseline = (
                self.media_server.sub_request_count if self.media_server else 0
            )
            try:
                self.mc.play_media(
                    video_url,
                    content_type,
                    title=self.video_title,
                    current_time=effective_current_time,
                    autoplay=autoplay,
                    stream_type="BUFFERED",
                    media_info=media_info or None,
                )
                self._wait_active_or_error(timeout=15.0)

                deadline = time.monotonic() + wait_timeout
                while time.monotonic() < deadline:
                    if self.cancel_token is not None and self.cancel_token.is_cancelled:
                        return False
                    if self.tracker.playing_event.wait(timeout=0.35):
                        break
                    if self.tracker.error_event.is_set():
                        break
                    try:
                        self.mc.update_status()
                    except Exception:
                        pass
            finally:
                # Reclaim any previous HLS stream directory only once the TV has transitioned off it
                if hls_stream_id is not None and self.hls_manager is not None:
                    self.hls_manager.purge_old_streams(hls_stream_id)

            if not self.tracker.playing_event.is_set():
                return False

            if (
                self.active_sub
                and self.active_sub.is_convertible
                and not self.active_sub.failed
                and not self.burned_subs
            ):
                self.activate_subtitle(self.active_sub)
            elif (
                self.active_sub is None
                and not self.burned_subs
                and self.tracker.confirmed_active_tracks
            ):
                self.verify_subtitle_state([], timeout=2.0)
            return True

    def verify_subtitle_state(self, expected_ids: list[int], timeout: float = 3.0) -> bool:
        """Wait for TV status activeTrackIds to match expected_ids, with 1 retry."""
        for attempt in range(2):
            if self.cancel_token is not None and self.cancel_token.is_cancelled:
                return False
            self.tracker.expect_active_tracks(expected_ids)
            if expected_ids:
                self.mc.enable_subtitle(expected_ids[0])
            else:
                self.mc.disable_subtitle()

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self.cancel_token is not None and self.cancel_token.is_cancelled:
                    return False
                if self.tracker.track_confirm_event.wait(timeout=0.35):
                    return True
                try:
                    self.mc.update_status()
                except Exception:
                    pass
            if attempt == 0:
                self.log.debug(
                    "SUB-VERIFY",
                    f"Attempt 1 did not confirm activeTrackIds={expected_ids} "
                    f"(TV reported {self.tracker.confirmed_active_tracks}); retrying once...",
                )
        return self.tracker.confirmed_active_tracks == expected_ids

    def activate_subtitle(self, track: SubtitleTrack | None) -> bool:
        """Enable or disable subtitle track and verify TV confirmation."""
        with self._op_lock:
            if self.burned_subs:
                self.log.info("\n[Subs] Subtitles are burned into the video stream.")
                return True
            if track is None:
                self.active_sub = None
                self.sub_enabled_at = None
                ok = self.verify_subtitle_state([], timeout=3.0)
                if ok:
                    self.confirmed_sub_id = None
                    self.sub_unconfirmed = False
                    self.log.info("\n[Subs] Confirmed Off by TV.")
                else:
                    self.sub_unconfirmed = True
                    self.log.info(
                        f"\n[Subs] [WARN] TV did not confirm disabling subtitles "
                        f"(reported activeTrackIds={self.tracker.confirmed_active_tracks})."
                    )
                return ok

            if track.is_image:
                ffmpeg_bin = shutil.which("ffmpeg")
                if self.confirm_image_burn is not None:
                    if not self.confirm_image_burn(track):
                        self.log.info("\n[Subs] Skipped image-based subtitle.")
                        return False
                    burned = (
                        run_ffmpeg_conversion(
                            ffmpeg_bin,
                            self.info.path,
                            remux_only=False,
                            copy_video_transcode_audio=False,
                            audio_ordinal=(self.active_audio.audio_ordinal if self.active_audio else 0),
                            video_stream_index=self.info.video_stream_index,
                            width=self.info.width,
                            height=self.info.height,
                            burn_sub_ordinal=track.sub_ordinal,
                            temp_dir=self.temp_dir,
                            duration_sec=self.info.duration,
                            log=self.log,
                            token=self.cancel_token,
                        )
                        if ffmpeg_bin
                        else None
                    )
                else:
                    burned = offer_image_sub_burn_cli(
                        track,
                        self.info,
                        self.active_audio,
                        ffmpeg_bin,
                        temp_dir=self.temp_dir,
                        log=self.log,
                        token=self.cancel_token,
                    )
                if burned is not None:
                    self.generated_temp_files.append(burned)
                    pos, _, _ = get_position_and_duration(self.mc, self.info.duration)
                    self.burned_subs = True
                    self.active_sub = None
                    self.confirmed_sub_id = None
                    if self.hls_manager is not None:
                        self.hls_manager.stop()
                    self.log.info("\n[Subs] Reloading video with burned-in image subtitle...")
                    self.load_video(burned, self.active_audio, current_time=pos)
                    return True
                self.log.info("\n[Subs] Skipped image-based subtitle.")
                return False

            if not track.is_convertible or track.failed or not track.vtt_path or not track.vtt_path.exists():
                self.log.info(f"\n[Subs] Subtitle #{track.track_id} ({track.label}) is unavailable.")
                return False

            # If subtitles finished extracting after initial LOAD, reload at current position so TV knows the track URL
            if not self.remote_url and track.track_id not in self.registered_sub_track_ids:
                pos, _, _ = get_position_and_duration(
                    self.mc,
                    self.info.duration,
                    hls_offset_sec=(self.hls_base_offset_sec if self.current_hls_stream_id else 0.0),
                )
                self.active_sub = track
                self.log.info(f"\n[Subs] Registering newly-extracted subtitle '{track.label}' with TV...")
                if self.current_hls_stream_id is not None and self.hls_manager is not None:
                    transcode_aac = self.audio_transcode_prefs.get(
                        self.active_audio.audio_ordinal if self.active_audio else 0, False
                    )
                    new_sid, playlist = self.hls_manager.start_stream(
                        self.active_audio,
                        transcode_to_aac=transcode_aac,
                        start_time_sec=pos,
                        token=self.cancel_token,
                    )
                    self.hls_base_offset_sec = pos
                    return self.load_video(playlist, self.active_audio, current_time=0.0, hls_stream_id=new_sid)
                return self.load_video(self.current_served_path, self.active_audio, current_time=pos)

            self.active_sub = track
            self.sub_requests_baseline = self.load_sub_requests_baseline
            self.sub_enabled_at = time.monotonic()

            confirmed = self.verify_subtitle_state([track.track_id], timeout=3.0)
            if confirmed:
                self.confirmed_sub_id = track.track_id
                self.sub_unconfirmed = False
                self.log.info(f"\n[Subs] Confirmed active on TV: {track.label} (trackId={track.track_id})")
                return True

            self.sub_enabled_at = None
            self.sub_unconfirmed = True
            self.confirmed_sub_id = (
                self.tracker.confirmed_active_tracks[0]
                if self.tracker.confirmed_active_tracks
                else None
            )
            self.log.info(
                f"\n[Subs] [WARN] TV did NOT confirm subtitle '{track.label}' (trackId={track.track_id}); "
                f"TV reported activeTrackIds={self.tracker.confirmed_active_tracks}."
            )
            if self.sub_mode == "auto":
                self._handle_sideload_failure_burn_offer(track)
            return False

    def _handle_sideload_failure_burn_offer(self, track: SubtitleTrack) -> None:
        """In auto mode, offer burn-in if TV never confirmed sideloaded WebVTT."""
        if self.burned_subs or self.remote_url:
            return
        ffmpeg_bin = shutil.which("ffmpeg")
        if self.confirm_text_burn is not None:
            if not self.confirm_text_burn(track):
                return
            burned = (
                run_ffmpeg_conversion(
                    ffmpeg_bin,
                    self.info.path,
                    remux_only=False,
                    copy_video_transcode_audio=False,
                    audio_ordinal=(self.active_audio.audio_ordinal if self.active_audio else 0),
                    video_stream_index=self.info.video_stream_index,
                    width=self.info.width,
                    height=self.info.height,
                    burn_text_sub_path=track.vtt_path,
                    temp_dir=self.temp_dir,
                    duration_sec=self.info.duration,
                    log=self.log,
                    token=self.cancel_token,
                )
                if ffmpeg_bin and track.vtt_path
                else None
            )
        else:
            burned = offer_text_sub_burn_cli(
                track,
                self.info,
                self.active_audio,
                ffmpeg_bin,
                self.temp_dir or Path(tempfile.gettempdir()),
                self.log,
                token=self.cancel_token,
            )
        if burned is not None:
            self.generated_temp_files.append(burned)
            pos, _, _ = get_position_and_duration(self.mc, self.info.duration)
            self.burned_subs = True
            self.active_sub = None
            self.confirmed_sub_id = None
            self.sub_unconfirmed = False
            if self.hls_manager is not None:
                self.hls_manager.stop()
            self.log.info("\n[Subs] Reloading video with burned-in subtitle...")
            self.load_video(burned, self.active_audio, current_time=pos)

    def check_subtitle_fetch_diagnostic(self) -> None:
        if self.sub_enabled_at is None or self.media_server is None:
            return
        if time.monotonic() - self.sub_enabled_at < 8.0:
            return
        if self.media_server.sub_request_count <= self.sub_requests_baseline:
            self.log.info(
                "\n[DIAGNOSTIC] Subtitles were enabled on the TV, but the TV NEVER requested /sub/*.vtt.\n"
                "             This usually indicates a CORS header, Content-Type (text/vtt), or receiver limitation."
            )
        self.sub_enabled_at = None

    def apply_subtitle_delay(self, delta_sec: float) -> None:
        with self._op_lock:
            if self.burned_subs:
                self.log.info("\n[Subs] Cannot shift delay on burned-in subtitles.")
                return
            new_delay = self.sub_manager.shift_delay(delta_sec)
            self.log.info(f"\n[Subs] Subtitle delay: {new_delay:+.1f}s")
            if self.active_sub and self.active_sub.is_convertible and not self.active_sub.failed:
                before_count = self.media_server.sub_request_count if self.media_server else 0
                self.mc.disable_subtitle()
                time.sleep(0.2)
                self.mc.enable_subtitle(self.active_sub.track_id)
                wait_end = time.monotonic() + 1.8
                while time.monotonic() < wait_end:
                    if self.media_server and self.media_server.sub_request_count > before_count:
                        self.log.debug("SUB", "TV re-fetched WebVTT live after delay change.")
                        self.verify_subtitle_state([self.active_sub.track_id], timeout=2.0)
                        return
                    time.sleep(0.15)
                pos, _, _ = get_position_and_duration(
                    self.mc,
                    self.info.duration,
                    hls_offset_sec=(self.hls_base_offset_sec if self.current_hls_stream_id else 0.0),
                )
                self.log.debug("SUB", "TV cached VTT in session; reloading at current position with updated delay URL.")
                if self.current_hls_stream_id is not None and self.hls_manager is not None:
                    transcode_aac = self.audio_transcode_prefs.get(
                        self.active_audio.audio_ordinal if self.active_audio else 0, False
                    )
                    new_sid, playlist = self.hls_manager.start_stream(
                        self.active_audio,
                        transcode_to_aac=transcode_aac,
                        start_time_sec=pos,
                        token=self.cancel_token,
                    )
                    self.hls_base_offset_sec = pos
                    self.load_video(playlist, self.active_audio, current_time=0.0, hls_stream_id=new_sid)
                else:
                    self.load_video(self.current_served_path, self.active_audio, current_time=pos)

    def get_position_duration_state(self) -> tuple[float, float | None, str]:
        """Return (absolute_position_sec, total_duration_sec, player_state)."""
        offset = self.hls_base_offset_sec if self.current_hls_stream_id else 0.0
        return get_position_and_duration(self.mc, self.info.duration, hls_offset_sec=offset)

    def seek_to_position(self, abs_target_sec: float) -> None:
        """Seek to absolute timestamp (restarting HLS at offset when seeking outside encoded window)."""
        with self._op_lock:
            dur = self.info.duration
            target = max(0.0, abs_target_sec)
            if dur is not None and dur > 0:
                target = min(dur, target)

            if self.current_hls_stream_id is not None and self.hls_manager is not None:
                mc_dur = getattr(getattr(self.mc, "status", None), "duration", None)
                encoded_dur = self.hls_manager.get_encoded_duration_sec(self.current_hls_stream_id)
                rel = target - self.hls_base_offset_sec
                # Chromecast clamps/ignores TYPE_SEEK on EVENT sessions where Cast duration remains -1,
                # even after FFmpeg appends #EXT-X-ENDLIST. Only use local mc.seek when Cast reports duration > 0.
                if mc_dur is not None and mc_dur > 0 and 0.0 <= rel <= max(0.0, encoded_dur - 3.0):
                    self.log.info(f"Seek (HLS buffered) -> {format_seconds(target)}")
                    self.mc.seek(rel)
                    self.mc.update_status()
                    return

                # Target is outside current HLS window -> restart HLS stream from target timestamp
                self.log.info(f"Seek (HLS jump) -> {format_seconds(target)}")
                transcode_aac = self.audio_transcode_prefs.get(
                    self.active_audio.audio_ordinal if self.active_audio else 0, False
                )
                new_sid, playlist = self.hls_manager.start_stream(
                    self.active_audio,
                    transcode_to_aac=transcode_aac,
                    start_time_sec=target,
                    token=self.cancel_token,
                    defer_purge=True,
                )
                self.hls_base_offset_sec = target
                self.load_video(playlist, self.active_audio, current_time=0.0, hls_stream_id=new_sid)
                return

            self.log.info(f"Seek -> {format_seconds(target)}")
            self.mc.seek(target)
            self.mc.update_status()

    def _determine_audio_transcode(self, target: AudioTrack) -> bool:
        if target.audio_ordinal in self.audio_transcode_prefs:
            return self.audio_transcode_prefs[target.audio_ordinal]
        transcode_aac = False
        if target.codec.lower() not in SAFE_AUDIO_CODECS:
            if self.confirm_audio_transcode is not None:
                transcode_aac = self.confirm_audio_transcode(target)
            else:
                ans = input(
                    f"\n[Audio] Track '{target.label}' uses {target.codec.upper()} "
                    "(may not play on TV). Transcode just audio to AAC (-c:a aac -ac 2)? [y/N]: "
                ).strip().lower()
                transcode_aac = (ans == "y")
        self.audio_transcode_prefs[target.audio_ordinal] = transcode_aac
        return transcode_aac

    def request_audio_switch(self, target: AudioTrack) -> bool:
        """Switch audio track (HLS restart, cached file swap, or cancel-and-replace background remux)."""
        with self._op_lock:
            if self.active_audio and target.audio_ordinal == self.active_audio.audio_ordinal:
                self.log.info(f"\n[Audio] Already playing: {target.label}")
                return True

            transcode_aac = self._determine_audio_transcode(target)

            if self.stream_mode == "hls" and self.hls_manager is not None:
                pos, _, _ = get_position_and_duration(self.mc, self.info.duration)
                abs_pos = pos + self.hls_base_offset_sec
                stream_id, playlist_path = self.hls_manager.start_stream(
                    target,
                    transcode_to_aac=transcode_aac,
                    start_time_sec=abs_pos,
                    token=self.cancel_token,
                    defer_purge=True,
                )
                self.hls_base_offset_sec = abs_pos
                prev_audio = self.active_audio
                self.active_audio = target
                self.log.info(f"\n[Audio] Switching HLS stream to {target.label} at {format_seconds(abs_pos)}...")
                ok = self.load_video(playlist_path, target, current_time=0.0, hls_stream_id=stream_id)
                if not ok:
                    self.active_audio = prev_audio
                return ok

            key = self.audio_manager.cache_key(target, transcode_aac)
            if key in self.audio_manager.cache and self.audio_manager.cache[key].exists():
                cached_path = self.audio_manager.cache[key]
                pos, _, _ = get_position_and_duration(self.mc, self.info.duration)
                prev_audio = self.active_audio
                self.active_audio = target
                self.log.info(
                    f"\n[Audio] Switching (cached {key[2].upper()}) to {target.label} at {format_seconds(pos)}..."
                )
                ok = self.load_video(cached_path, target, current_time=pos)
                if not ok:
                    self.active_audio = prev_audio
                return ok

            self.audio_manager.start_prepare_async(
                target,
                transcode_to_aac=transcode_aac,
                progress_callback=self.audio_progress_callback,
                cancel_existing=True,
            )
            self.log.info(f"\n[Audio] Preparing {target.label} ({key[2].upper()}) in background (controls stay active)...")
            return True

    def poll_pending_audio_swap(self) -> tuple[bool, str | None]:
        """Apply completed background audio swap. Returns (handled_swap, error_message)."""
        try:
            item = self.audio_manager.ready_queue.get_nowait()
        except queue.Empty:
            return False, None

        target, payload, _mode, container = item
        if target is None:
            err_msg = str(payload)
            self.log.info(f"\n[Audio] Failed preparing audio track: {err_msg}")
            return True, err_msg

        assert isinstance(payload, Path)
        with self._op_lock:
            pos, _, _ = get_position_and_duration(self.mc, self.info.duration)
            prev_audio = self.active_audio
            self.active_audio = target
            self.log.info(f"\n[Audio] Swapping to {target.label} ({container.upper()}) at {format_seconds(pos)}...")
            ok = self.load_video(payload, target, current_time=pos)
            if ok:
                self.log.info(f"[Audio] Now playing: {target.label} ({target.codec})")
                return True, None
            self.active_audio = prev_audio
            err_detail = self.tracker.last_error or "TV failed to reload audio variant"
            self.log.info(f"[Audio] Failed reloading TV with {target.label}: {err_detail}")
            return True, err_detail

    def status_summary(self) -> str:
        audio_str = (
            f"{self.active_audio.label} ({self.active_audio.codec})"
            if self.active_audio
            else "none"
        )
        if self.burned_subs:
            sub_str = "Burned-in"
        elif self.confirmed_sub_id is not None:
            trk = self.sub_manager.get_track(self.confirmed_sub_id)
            lbl = trk.label if trk else f"#{self.confirmed_sub_id}"
            delay = self.sub_manager.get_delay()
            delay_part = f" ({delay:+.1f}s)" if abs(delay) >= 1e-6 else ""
            sub_str = f"{lbl}{delay_part}"
        elif self.active_sub and self.sub_unconfirmed:
            sub_str = f"Off [TV rejected {self.active_sub.label}]"
        else:
            sub_str = "Off"
        return f"Audio: {audio_str} | Subs: {sub_str}"
