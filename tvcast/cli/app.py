"""CLI argument parsing, media preparation, and main casting lifecycle."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import signal
import tempfile
from typing import Any

import pychromecast

from tvcast.cast.discovery import discover_and_select_cast
from tvcast.cast.session import (
    PlaybackSession,
    offer_image_sub_burn_cli,
    offer_text_sub_burn_cli,
)
from tvcast.cast.tracker import CastEventTracker
from tvcast.concurrency import SingleWriterExecutor
from tvcast.config import DEFAULT_HTTP_PORT, SAFE_AUDIO_CODECS, SAFE_PIX_FMTS, SAFE_VIDEO_CODECS
from tvcast.logging_utils import (
    VerboseLogger,
    create_session_log_file,
    create_work_temp_dir,
    format_seconds,
    print_ffmpeg_install_instructions,
    remove_work_temp_dir,
)
from tvcast.media.audio import AudioManager
from tvcast.media.ffmpeg import run_ffmpeg_conversion
from tvcast.media.hls import HlsStreamManager
from tvcast.media.probe import (
    assess_compatibility,
    format_audio_entry,
    format_sub_entry,
    inspect_media,
    print_tracks,
    resolve_initial_audio,
    resolve_initial_subtitle,
)
from tvcast.media.subtitles import SubtitleManager
from tvcast.models import AudioTrack, MediaInfo, SubtitleTrack
from tvcast.network import check_windows_networking, get_local_ip_for_target
from tvcast.power import SleepInhibitor
from tvcast.server.http_server import MediaServer
from tvcast.server.remote import build_remote_state_from_session
from tvcast.cli.controls import run_playback_controls
from tvcast.cli.selftest import run_selftest


def prepare_media_file(
    video_path: Path,
    args: argparse.Namespace,
    temp_dir: Path,
    log: VerboseLogger,
) -> tuple[MediaInfo, Path, AudioTrack | None, SubtitleTrack | None, bool, bool]:
    """
    Inspect media & tracks with ffprobe, handle --list-tracks, prompt on risky codecs.
    Returns (info, served_path, chosen_audio, chosen_sub, burned_subs, video_transcoded).
    """
    print("\n=== Media Format & Track Inspection ===")
    ffprobe_bin = shutil.which("ffprobe")
    ffmpeg_bin = shutil.which("ffmpeg")

    if not ffprobe_bin:
        print_ffmpeg_install_instructions()
        if args.list_tracks:
            raise SystemExit(1)
        choice = input("\nProceed casting WITHOUT format inspection? [y/N]: ").strip().lower()
        if choice != "y":
            raise SystemExit(1)
        fallback_info = MediaInfo(
            path=video_path,
            container_ext=video_path.suffix.lower().lstrip("."),
            format_name="",
            duration=None,
            start_time=0.0,
            video_codec=None,
            video_profile=None,
            pix_fmt=None,
            width=None,
            height=None,
            audio_codec=None,
            audio_channels=None,
        )
        return fallback_info, video_path, None, None, False, False

    info = inspect_media(video_path, ffprobe_bin, log)
    res_str = f"{info.width}x{info.height}" if info.width and info.height else "unknown resolution"
    print(
        f"File:      {video_path.name}\n"
        f"Container: .{info.container_ext or '?'} ({info.format_name})\n"
        f"Video:     {info.video_codec or 'none'} "
        f"({info.pix_fmt or '?'}, {res_str})\n"
        f"Duration:  {format_seconds(info.duration)}"
    )
    print_tracks(info)

    if args.list_tracks:
        raise SystemExit(0)

    chosen_audio = resolve_initial_audio(info, args.audio)
    chosen_sub = resolve_initial_subtitle(info, args.sub, chosen_audio)

    if chosen_audio:
        print(f"Selected Audio:     {format_audio_entry(chosen_audio)}")
    if chosen_sub:
        print(f"Selected Subtitle:  {format_sub_entry(chosen_sub)}")
    else:
        print("Selected Subtitle:  Off")

    if chosen_sub and chosen_sub.is_image:
        burned_path = offer_image_sub_burn_cli(
            chosen_sub, info, chosen_audio, ffmpeg_bin, temp_dir=temp_dir, log=log
        )
        if burned_path is not None:
            return info, burned_path, chosen_audio, None, True, True
        chosen_sub = None

    report = assess_compatibility(info, chosen_audio)
    if report.is_safe:
        print("[PASS] Format is playable directly on TV (no conversion needed).")
        return info, video_path, chosen_audio, chosen_sub, False, False

    print("\n[WARN] Compatibility risks detected:")
    for idx, risk in enumerate(report.risks, start=1):
        print(f"  {idx}. {risk}")

    video_is_safe = (
        info.video_codec
        and info.video_codec.lower() in SAFE_VIDEO_CODECS
        and (not info.pix_fmt or info.pix_fmt.lower() in SAFE_PIX_FMTS)
    )

    print("\nOptions (no automatic conversion will happen without your choice):")
    if report.container_only_issue:
        print("  (a) Remux container to temp MP4 (fast, lossless: -c copy)")
    elif video_is_safe:
        print("  (a) Copy H.264 video + transcode audio to AAC temp MP4 (fast)")
    print("  (b) Transcode with ffmpeg (-c:v libx264/hw -c:a aac) to a temp MP4 file")
    print("  (c) Cast the original file as-is anyway")
    print("  (q) Quit")

    valid = {"b", "c", "q"}
    if report.container_only_issue or video_is_safe:
        valid.add("a")

    while True:
        choice = input(f"\nChoose [{'/'.join(sorted(valid))}]: ").strip().lower()
        if choice in valid:
            break
        print(f"Invalid choice. Enter one of: {', '.join(sorted(valid))}")

    if choice == "q":
        raise SystemExit(0)
    if choice == "c":
        return info, video_path, chosen_audio, chosen_sub, False, False

    if not ffmpeg_bin:
        print_ffmpeg_install_instructions()
        raise SystemExit(1)

    audio_ord = chosen_audio.audio_ordinal if chosen_audio else 0
    if choice == "a":
        tmp_path = run_ffmpeg_conversion(
            ffmpeg_bin,
            video_path,
            remux_only=report.container_only_issue,
            copy_video_transcode_audio=(not report.container_only_issue and bool(video_is_safe)),
            audio_ordinal=audio_ord,
            video_stream_index=info.video_stream_index,
            temp_dir=temp_dir,
            duration_sec=info.duration,
            log=log,
        )
        return info, tmp_path, chosen_audio, chosen_sub, False, False

    tmp_path = run_ffmpeg_conversion(
        ffmpeg_bin,
        video_path,
        remux_only=False,
        copy_video_transcode_audio=False,
        audio_ordinal=audio_ord,
        video_stream_index=info.video_stream_index,
        temp_dir=temp_dir,
        duration_sec=info.duration,
        log=log,
    )
    return info, tmp_path, chosen_audio, chosen_sub, False, True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cast a local video file to a TCL Google TV (Chromecast built-in)."
    )
    parser.add_argument(
        "video",
        nargs="?",
        default=None,
        help="Path to the local video file to play on the TV (not required with --selftest).",
    )
    parser.add_argument(
        "--tv-ip",
        dest="tv_ip",
        default=None,
        help="Manual TV IP address fallback (e.g. 192.168.1.50) if mDNS discovery finds nothing.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_HTTP_PORT,
        help=f"HTTP media server port on the laptop (default: {DEFAULT_HTTP_PORT}).",
    )
    parser.add_argument(
        "--discovery-timeout",
        type=float,
        default=8.0,
        help="Seconds to wait for mDNS Cast device discovery (default: 8).",
    )
    parser.add_argument(
        "--audio",
        default=None,
        help="Select audio track by 1-based index or language (e.g. --audio 2 or --audio eng).",
    )
    parser.add_argument(
        "--sub",
        default=None,
        help="Select subtitle track by 1-based index, language, or 'off' (default: off unless forced track exists).",
    )
    parser.add_argument(
        "--sub-mode",
        choices=["auto", "sideload", "burn"],
        default="auto",
        help="Subtitle delivery mode: auto (sideload WebVTT, offer burn on failure), sideload, or burn (default: auto).",
    )
    parser.add_argument(
        "--container",
        choices=["auto", "mp4", "mkv"],
        default="auto",
        help="Normalized variant container: auto, mp4, or mkv (default: auto).",
    )
    parser.add_argument(
        "--stream-mode",
        choices=["file", "hls"],
        default="file",
        help="Streaming delivery mode: file (Range-served MP4/MKV) or hls (on-demand segments for fast MKV start).",
    )
    parser.add_argument(
        "--direct-stream",
        action="store_true",
        help="Skip upfront single-audio remux when playing the default audio track with safe codecs.",
    )
    parser.add_argument(
        "--list-tracks",
        action="store_true",
        help="List all audio and subtitle tracks (including external subtitle files) and exit.",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Run Phase 0 self-test with generated 3-tone + 2-SRT MKV/MP4 test clips on your TV.",
    )
    parser.add_argument(
        "--selftest-auto",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Log discovery details, LOAD payloads, every Cast MediaStatus, HTTP requests, and ffprobe outputs.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    log_path = create_session_log_file(prefix="tvcast_cli")
    log = VerboseLogger(verbose=args.verbose, log_file=log_path)
    log.debug("INIT", f"CLI started args={vars(args)} log_file={log_path}")

    def _handle_sigint(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _handle_sigint)

    media_server: MediaServer | None = None
    browser: Any = None
    cast: pychromecast.Chromecast | None = None
    audio_manager: AudioManager | None = None
    hls_manager: HlsStreamManager | None = None
    session: PlaybackSession | None = None
    cli_remote_actor: SingleWriterExecutor | None = None
    preferred_paths: tuple[Path, ...] = ()
    min_free = 4 * 1024**3
    if args.video:
        vp = Path(args.video).expanduser()
        if vp.exists():
            preferred_paths = (vp,)
            try:
                min_free = max(min_free, int(vp.stat().st_size * 1.5))
            except OSError:
                pass
    temp_dir = create_work_temp_dir(
        prefix="cast_session_",
        preferred_paths=preferred_paths,
        min_free_bytes=min_free,
    )
    extra_temp_files: list[Path] = []
    sleep_inhibitor = SleepInhibitor(log=log)

    try:
        if args.selftest:
            check_windows_networking(args.port, log)
            return run_selftest(args, temp_dir, log)

        if not args.video:
            print("Error: Provide a video file path, or run with --selftest.")
            return 1

        video_path = Path(args.video).expanduser().resolve()
        if not video_path.is_file():
            print(f"Error: Video file not found: {video_path}")
            return 1

        if not args.list_tracks:
            check_windows_networking(args.port, log)
            sleep_inhibitor.acquire(reason="cli media prep")

        info, served_path, chosen_audio, chosen_sub, burned_subs, video_transcoded = prepare_media_file(
            video_path, args, temp_dir, log
        )
        if served_path != video_path:
            extra_temp_files.append(served_path)

        ffmpeg_bin = shutil.which("ffmpeg")
        sub_manager = SubtitleManager(
            video_path, info.subtitle_tracks, temp_dir, ffmpeg_bin, log
        )
        audio_manager = AudioManager(
            video_path,
            info,
            temp_dir,
            ffmpeg_bin,
            log,
            container_pref=args.container,
            force_video_transcode=video_transcoded,
        )
        hls_manager = (
            HlsStreamManager(
                video_path,
                info,
                temp_dir,
                ffmpeg_bin,
                log,
                force_video_transcode=video_transcoded,
            )
            if args.stream_mode == "hls"
            else None
        )

        # If --sub-mode burn with an upfront text subtitle, convert & burn cleanly
        if (
            args.sub_mode == "burn"
            and not burned_subs
            and chosen_sub is not None
            and chosen_sub.is_convertible
        ):
            sub_manager.convert_all_sync(
                max_wait=15.0,
                priority_track_id=chosen_sub.track_id,
            )
            if chosen_sub.vtt_path is not None:
                burned = offer_text_sub_burn_cli(
                    chosen_sub, info, chosen_audio, ffmpeg_bin, temp_dir, log, auto_accept=True
                )
                if burned is not None:
                    served_path = burned
                    extra_temp_files.append(burned)
                    burned_subs = True
                    chosen_sub = None

        transcode_prefs: dict[int, bool] = {}
        hls_stream_id: str | None = None
        need_variant_build = (
            not burned_subs
            and served_path == video_path
            and chosen_audio is not None
            and args.stream_mode == "file"
            and not (args.direct_stream and chosen_audio.is_default and args.container == "auto")
            and (len(info.audio_tracks) > 1 or args.container != "auto")
        )

        # Start subtitle conversion in parallel with audio variant / HLS startup when possible
        if not burned_subs and info.subtitle_tracks:
            sub_thread = sub_manager.start_background_conversion(
                priority_track_id=(chosen_sub.track_id if chosen_sub else None)
            )
        else:
            sub_thread = None

        if args.stream_mode == "hls" and hls_manager is not None and not burned_subs and served_path == video_path:
            transcode_aac = False
            if chosen_audio is not None and chosen_audio.codec.lower() not in SAFE_AUDIO_CODECS:
                ans = input(
                    f"\nChosen audio track '{chosen_audio.label}' uses {chosen_audio.codec.upper()}. "
                    "Transcode audio to AAC (-c:a aac -ac 2)? [y/N]: "
                ).strip().lower()
                transcode_aac = (ans == "y")
            if chosen_audio is not None:
                transcode_prefs[chosen_audio.audio_ordinal] = transcode_aac
            hls_stream_id, served_path = hls_manager.start_stream(
                chosen_audio, transcode_to_aac=transcode_aac, start_time_sec=0.0
            )
        elif need_variant_build and chosen_audio is not None:
            transcode_aac = False
            if chosen_audio.codec.lower() not in SAFE_AUDIO_CODECS:
                ans = input(
                    f"\nChosen audio track '{chosen_audio.label}' uses {chosen_audio.codec.upper()}. "
                    "Transcode just audio to AAC (-c:a aac -ac 2)? [y/N]: "
                ).strip().lower()
                transcode_aac = (ans == "y")
            transcode_prefs[chosen_audio.audio_ordinal] = transcode_aac
            served_path = audio_manager.build_variant_sync(chosen_audio, transcode_to_aac=transcode_aac)
            var_start = audio_manager.get_variant_start_time(served_path)
            if abs(info.start_time - var_start) > 0.05:
                comp = var_start - info.start_time
                sub_manager.set_timestamp_compensation(comp)
                log.debug("TIMING", f"Applied subtitle start_time compensation: {comp:+.3f}s")

        if sub_thread is not None and chosen_sub is not None and sub_thread.is_alive():
            sub_thread.join(timeout=15.0)

        cli_remote_actor = SingleWriterExecutor(name="cli-remote-actor")
        remote_ctx: dict[str, Any] = {"session": None, "cast": None, "vol": 0.5, "muted": False}

        def cli_get_remote_state() -> dict[str, Any]:
            payload, vol, muted = build_remote_state_from_session(
                session=remote_ctx["session"],
                media_info=info,
                cast_obj=remote_ctx["cast"],
                fallback_state="IDLE",
                cached_volume=remote_ctx["vol"],
                cached_muted=remote_ctx["muted"],
            )
            remote_ctx["vol"] = vol
            remote_ctx["muted"] = muted
            return payload

        def cli_dispatch_remote_command(action: str, payload: dict[str, Any]) -> None:
            sess: PlaybackSession | None = remote_ctx["session"]
            cast_obj = remote_ctx["cast"]
            if action == "stop":
                log.info("[Remote] Stopping playback (requested from phone).")
                if sess is not None:
                    sess.tracker.ended_event.set()
                return
            if sess is None or cast_obj is None:
                log.debug("REMOTE", f"Ignored {action} (session not active yet).")
                return
            if action == "toggle":
                log.debug("REMOTE", "CLI toggle play/pause from phone.")
                def do_toggle() -> None:
                    _, _, st = sess.get_position_duration_state()
                    if st in ("PLAYING", "BUFFERING"):
                        log.info("[Remote] Pausing playback.")
                        sess.mc.pause()
                    else:
                        log.info("[Remote] Resuming playback.")
                        sess.mc.play()
                    sess.mc.update_status()
                cli_remote_actor.submit(do_toggle)
            elif action == "seek":
                if "delta" in payload and payload["delta"] is not None:
                    delta = float(payload["delta"])
                    log.info(f"[Remote] Seek {delta:+.0f}s")
                    cli_remote_actor.submit(lambda: sess.seek_to_position(sess.get_position_duration_state()[0] + delta))
                elif "position" in payload and payload["position"] is not None:
                    pos = float(payload["position"])
                    log.info(f"[Remote] Seek -> {format_seconds(pos)}")
                    cli_remote_actor.submit(lambda: sess.seek_to_position(pos))
                else:
                    raise ValueError("seek requires delta or position")
            elif action == "volume":
                if "level" not in payload or payload["level"] is None:
                    raise ValueError("volume requires level")
                level = max(0.0, min(1.0, float(payload["level"])))
                remote_ctx["vol"] = level
                log.debug("REMOTE", f"CLI volume -> {round(level * 100)}%")
                cli_remote_actor.submit(lambda: cast_obj.set_volume(level))
            elif action == "mute":
                cur = getattr(getattr(cast_obj, "status", None), "volume_muted", None)
                new_muted = not (bool(cur) if cur is not None else bool(remote_ctx["muted"]))
                remote_ctx["muted"] = new_muted
                log.info(f"[Remote] {'Muted' if new_muted else 'Unmuted'} TV.")
                cli_remote_actor.submit(lambda: cast_obj.set_volume_muted(new_muted))
            elif action == "audio":
                if "track_id" not in payload or payload["track_id"] is None:
                    raise ValueError("audio requires track_id")
                track_ord = int(payload["track_id"])
                target = next((a for a in info.audio_tracks if a.audio_ordinal == track_ord), None)
                if target is None:
                    raise ValueError(f"audio track {track_ord} not found")
                if target.audio_ordinal not in sess.audio_transcode_prefs:
                    sess.audio_transcode_prefs[target.audio_ordinal] = target.codec.lower() not in SAFE_AUDIO_CODECS
                log.info(f"[Remote] Switching audio -> {target.label}")
                cli_remote_actor.submit(lambda: sess.request_audio_switch(target))
            elif action == "subtitle":
                raw_id = payload.get("track_id")
                if raw_id is None:
                    log.info("[Remote] Subtitles -> Off")
                    cli_remote_actor.submit(lambda: sess.activate_subtitle(None))
                else:
                    track_id = int(raw_id)
                    target = next((s for s in info.subtitle_tracks if s.track_id == track_id), None)
                    if target is None:
                        raise ValueError(f"subtitle track {track_id} not found")
                    log.info(f"[Remote] Subtitles -> {target.label}")
                    cli_remote_actor.submit(lambda: sess.activate_subtitle(target))
            elif action == "subtitle-delay":
                if payload.get("reset"):
                    delta = -sess.sub_manager.get_delay()
                elif "delta" in payload and payload["delta"] is not None:
                    delta = float(payload["delta"])
                else:
                    raise ValueError("subtitle-delay requires delta or reset")
                if abs(delta) >= 1e-6:
                    log.info(f"[Remote] Subtitle delay shift {delta:+.1f}s")
                    cli_remote_actor.submit(lambda: sess.apply_subtitle_delay(delta))
            else:
                raise ValueError(f"unknown action: {action}")

        media_server = MediaServer(
            served_path,
            args.port,
            log,
            subtitle_manager=sub_manager,
            hls_root=(hls_manager.hls_root if hls_manager else None),
            remote_get_state=cli_get_remote_state,
            remote_dispatch_command=cli_dispatch_remote_command,
        )
        media_server.start()
        print(f"\nHTTP media server started on 0.0.0.0:{media_server.port}")

        cast, browser = discover_and_select_cast(
            args.tv_ip, args.discovery_timeout, log
        )

        tv_ip = cast.cast_info.host
        laptop_ip = get_local_ip_for_target(tv_ip)

        print(f"\nDetected active laptop LAN IP: {laptop_ip}")
        print(f"Connecting to {cast.cast_info.friendly_name or tv_ip}...")

        cast.wait(timeout=10)
        if cast.status is None and not getattr(cast.socket_client, "is_connected", False):
            print(
                f"\n[DIAGNOSTIC] Could not establish Cast control connection to TV at {tv_ip}:8009.\n"
                "Check that the TV is powered on, on the same network, and that the IP address is correct."
            )
            return 1
        if getattr(cast, "socket_client", None) is not None:
            cast.socket_client.tries = None

        tracker = CastEventTracker(log, sleep_inhibitor=sleep_inhibitor)
        cast.register_status_listener(tracker)
        cast.register_connection_listener(tracker)
        cast.register_launch_error_listener(tracker)

        mc = cast.media_controller
        mc.register_status_listener(tracker)

        session = PlaybackSession(
            mc=mc,
            media_server=media_server,
            tracker=tracker,
            info=info,
            sub_manager=sub_manager,
            audio_manager=audio_manager,
            laptop_ip=laptop_ip,
            port=media_server.port,
            video_title=video_path.stem,
            active_audio=chosen_audio,
            active_sub=chosen_sub,
            burned_subs=burned_subs,
            log=log,
            sub_mode=args.sub_mode,
            stream_mode=args.stream_mode,
            hls_manager=hls_manager,
            temp_dir=temp_dir,
        )
        session.audio_transcode_prefs.update(transcode_prefs)
        remote_ctx["cast"] = cast
        remote_ctx["session"] = session

        print("Sending play command to TV...")
        started = session.load_video(
            served_path,
            chosen_audio,
            current_time=None,
            wait_timeout=25.0,
            hls_stream_id=hls_stream_id,
        )

        if not started:
            if not media_server.first_request_event.is_set():
                print("\n[DIAGNOSTIC] Playback did NOT start, and the TV NEVER requested the video URL.")
                print("This points to a NETWORK or FIREWALL problem, NOT a video format problem.")
                print("Check:")
                print(f"  - Windows Firewall allowing inbound TCP port {media_server.port}")
                print(f"  - Whether the TV can reach {laptop_ip}:{media_server.port} (no hotspot client isolation / VPN)")
                print("  - That both devices are on the same subnet")
            else:
                print("\n[DIAGNOSTIC] The TV requested the video URL from your laptop, but playback FAILED.")
                print("This points to a CODEC / CONTAINER / FORMAT problem, not a network problem.")
                if tracker.last_error:
                    print(f"Cast error detail: {tracker.last_error}")
                print("Re-run and choose transcoding (-c:v libx264 -c:a aac) to fix format compatibility.")
            return 1

        remote_url = f"http://{laptop_ip}:{media_server.port}/remote?token={media_server.remote_token}"
        log.debug("REMOTE", f"Phone Remote URL: {remote_url}")
        print("\nPlayback started on TV!")
        print(f"Phone Remote URL: {remote_url}")
        run_playback_controls(session, log)

        if tracker.error_event.is_set():
            print(f"\nPlayback stopped with error: {tracker.last_error}")
        elif tracker.ended_event.is_set():
            print("\nPlayback finished on TV.")

        return 0

    except KeyboardInterrupt:
        print("\nInterrupted; shutting down cleanly...")
        return 0
    finally:
        print("Cleaning up...")
        sleep_inhibitor.close()
        if hls_manager is not None:
            try:
                hls_manager.stop(purge_files=True)
            except Exception:
                pass
        if audio_manager is not None:
            try:
                audio_manager.cancel()
            except Exception:
                pass
        if cast is not None:
            try:
                sid = getattr(getattr(cast.media_controller, "status", None), "media_session_id", None)
                if sid is not None:
                    cast.media_controller.stop()
            except Exception:
                pass
            try:
                cast.disconnect(timeout=3)
            except Exception:
                pass
        if browser is not None:
            try:
                browser.stop_discovery()
            except Exception:
                pass
        if cli_remote_actor is not None:
            try:
                cli_remote_actor.shutdown(wait=True)
            except Exception:
                pass
        if media_server is not None:
            try:
                media_server.stop()
            except Exception:
                pass
        all_temps = list(extra_temp_files) + (list(session.generated_temp_files) if session else [])
        for tf in all_temps:
            if tf.exists():
                try:
                    tf.unlink()
                    log.debug("CLEANUP", f"Removed temp file {tf}")
                except OSError as err:
                    print(f"Warning: could not remove temp file {tf}: {err}")
        if temp_dir.exists():
            remove_work_temp_dir(temp_dir)
            log.debug("CLEANUP", f"Removed temp dir {temp_dir}")
        print(f"Diagnostic log saved: {log.log_file}")
        log.close()
        print("Shutdown complete.")
