"""Thread-safe GUI session orchestrator with cooperative cancellation and serialized Cast RPCs."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import queue
import secrets
import shutil
import tempfile
import threading
import time
from typing import Any, Callable

from tvcast.cast.discovery import (
    create_chromecast,
    detach_cast_listeners,
    discover_cast_devices,
    probe_tv_port,
)
from tvcast.cast.session import PlaybackSession, get_position_and_duration
from tvcast.cast.tracker import CastEventTracker
from tvcast.concurrency import CancellationToken, CancelledError, SingleWriterExecutor
from tvcast.config import (
    DEFAULT_HTTP_PORT,
    DEFAULT_MAX_BITRATE_MBPS,
    SAFE_AUDIO_CODECS,
    SAFE_PIX_FMTS,
    SAFE_VIDEO_CODECS,
)
from tvcast.logging_utils import (
    VerboseLogger,
    create_session_log_file,
    create_work_temp_dir,
    format_seconds,
    get_free_disk_bytes,
    normalize_source_input,
    remove_work_temp_dir,
)
from tvcast.media.audio import AudioManager
from tvcast.media.ffmpeg import run_ffmpeg_conversion
from tvcast.media.hls import HlsStreamManager
from tvcast.media.probe import assess_compatibility, inspect_media
from tvcast.media.subtitles import SubtitleManager
from tvcast.models import (
    AudioTrack,
    CastDeviceInfo,
    CompatibilityReport,
    MediaInfo,
    SessionState,
    SubtitleTrack,
)
from tvcast.network import check_windows_networking, get_local_ip_for_target
from tvcast.power import SleepInhibitor
from tvcast.server.http_server import MediaServer
from tvcast.server.remote import build_remote_state_from_session


@dataclass
class CastStartRequest:
    """Immutable configuration snapshot captured when the user clicks Cast to TV."""

    device: CastDeviceInfo
    port: int
    audio: AudioTrack | None
    subtitle: SubtitleTrack | None
    container_pref: str = "auto"
    stream_mode: str = "file"
    direct_stream: bool = False
    burn_image_sub: bool = False
    transcode_initial_audio: bool = False
    video_transcode_mode: str = "as_is"  # "as_is", "remux", "copy_aac", "full"
    max_bitrate_mbps: float = DEFAULT_MAX_BITRATE_MBPS


@dataclass
class PromptRequest:
    """Thread-safe UI confirmation request marshaled onto the Tkinter main thread."""

    title: str
    message: str
    result_event: threading.Event
    accepted: bool = False


class CastController:
    """Manages discovery, inspection, prep, Cast connection reuse, and serialized playback commands."""

    def __init__(
        self,
        temp_dir: Path | None = None,
        state_file: Path | None = None,
        log_dir: Path | None = None,
        sleep_inhibitor: SleepInhibitor | None = None,
    ) -> None:
        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.log_file_path = create_session_log_file(prefix="tvcast_gui", base_dir=log_dir)
        self.log = VerboseLogger(
            verbose=False,
            sink=self._on_log_message,
            print_to_stdout=False,
            log_file=self.log_file_path,
        )
        self.sleep_inhibitor = sleep_inhibitor or SleepInhibitor(log=self.log)
        self.state_file = state_file or (Path.cwd() / ".cast_state.json")

        self._owns_temp_dir = temp_dir is None
        self.temp_dir = temp_dir if temp_dir is not None else create_work_temp_dir("cast_gui_")
        self.extra_temp_files: list[Path] = []
        self._state_lock = threading.Lock()

        self.state = SessionState.IDLE
        self.media_info: MediaInfo | None = None
        self.compat_report: CompatibilityReport | None = None
        self.source_str: str = ""
        self.source_is_remote: bool = False
        self.inspected_source_raw: str = ""

        self.discovered_devices: list[CastDeviceInfo] = []
        self.browser: Any = None
        self.active_cast: Any = None
        self._active_device_key: tuple[str, int, Any] | None = None

        self.media_server: MediaServer | None = None
        self.sub_manager: SubtitleManager | None = None
        self.audio_manager: AudioManager | None = None
        self.hls_manager: HlsStreamManager | None = None
        self.session: PlaybackSession | None = None
        self.tracker: CastEventTracker | None = None

        self._inspect_token: CancellationToken | None = None
        self._session_token: CancellationToken | None = None
        self._cast_generation = 0
        self._audio_swap_in_flight = False
        self._closing = False
        self._last_status_poll = 0.0
        self._last_known_pos = 0.0
        self.remote_token: str = secrets.token_urlsafe(6)
        self._remote_volume: float = 0.5
        self._remote_muted: bool = False

        # Optimistic seek target lock prevents slider/time snapping back while TV loads the new position
        self._seek_lock = threading.Lock()
        self._seek_seq = 0
        self._pending_seek_target: float | None = None
        self._pending_seek_origin: float = 0.0
        self._pending_seek_deadline: float = 0.0
        self._pending_seek_done_at: float | None = None
        self._pending_seek_status_ts: Any = None
        self._seek_in_flight = False

        self._cast_actor = SingleWriterExecutor(name="gui-cast-actor")

    def _on_log_message(self, msg: str) -> None:
        cleaned = msg.strip("\n")
        if cleaned:
            self.ui_queue.put(("log", cleaned))

    def set_verbose(self, enabled: bool) -> None:
        self.log.verbose = bool(enabled)

    def run_startup_network_check(self, port: int = DEFAULT_HTTP_PORT) -> None:
        def worker() -> None:
            try:
                check_windows_networking(port, self.log, emit_header=False)
            except Exception as err:
                self.log.debug("NET", f"Startup network check failed: {err}")

        threading.Thread(target=worker, name="gui-net-check", daemon=True).start()

    def ask_on_ui_thread(self, title: str, message: str) -> bool:
        """Synchronously ask a yes/no question by marshaling onto the Tkinter main thread."""
        if self._closing:
            return False
        req = PromptRequest(title=title, message=message, result_event=threading.Event())
        self.ui_queue.put(("prompt_request", req))
        while not self._closing:
            if req.result_event.wait(timeout=0.25):
                return req.accepted
        return False

    def load_last_tv_ip(self) -> str:
        try:
            if self.state_file.is_file():
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                return str(data.get("last_tv_ip", "") or "").strip()
        except Exception:
            pass
        return ""

    def save_last_tv_ip(self, host: str) -> None:
        if not host:
            return
        try:
            data = {}
            if self.state_file.is_file():
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
            data["last_tv_ip"] = host
            self.state_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def discover_tvs(self, timeout: float = 8.0) -> None:
        self.log.info("Discovering Chromecast / Google TV devices...")

        def worker() -> None:
            try:
                old_browser = self.browser
                devices, browser = discover_cast_devices(None, timeout, self.log)
                if not devices:
                    last_ip = self.load_last_tv_ip()
                    if last_ip and probe_tv_port(last_ip, 8009, timeout=1.5):
                        fallback_devs, _ = discover_cast_devices(last_ip, timeout, self.log)
                        if fallback_devs:
                            fallback_devs[0].friendly_name = "Last Known TV"
                            devices = fallback_devs
                            self.log.info(
                                f"mDNS found no TVs; direct probe to last TV IP {last_ip}:8009 succeeded."
                            )
                if old_browser is not None:
                    try:
                        old_browser.stop_discovery()
                    except Exception:
                        pass
                self.browser = browser
                self.discovered_devices = devices
                if devices:
                    self.save_last_tv_ip(devices[0].host)
                self.ui_queue.put(("discover_done", devices))
            except Exception as err:
                self.log.info(f"Discovery error: {err}")

        threading.Thread(target=worker, name="gui-discover", daemon=True).start()

    def needs_inspection(self, raw_source: str) -> bool:
        normalized, _ = normalize_source_input(raw_source)
        return self.media_info is None or normalized != self.source_str

    def inspect_source(
        self,
        raw_source: str,
        after_inspect: Callable[[MediaInfo, CompatibilityReport], None] | None = None,
    ) -> bool:
        """Validate source and run ffprobe asynchronously with cooperative cancellation."""
        normalized, is_remote = normalize_source_input(raw_source)
        if not normalized:
            self.ui_queue.put(("warn", ("No Video Source", "Paste a video file path or URL, or click Browse File.")))
            return False
        if not is_remote and not Path(normalized).is_file():
            self.ui_queue.put(("error", ("File Not Found", f"Video file not found:\n{normalized}")))
            return False

        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin:
            self.ui_queue.put((
                "error",
                ("ffprobe Missing", "ffprobe (FFmpeg) is not installed on PATH.\nInstall with: winget install Gyan.FFmpeg"),
            ))
            return False

        if self._inspect_token is not None:
            self._inspect_token.cancel()
        token = CancellationToken()
        self._inspect_token = token

        self.source_str = normalized
        self.source_is_remote = is_remote
        self.inspected_source_raw = raw_source
        self.state = SessionState.INSPECTING

        def worker() -> None:
            try:
                target: Path | str = normalized if is_remote else Path(normalized).resolve()
                info = inspect_media(target, ffprobe_bin, self.log, token=token)
                if token.is_cancelled or self._closing:
                    return
                report = assess_compatibility(info)
                self.media_info = info
                self.compat_report = report
                if self.state == SessionState.INSPECTING:
                    self.state = SessionState.IDLE
                self.ui_queue.put(("inspect_done", (info, report)))
                if after_inspect is not None and not token.is_cancelled and not self._closing:
                    self.ui_queue.put(("chain_cast", after_inspect))
            except CancelledError:
                self.log.debug("INSPECT", "Cancelled superseded inspection.")
            except Exception as err:
                if not token.is_cancelled and not self._closing:
                    self.log.info(f"[Inspect Error] {err}")
                    self.log.debug("INSPECT-ERR", repr(err))
                    self.state = SessionState.ERROR
                    self.ui_queue.put(("inspect_err", str(err)))

        threading.Thread(target=worker, name="gui-inspect", daemon=True).start()
        return True

    def _ensure_temp_dir_space(self, video_path: Path) -> None:
        """Relocate owned session temp dir onto a roomier drive (e.g. source drive) if current drive is low."""
        if not self._owns_temp_dir or not video_path.exists():
            return
        try:
            vsize = video_path.stat().st_size
        except OSError:
            vsize = 0
        needed = max(4 * 1024**3, int(vsize * 1.5))
        cur_free = get_free_disk_bytes(self.temp_dir)
        if cur_free >= needed:
            return
        cand_dir = create_work_temp_dir("cast_gui_", preferred_paths=(video_path,), min_free_bytes=needed)
        cand_free = get_free_disk_bytes(cand_dir)
        if cand_free > cur_free:
            old_dir = self.temp_dir
            self.temp_dir = cand_dir
            remove_work_temp_dir(old_dir)
            self.log.info(
                f"[Storage] Using {cand_dir} ({cand_free / (1024**3):.1f} GB free) for temporary streams."
            )
        else:
            remove_work_temp_dir(cand_dir)

    def _teardown_resources(
        self,
        *,
        stop_playback: bool,
        disconnect_cast: bool,
        stop_server: bool,
        cast_obj: Any,
        tracker: Any,
        server_obj: MediaServer | None,
        temp_files_to_purge: list[Path] = (),
    ) -> None:
        if cast_obj is not None and tracker is not None:
            detach_cast_listeners(cast_obj, getattr(cast_obj, "media_controller", None), tracker)
        if stop_playback and cast_obj is not None:
            try:
                mc = cast_obj.media_controller
                sid = getattr(getattr(mc, "status", None), "media_session_id", None)
                if sid is not None:
                    mc.stop()
            except Exception:
                pass
        if disconnect_cast and cast_obj is not None:
            try:
                cast_obj.disconnect(timeout=3)
            except Exception:
                pass
        if stop_server and server_obj is not None:
            try:
                server_obj.stop()
            except Exception:
                pass
        for tf in temp_files_to_purge:
            try:
                if tf.exists():
                    tf.unlink(missing_ok=True)
            except OSError:
                pass

    def stop_cast(
        self,
        *,
        disconnect_tv: bool = True,
        stop_playback: bool = True,
        stop_server: bool | None = None,
        blocking: bool = False,
    ) -> None:
        """Cancel active tasks immediately and tear down Cast/server off the UI thread."""
        should_stop_server = disconnect_tv if stop_server is None else stop_server
        self._cast_generation += 1
        if self._session_token is not None:
            self._session_token.cancel()
            self._session_token = None

        if self.hls_manager is not None:
            self.hls_manager.stop(purge_files=True)
            self.hls_manager = None

        files_to_purge = list(self.extra_temp_files)
        self.extra_temp_files.clear()
        if self.audio_manager is not None:
            files_to_purge.extend(self.audio_manager.cache.values())
            self.audio_manager.cache.clear()
            self.audio_manager.cancel()
            self.audio_manager = None

        self._audio_swap_in_flight = False
        self._clear_pending_seek()
        old_session = self.session
        if old_session is not None:
            files_to_purge.extend(old_session.generated_temp_files)
            old_session.generated_temp_files.clear()

        cast_obj = self.active_cast
        tracker_obj = self.tracker
        server_obj = self.media_server if should_stop_server else None

        if disconnect_tv:
            self.active_cast = None
            self._active_device_key = None
            if should_stop_server:
                self.media_server = None
            self.sleep_inhibitor.release(reason="stop_cast")
        self.tracker = None
        self.session = None
        self.sub_manager = None
        self.state = SessionState.IDLE

        def cleanup() -> None:
            self._teardown_resources(
                stop_playback=stop_playback,
                disconnect_cast=disconnect_tv,
                stop_server=should_stop_server,
                cast_obj=cast_obj,
                tracker=tracker_obj,
                server_obj=server_obj,
                temp_files_to_purge=files_to_purge,
            )

        if blocking:
            cleanup()
        else:
            threading.Thread(target=cleanup, name="gui-stop-cleanup", daemon=True).start()

    @staticmethod
    def _device_key(dev: CastDeviceInfo) -> tuple[str, int, Any]:
        return (dev.host, dev.port, dev.uuid)

    def start_cast(self, req: CastStartRequest) -> None:
        """Prepare media and start casting on a cancellable background worker."""
        if self.media_info is None:
            return

        info = self.media_info
        chosen_audio = req.audio
        chosen_sub = None if req.burn_image_sub else req.subtitle
        ffmpeg_bin = shutil.which("ffmpeg")

        target_key = self._device_key(req.device)
        same_live_tv = (
            self.active_cast is not None
            and self._active_device_key == target_key
            and getattr(self.active_cast.socket_client, "is_connected", False)
            and self.active_cast.socket_client.is_alive()
        )

        reuse_idle_server = (
            not same_live_tv
            and self.active_cast is None
            and self.media_server is not None
            and self.media_server.port == req.port
        )

        # Cancel previous session prep/streaming, preserving live TV socket if same device
        # Skip async mc.stop() when switching videos on the same live TV so it cannot race play_media()
        self.stop_cast(
            disconnect_tv=not same_live_tv,
            stop_playback=not same_live_tv,
            stop_server=(not same_live_tv and not reuse_idle_server),
            blocking=False,
        )
        if not info.is_remote:
            self._ensure_temp_dir_space(info.path)

        self._cast_generation += 1
        gen = self._cast_generation
        token = CancellationToken()
        self._session_token = token
        self.state = SessionState.PREPARING
        self.sleep_inhibitor.acquire(reason="preparing playback")
        self.log.info(f"Preparing playback for {req.device.display_label} (port {req.port})...")

        def is_stale() -> bool:
            return self._closing or token.is_cancelled or gen != self._cast_generation

        def worker() -> None:
            srv: MediaServer | None = self.media_server if (same_live_tv or reuse_idle_server) else None
            created_new_cast = False
            cast_obj = self.active_cast if same_live_tv else None
            try:
                if is_stale():
                    return

                if cast_obj is None:
                    cast_port = req.device.port or 8009
                    if not probe_tv_port(req.device.host, cast_port, timeout=3.0):
                        if is_stale():
                            return
                        local_ip = get_local_ip_for_target(req.device.host)
                        self.log.info(f"[Connect] TV unreachable at {req.device.host}:{cast_port} (from {local_ip}).")
                        self.ui_queue.put((
                            "cast_failed",
                            f"Cannot reach TV at {req.device.host}:{cast_port} (from {local_ip}).\n\n"
                            "If your router/hotspot assigned a new IP to the TV, click 'Discover TVs' "
                            "and clear the manual 'or IP:' box if an old IP is still entered.",
                        ))
                        self.state = SessionState.ERROR
                        self.sleep_inhibitor.release(reason="tv unreachable")
                        return

                burned_subs = False
                video_transcoded = False
                served_path = info.path

                if not info.is_remote:
                    if req.burn_image_sub and req.subtitle and req.subtitle.is_image and ffmpeg_bin:
                        self.ui_queue.put(("log", "Burning in image subtitle & transcoding (this may take a while)..."))
                        served_path = run_ffmpeg_conversion(
                            ffmpeg_bin,
                            info.path,
                            remux_only=False,
                            copy_video_transcode_audio=False,
                            audio_ordinal=(chosen_audio.audio_ordinal if chosen_audio else 0),
                            video_stream_index=info.video_stream_index,
                            width=info.width,
                            height=info.height,
                            burn_sub_ordinal=req.subtitle.sub_ordinal,
                            temp_dir=self.temp_dir,
                            duration_sec=info.duration,
                            max_bitrate_mbps=req.max_bitrate_mbps,
                            progress_callback=lambda pct, lbl: self.ui_queue.put(("remux_progress", (pct, lbl))),
                            log=self.log,
                            token=token,
                        )
                        self.extra_temp_files.append(served_path)
                        burned_subs = True
                        video_transcoded = True
                        self.ui_queue.put(("burned_subs_active", None))
                    elif req.video_transcode_mode == "full" and req.stream_mode == "hls":
                        # Live HLS handles H.264 transcoding on the fly without blocking upfront
                        video_transcoded = True
                    elif req.video_transcode_mode in ("remux", "copy_aac", "full") and ffmpeg_bin:
                        served_path = run_ffmpeg_conversion(
                            ffmpeg_bin,
                            info.path,
                            remux_only=(req.video_transcode_mode == "remux"),
                            copy_video_transcode_audio=(req.video_transcode_mode == "copy_aac"),
                            audio_ordinal=(chosen_audio.audio_ordinal if chosen_audio else 0),
                            video_stream_index=info.video_stream_index,
                            width=info.width,
                            height=info.height,
                            temp_dir=self.temp_dir,
                            duration_sec=info.duration,
                            max_bitrate_mbps=req.max_bitrate_mbps,
                            progress_callback=lambda pct, lbl: self.ui_queue.put(("remux_progress", (pct, lbl))),
                            log=self.log,
                            token=token,
                        )
                        self.extra_temp_files.append(served_path)
                        video_transcoded = req.video_transcode_mode == "full"

                if is_stale():
                    return

                sub_mgr = SubtitleManager(
                    info.path,
                    [] if info.is_remote else info.subtitle_tracks,
                    self.temp_dir,
                    ffmpeg_bin,
                    self.log,
                )
                audio_mgr = AudioManager(
                    info.path,
                    info,
                    self.temp_dir,
                    ffmpeg_bin,
                    self.log,
                    container_pref=req.container_pref,
                    force_video_transcode=video_transcoded,
                    max_bitrate_mbps=req.max_bitrate_mbps,
                )
                hls_mgr = (
                    HlsStreamManager(
                        info.path,
                        info,
                        self.temp_dir,
                        ffmpeg_bin,
                        self.log,
                        force_video_transcode=video_transcoded,
                        max_bitrate_mbps=req.max_bitrate_mbps,
                    )
                    if (not info.is_remote and req.stream_mode == "hls")
                    else None
                )

                self.sub_manager = sub_mgr
                self.audio_manager = audio_mgr
                self.hls_manager = hls_mgr

                sub_thread = None
                if not burned_subs and not info.is_remote and info.subtitle_tracks:
                    sub_thread = sub_mgr.start_background_conversion(
                        priority_track_id=(chosen_sub.track_id if chosen_sub else None),
                        token=token,
                    )

                def on_prog(pct: int, label: str) -> None:
                    if not is_stale():
                        self.ui_queue.put(("remux_progress", (pct, label)))

                hls_stream_id: str | None = None
                actual_served = served_path
                need_variant = (
                    not info.is_remote
                    and not burned_subs
                    and actual_served == info.path
                    and chosen_audio is not None
                    and req.stream_mode == "file"
                    and not (req.direct_stream and chosen_audio.is_default and req.container_pref == "auto")
                    and (len(info.audio_tracks) > 1 or req.container_pref != "auto")
                )

                if not info.is_remote and not burned_subs and req.stream_mode == "hls" and hls_mgr is not None and actual_served == info.path:
                    self.ui_queue.put(("remux_progress", (15, "Starting HLS stream")))
                    hls_stream_id, actual_served = hls_mgr.start_stream(
                        chosen_audio,
                        transcode_to_aac=req.transcode_initial_audio,
                        start_time_sec=0.0,
                        token=token,
                    )
                    self.ui_queue.put(("remux_progress", (100, chosen_audio.label if chosen_audio else "HLS")))
                elif need_variant and chosen_audio is not None:
                    self.ui_queue.put(("remux_progress", (0, chosen_audio.label)))
                    actual_served = audio_mgr.build_variant_sync(
                        chosen_audio,
                        transcode_to_aac=req.transcode_initial_audio,
                        progress_callback=on_prog,
                        token=token,
                    )
                    var_start = audio_mgr.get_variant_start_time(actual_served)
                    if abs(info.start_time - var_start) > 0.05:
                        sub_mgr.set_timestamp_compensation(var_start - info.start_time)

                # Only block LOAD for subtitle extraction if a subtitle track was actually requested upfront
                if sub_thread is not None and chosen_sub is not None and sub_thread.is_alive() and not is_stale():
                    sub_thread.join(timeout=15.0)
                if is_stale():
                    return

                if cast_obj is None:
                    cast_port = req.device.port or 8009
                    self.log.debug("CAST", f"Connecting to {req.device.host}:{cast_port}...")
                    cast_obj = create_chromecast(req.device, self.browser)
                    created_new_cast = True
                    cast_obj.wait(timeout=10)
                    if cast_obj.status is None and not getattr(cast_obj.socket_client, "is_connected", False):
                        raise RuntimeError(
                            f"Could not connect to TV at {req.device.host}:{cast_port}. "
                            "Verify the TV is powered on and on the same network."
                        )
                    # Allow SocketClient to keep retrying across the 15s grace window after initial connect
                    if getattr(cast_obj, "socket_client", None) is not None:
                        cast_obj.socket_client.tries = None
                    self.log.debug("CAST", f"Connected to {req.device.host}:{cast_port}")

                if is_stale():
                    if created_new_cast:
                        try:
                            cast_obj.disconnect(timeout=2)
                        except Exception:
                            pass
                    return

                tv_ip = cast_obj.cast_info.host
                laptop_ip = get_local_ip_for_target(tv_ip)

                # Keep MediaServer running for playback media and Phone Remote endpoints
                if srv is None:
                    srv = MediaServer(
                        None if info.is_remote else actual_served,
                        req.port,
                        self.log,
                        subtitle_manager=(None if info.is_remote else sub_mgr),
                        hls_root=(hls_mgr.hls_root if hls_mgr and not info.is_remote else None),
                        remote_get_state=self.get_remote_state,
                        remote_dispatch_command=self.dispatch_remote_command,
                        remote_token=self.remote_token,
                    )
                    srv.start()
                else:
                    srv.reset_request_stats()
                    srv.set_subtitle_manager(None if info.is_remote else sub_mgr)
                    srv.set_hls_root(hls_mgr.hls_root if hls_mgr and not info.is_remote else None)
                    if not info.is_remote:
                        srv.register_video_variant("default", actual_served)

                self.active_cast = cast_obj
                self._active_device_key = target_key
                self.save_last_tv_ip(tv_ip)
                self.media_server = srv

                tracker = CastEventTracker(self.log, sleep_inhibitor=self.sleep_inhibitor)
                cast_obj.register_status_listener(tracker)
                cast_obj.register_connection_listener(tracker)
                cast_obj.register_launch_error_listener(tracker)
                mc = cast_obj.media_controller
                mc.register_status_listener(tracker)
                self.tracker = tracker

                session = PlaybackSession(
                    mc=mc,
                    media_server=srv,
                    tracker=tracker,
                    info=info,
                    sub_manager=sub_mgr,
                    audio_manager=audio_mgr,
                    laptop_ip=laptop_ip,
                    port=(srv.port if srv else req.port),
                    video_title=(info.path.stem or "Stream"),
                    active_audio=chosen_audio,
                    active_sub=chosen_sub,
                    burned_subs=burned_subs,
                    log=self.log,
                    sub_mode="auto",
                    stream_mode=req.stream_mode,
                    hls_manager=hls_mgr,
                    temp_dir=self.temp_dir,
                    remote_url=(info.source_url if info.is_remote else None),
                    confirm_audio_transcode=lambda trk: self.ask_on_ui_thread(
                        "Audio Codec Compatibility",
                        f"Audio track '{trk.label}' uses {trk.codec.upper()}, which some TVs don't decode.\n\n"
                        "Transcode just this audio track to AAC (-c:a aac -ac 2)?\n"
                        "(Choose No to copy the original audio stream as-is.)",
                    ),
                    confirm_image_burn=lambda trk: self.ask_on_ui_thread(
                        "Image Subtitle Burn-In",
                        f"Subtitle '{trk.label}' is image-based ({trk.codec}) and cannot be shown as a live text track.\n\n"
                        "Burn it into the video via full H.264 re-encode?",
                    ),
                    confirm_text_burn=lambda trk: self.ask_on_ui_thread(
                        "Subtitle Burn-In Fallback",
                        f"TV did not accept sideloaded subtitle '{trk.label}'.\n\n"
                        "Burn it into the video via full H.264 re-encode?",
                    ),
                    audio_progress_callback=on_prog,
                    cancel_token=token,
                )
                if chosen_audio is not None:
                    session.audio_transcode_prefs[chosen_audio.audio_ordinal] = req.transcode_initial_audio
                self.session = session
                self.state = SessionState.LOADING

                load_fut = self._cast_actor.submit(
                    session.load_video,
                    actual_served,
                    chosen_audio,
                    current_time=None,
                    wait_timeout=25.0,
                    hls_stream_id=hls_stream_id,
                )
                ok = bool(load_fut.result())

                if is_stale():
                    return

                if not ok:
                    self.state = SessionState.ERROR
                    if not info.is_remote and srv is not None and not srv.first_request_event.is_set():
                        msg = (
                            f"TV never requested the video URL on port {srv.port}.\n"
                            "This points to a Windows Firewall or network isolation problem."
                        )
                    else:
                        msg = f"Playback failed on TV ({tracker.last_error or 'unsupported format/codec'})."
                    self._emit_cast_failure(msg)
                    return

                self.state = SessionState.PLAYING
                cast_status = getattr(cast_obj, "status", None)
                vol = getattr(cast_status, "volume_level", None)
                muted = getattr(cast_status, "volume_muted", None)
                if vol is not None:
                    self._remote_volume = float(vol)
                if muted is not None:
                    self._remote_muted = bool(muted)
                self.log.debug(
                    "REMOTE",
                    f"Phone Remote URL: http://{laptop_ip}:{srv.port}/remote?token={srv.remote_token or self.remote_token}",
                )
                self.ui_queue.put(("cast_ready", (vol, muted)))
            except CancelledError:
                self.log.debug("CAST", "Cancelled cast preparation.")
            except Exception as err:
                if not is_stale():
                    self.state = SessionState.ERROR
                    self._emit_cast_failure(str(err), err=err)
                elif created_new_cast and cast_obj is not None:
                    self.log.debug("CAST-ERR", f"Ignored stale cast failure: {err!r}")
                    try:
                        cast_obj.disconnect(timeout=2)
                    except Exception:
                        pass

        threading.Thread(target=worker, name="gui-cast-start", daemon=True).start()

    def select_audio(self, target: AudioTrack, transcode_aac: bool) -> None:
        """Switch audio immediately using latest-wins cancellation (never rejects as busy)."""
        sess = self.session
        audio_mgr = self.audio_manager
        if sess is None or audio_mgr is None or self.source_is_remote:
            return
        if sess.active_audio and target.audio_ordinal == sess.active_audio.audio_ordinal:
            return

        sess.audio_transcode_prefs[target.audio_ordinal] = transcode_aac
        gen = self._cast_generation

        if sess.stream_mode == "hls":
            self._audio_swap_in_flight = True
            self.ui_queue.put(("remux_progress", (20, f"HLS {target.label}")))

            def hls_swap() -> None:
                try:
                    if gen != self._cast_generation or self._closing:
                        return
                    ok = sess.request_audio_switch(target)
                    if gen == self._cast_generation:
                        if ok:
                            self.ui_queue.put(("remux_done", target.label))
                        else:
                            self.ui_queue.put(("remux_err", (sess.active_audio, "TV failed switching HLS audio")))
                except Exception as err:
                    if gen == self._cast_generation:
                        self.ui_queue.put(("remux_err", (sess.active_audio, str(err))))
                finally:
                    self._audio_swap_in_flight = False

            self._cast_actor.submit(hls_swap)
            return

        key = audio_mgr.cache_key(target, transcode_aac)
        if key in audio_mgr.cache and audio_mgr.cache[key].exists():
            self._audio_swap_in_flight = True
            self.ui_queue.put(("remux_progress", (100, target.label)))

            def cached_swap() -> None:
                try:
                    if gen != self._cast_generation or self._closing:
                        return
                    ok = sess.request_audio_switch(target)
                    if gen == self._cast_generation:
                        if ok:
                            self.ui_queue.put(("remux_done", target.label))
                        else:
                            self.ui_queue.put(("remux_err", (sess.active_audio, "TV failed loading cached audio")))
                finally:
                    self._audio_swap_in_flight = False

            self._cast_actor.submit(cached_swap)
            return

        self.ui_queue.put(("remux_progress", (0, target.label)))
        audio_mgr.start_prepare_async(
            target,
            transcode_to_aac=transcode_aac,
            progress_callback=sess.audio_progress_callback,
            cancel_existing=True,
        )

    def _submit_cast_action(self, label: str, fn: Callable[[], None]) -> None:
        def wrapped() -> None:
            try:
                fn()
            except CancelledError:
                self.log.debug("CONTROL", f"Cancelled action: {label}")
            except Exception as err:
                self.log.info(f"[Control Error] {label}: {err}")
                self.log.debug("CONTROL-ERR", f"{label}: {err!r}")

        self._cast_actor.submit(wrapped)

    def select_subtitle(self, target: SubtitleTrack | None) -> None:
        sess = self.session
        if sess is None or self.source_is_remote:
            return
        gen = self._cast_generation

        def task() -> None:
            if gen != self._cast_generation or self._closing:
                return
            ok = sess.activate_subtitle(target)
            if gen != self._cast_generation:
                return
            if sess.burned_subs:
                self.ui_queue.put(("burned_subs_active", None))
            elif not ok:
                self.ui_queue.put(("sub_revert", sess.confirmed_sub_id))

        self._submit_cast_action("subtitle", task)

    def shift_sub_delay(self, delta_sec: float) -> None:
        sess = self.session
        sub_mgr = self.sub_manager
        if sess is None or sub_mgr is None:
            return
        gen = self._cast_generation

        def task() -> None:
            if gen != self._cast_generation or self._closing:
                return
            sess.apply_subtitle_delay(delta_sec)
            if gen == self._cast_generation:
                self.ui_queue.put(("sub_delay", sub_mgr.get_delay()))

        self._submit_cast_action("subtitle delay", task)

    def toggle_play_pause(self) -> None:
        sess = self.session
        if sess is None:
            return
        gen = self._cast_generation

        def task() -> None:
            if gen != self._cast_generation or self._closing:
                return
            _, _, state = sess.get_position_duration_state()
            if state in ("PLAYING", "BUFFERING"):
                self.log.info("[Control] Pausing playback...")
                sess.mc.pause()
            else:
                self.log.info("[Control] Resuming playback...")
                sess.mc.play()
            sess.mc.update_status()

        self._submit_cast_action("play/pause", task)

    def _clear_pending_seek(self) -> None:
        with self._seek_lock:
            self._seek_seq += 1
            self._pending_seek_target = None
            self._seek_in_flight = False
            self._pending_seek_done_at = None

    def get_pending_seek_target(self) -> float | None:
        with self._seek_lock:
            return self._pending_seek_target

    def _begin_seek(self, *, target_sec: float | None = None, delta_sec: float | None = None) -> None:
        sess = self.session
        if sess is None:
            return
        gen = self._cast_generation
        label = f"seek {delta_sec:+.0f}s" if delta_sec is not None else "seek"

        with self._seek_lock:
            base_pos, dur, _ = sess.get_position_duration_state()
            if dur is None and self.media_info is not None:
                dur = self.media_info.duration
            if delta_sec is not None:
                anchor = self._pending_seek_target if self._pending_seek_target is not None else base_pos
                raw_target = anchor + float(delta_sec)
            else:
                raw_target = float(target_sec or 0.0)

            clamped = max(0.0, raw_target)
            if dur is not None and dur > 0:
                clamped = min(dur, clamped)

            # Preserve the pre-burst origin if user is rapidly stepping while a seek is already pending
            if self._pending_seek_target is None:
                self._pending_seek_origin = base_pos
            self._seek_seq += 1
            seq = self._seek_seq
            self._pending_seek_target = clamped
            self._pending_seek_deadline = time.monotonic() + 18.0
            self._pending_seek_done_at = None
            self._seek_in_flight = True
            self._pending_seek_status_ts = getattr(getattr(sess.mc, "status", None), "last_updated", None)

        def task() -> None:
            if gen != self._cast_generation or self._closing:
                return
            with self._seek_lock:
                # Latest-wins coalescing: skip older queued seeks superseded by a newer target
                if seq != self._seek_seq:
                    return
                target_now = self._pending_seek_target
            if target_now is None:
                return
            try:
                sess.seek_to_position(target_now)
            except Exception as err:
                self.log.info(f"[Seek Error] {err}")
                self.log.debug("SEEK-ERR", repr(err))
                with self._seek_lock:
                    if seq == self._seek_seq:
                        self._pending_seek_target = None
                        self._seek_in_flight = False
                        self._pending_seek_done_at = None
                raise
            finally:
                with self._seek_lock:
                    if seq == self._seek_seq:
                        self._seek_in_flight = False
                        if self._pending_seek_done_at is None:
                            self._pending_seek_done_at = time.monotonic()

        self._submit_cast_action(label, task)

    def seek_to(self, target_sec: float) -> None:
        self._begin_seek(target_sec=target_sec)

    def seek_relative(self, delta_sec: float) -> None:
        self._begin_seek(delta_sec=delta_sec)

    def set_volume(self, level_pct: float) -> None:
        cast_obj = self.active_cast
        if cast_obj is None:
            return
        level = max(0.0, min(1.0, float(level_pct) / 100.0))
        self._remote_volume = level

        def task() -> None:
            cast_obj.set_volume(level)

        self._submit_cast_action("volume", task)

    def set_muted(self, muted: bool) -> None:
        cast_obj = self.active_cast
        if cast_obj is None:
            return
        self._remote_muted = bool(muted)

        def task() -> None:
            cast_obj.set_volume_muted(bool(muted))

        self._submit_cast_action("mute", task)

    def ensure_remote_server(self, preferred_port: int = DEFAULT_HTTP_PORT) -> MediaServer:
        """Return the running MediaServer (starting a remote-only one if needed)."""
        if self.media_server is not None:
            return self.media_server
        self.log.debug("REMOTE", f"Starting standalone remote HTTP server on port {preferred_port}...")
        srv = MediaServer(
            None,
            preferred_port,
            self.log,
            remote_get_state=self.get_remote_state,
            remote_dispatch_command=self.dispatch_remote_command,
            remote_token=self.remote_token,
        )
        srv.start()
        self.media_server = srv
        return srv

    def get_remote_url(self, preferred_port: int = DEFAULT_HTTP_PORT, target_ip: str | None = None) -> str:
        """Build the authenticated Phone Remote LAN URL, starting the HTTP server if idle."""
        srv = self.ensure_remote_server(preferred_port)
        hint_ip = target_ip
        if not hint_ip and self.active_cast is not None:
            hint_ip = getattr(getattr(self.active_cast, "cast_info", None), "host", None)
        if not hint_ip and self.discovered_devices:
            hint_ip = self.discovered_devices[0].host
        if not hint_ip:
            hint_ip = self.load_last_tv_ip() or None
        lan_ip = get_local_ip_for_target(hint_ip)
        token = srv.remote_token or self.remote_token
        url = f"http://{lan_ip}:{srv.port}/remote?token={token}"
        self.log.debug("REMOTE", f"Generated Phone Remote URL: {url} (hint_ip={hint_ip})")
        return url

    def get_remote_state(self) -> dict[str, Any]:
        """Thread-safe JSON playback snapshot for the offline mobile web remote."""
        payload, vol, muted = build_remote_state_from_session(
            session=self.session,
            media_info=self.media_info,
            cast_obj=self.active_cast,
            fallback_state=self.state.value,
            pending_seek_target=self.get_pending_seek_target(),
            last_known_pos=self._last_known_pos,
            cached_volume=self._remote_volume,
            cached_muted=self._remote_muted,
        )
        self._remote_volume = vol
        self._remote_muted = muted
        return payload

    def dispatch_remote_command(self, action: str, payload: dict[str, Any]) -> None:
        """Route mobile remote POST actions through serialized CastController methods."""
        if action == "toggle":
            self.log.debug("REMOTE", "Dispatching toggle play/pause from phone.")
            self.toggle_play_pause()
            return
        if action == "seek":
            if "delta" in payload and payload["delta"] is not None:
                try:
                    delta = float(payload["delta"])
                except (TypeError, ValueError) as err:
                    raise ValueError("invalid seek delta") from err
                self.log.info(f"[Remote] Seek {delta:+.0f}s")
                self.seek_relative(delta)
                return
            if "position" in payload and payload["position"] is not None:
                try:
                    pos = float(payload["position"])
                except (TypeError, ValueError) as err:
                    raise ValueError("invalid seek position") from err
                self.log.info(f"[Remote] Seek -> {format_seconds(pos)}")
                self.seek_to(pos)
                return
            raise ValueError("seek requires delta or position")
        if action == "volume":
            if "level" not in payload or payload["level"] is None:
                raise ValueError("volume requires level")
            try:
                level = max(0.0, min(1.0, float(payload["level"])))
            except (TypeError, ValueError) as err:
                raise ValueError("invalid volume level") from err
            self._remote_volume = level
            self.log.debug("REMOTE", f"Volume -> {round(level * 100)}%")
            self.set_volume(level * 100.0)
            self.ui_queue.put(("vol_sync", (level, None)))
            return
        if action == "mute":
            cast_obj = self.active_cast
            cur_muted = getattr(getattr(cast_obj, "status", None), "volume_muted", None)
            new_muted = not (bool(cur_muted) if cur_muted is not None else self._remote_muted)
            self._remote_muted = new_muted
            self.log.info(f"[Remote] {'Muted' if new_muted else 'Unmuted'} TV.")
            self.set_muted(new_muted)
            self.ui_queue.put(("vol_sync", (None, new_muted)))
            return
        if action == "audio":
            sess = self.session
            info = self.media_info
            if sess is None or info is None or self.source_is_remote:
                self.log.debug("REMOTE", "Ignored audio switch (no active local session).")
                return
            if "track_id" not in payload or payload["track_id"] is None:
                raise ValueError("audio requires track_id")
            try:
                track_ord = int(payload["track_id"])
            except (TypeError, ValueError) as err:
                raise ValueError("invalid audio track_id") from err
            target = next((a for a in info.audio_tracks if a.audio_ordinal == track_ord), None)
            if target is None:
                raise ValueError(f"audio track {track_ord} not found")
            transcode_aac = sess.audio_transcode_prefs.get(target.audio_ordinal)
            if transcode_aac is None:
                transcode_aac = target.codec.lower() not in SAFE_AUDIO_CODECS
            self.log.info(f"[Remote] Switching audio -> {target.label}")
            self.log.debug("REMOTE", f"Audio switch ordinal={target.audio_ordinal} transcode_aac={transcode_aac}")
            self.select_audio(target, bool(transcode_aac))
            self.ui_queue.put(("audio_sync", target))
            return
        if action == "subtitle":
            sess = self.session
            info = self.media_info
            if sess is None or info is None or self.source_is_remote:
                self.log.debug("REMOTE", "Ignored subtitle switch (no active local session).")
                return
            raw_id = payload.get("track_id")
            if raw_id is None:
                self.log.info("[Remote] Subtitles -> Off")
                self.select_subtitle(None)
                self.ui_queue.put(("sub_sync", None))
                return
            try:
                track_id = int(raw_id)
            except (TypeError, ValueError) as err:
                raise ValueError("invalid subtitle track_id") from err
            target = next((s for s in info.subtitle_tracks if s.track_id == track_id), None)
            if target is None:
                raise ValueError(f"subtitle track {track_id} not found")
            self.log.info(f"[Remote] Subtitles -> {target.label}")
            self.select_subtitle(target)
            self.ui_queue.put(("sub_sync", target.track_id))
            return
        if action == "subtitle-delay":
            sess = self.session
            sub_mgr = self.sub_manager
            if sess is None or sub_mgr is None:
                self.log.debug("REMOTE", "Ignored subtitle-delay (no active subtitle manager).")
                return
            if payload.get("reset"):
                delta = -sub_mgr.get_delay()
            elif "delta" in payload and payload["delta"] is not None:
                try:
                    delta = float(payload["delta"])
                except (TypeError, ValueError) as err:
                    raise ValueError("invalid subtitle delay delta") from err
            else:
                raise ValueError("subtitle-delay requires delta or reset")
            if abs(delta) >= 1e-6:
                self.log.info(f"[Remote] Subtitle delay shift {delta:+.1f}s")
                self.shift_sub_delay(delta)
            return
        if action == "stop":
            self.log.info("[Remote] Stopping playback (requested from phone).")
            self.stop_cast(disconnect_tv=True, blocking=False)
            self.ui_queue.put(("session_ended", None))
            return
        raise ValueError(f"unknown action: {action}")

    def _emit_cast_failure(self, msg: str, err: BaseException | None = None) -> None:
        """Log a cast failure, tear down the broken session, and notify the UI."""
        summary = " | ".join(part.strip() for part in str(msg).splitlines() if part.strip())
        self.log.info(f"[Cast Failed] {summary}")
        if err is not None:
            self.log.debug("CAST-ERR", repr(err))
        self.stop_cast(disconnect_tv=True, blocking=False)
        self.ui_queue.put(("cast_failed", msg))

    def poll_playback(self) -> tuple[str, float, float | None]:
        """Called periodically on Tkinter main thread to poll audio queue, Cast status, and end/error events."""
        sess = self.session
        if sess is None:
            return self.state.value, 0.0, None

        audio_mgr = self.audio_manager
        if (
            not self._audio_swap_in_flight
            and audio_mgr is not None
            and not audio_mgr.ready_queue.empty()
        ):
            self._audio_swap_in_flight = True
            gen = self._cast_generation

            def swap_worker() -> None:
                try:
                    if gen != self._cast_generation or self._closing:
                        return
                    handled, err = sess.poll_pending_audio_swap()
                    if not handled or gen != self._cast_generation:
                        return
                    if err is None and sess.active_audio:
                        self.ui_queue.put(("remux_done", sess.active_audio.label))
                    else:
                        self.ui_queue.put(("remux_err", (sess.active_audio, err or "Audio switch failed")))
                finally:
                    self._audio_swap_in_flight = False

            self._cast_actor.submit(swap_worker)

        sess.check_subtitle_fetch_diagnostic()

        now = time.monotonic()
        pos, dur, state = sess.get_position_duration_state()
        if state in ("PLAYING", "PAUSED", "BUFFERING") and pos > 0:
            self._last_known_pos = pos

        tracker = self.tracker
        if tracker is not None:
            if tracker.error_event.is_set() and self.state != SessionState.ERROR:
                err_msg = tracker.last_error or "Playback error on TV"
                hls_err = self.hls_manager.last_error if self.hls_manager is not None else None
                if hls_err:
                    err_msg = f"{err_msg}\nFFmpeg: {hls_err}"
                self._emit_cast_failure(err_msg)
                return "ERROR", 0.0, None
            if tracker.ended_event.is_set() and self.state in (SessionState.PLAYING, SessionState.PAUSED, SessionState.BUFFERING):
                self.stop_cast(disconnect_tv=True, blocking=False)
                self.ui_queue.put(("session_ended", None))
                return "IDLE", 0.0, None

            with self._seek_lock:
                has_pending_seek = self._pending_seek_target is not None
            if (
                not has_pending_seek
                and self.state in (SessionState.PLAYING, SessionState.PAUSED, SessionState.BUFFERING)
                and hasattr(tracker, "get_drop_reason")
            ):
                drop_reason, recheck = tracker.get_drop_reason(now=now)
                if drop_reason is not None:
                    last_pos = self._last_known_pos
                    self.log.info(f"[WARN] {drop_reason}")
                    self.stop_cast(disconnect_tv=True, blocking=False)
                    self.ui_queue.put(("cast_dropped", (drop_reason, last_pos)))
                    return "DROPPED", last_pos, dur
                if recheck and now - self._last_status_poll >= 2.0:
                    self._last_status_poll = now
                    self._cast_actor.submit(lambda: sess.mc.update_status())

        if now - self._last_status_poll >= 10.0:
            self._last_status_poll = now
            self._cast_actor.submit(lambda: sess.mc.update_status())

        return self._resolve_pending_seek(pos, state, dur, sess.mc)

    def _resolve_pending_seek(
        self,
        raw_pos: float,
        raw_state: str,
        dur: float | None,
        mc: Any,
    ) -> tuple[str, float, float | None]:
        """Hold the intended seek target until the TV catches up (or times out), avoiding UI snap-back."""
        with self._seek_lock:
            target = self._pending_seek_target
            if target is None:
                return raw_state, raw_pos, dur
            now = time.monotonic()
            if now >= self._pending_seek_deadline:
                self._pending_seek_target = None
                self._seek_in_flight = False
                return raw_state, raw_pos, dur
            if self._seek_in_flight:
                return "SEEKING", target, dur

            done_at = self._pending_seek_done_at or now
            origin = self._pending_seek_origin
            status_ts = getattr(getattr(mc, "status", None), "last_updated", None)
            fresh_status = status_ts != self._pending_seek_status_ts

            arrived = False
            if raw_state in ("PLAYING", "PAUSED"):
                delta = abs(target - origin)
                tol = max(2.0, min(8.0, delta * 0.45)) if delta > 0.5 else 2.0
                moved_toward = (
                    (delta < 1.0)
                    or (target > origin and raw_pos >= origin + min(1.5, delta * 0.4))
                    or (target < origin and raw_pos <= origin - min(1.5, delta * 0.4))
                )
                if abs(raw_pos - target) <= tol and moved_toward and (fresh_status or (now - done_at) >= 0.4):
                    arrived = True
                elif (now - done_at) >= 3.0 and moved_toward:
                    arrived = True
                elif (now - done_at) >= 5.0:
                    arrived = True

            if arrived:
                self._pending_seek_target = None
                self._pending_seek_done_at = None
                return raw_state, raw_pos, dur
            return "SEEKING", target, dur

    def close(self) -> None:
        self._closing = True
        if self._inspect_token is not None:
            self._inspect_token.cancel()
        self.stop_cast(disconnect_tv=True, blocking=True)
        self.sleep_inhibitor.close()
        self._cast_actor.shutdown(wait=True)
        if self.browser is not None:
            try:
                self.browser.stop_discovery()
            except Exception:
                pass
        for tf in self.extra_temp_files:
            if tf.exists():
                tf.unlink(missing_ok=True)
        if self._owns_temp_dir:
            remove_work_temp_dir(self.temp_dir)
        else:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        self.log.close()
