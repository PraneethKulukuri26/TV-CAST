"""Phase 0 self-test runner generating 60s 3-tone + 2-SRT MKV/MP4 clips and validating on TV."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import time

import pychromecast

from tvcast.cast.discovery import detach_cast_listeners, discover_and_select_cast
from tvcast.cast.session import PlaybackSession, get_position_and_duration
from tvcast.cast.tracker import CastEventTracker
from tvcast.concurrency import run_subprocess
from tvcast.logging_utils import VerboseLogger, print_ffmpeg_install_instructions
from tvcast.media.audio import AudioManager
from tvcast.media.probe import inspect_media, print_tracks
from tvcast.media.subtitles import SubtitleManager
from tvcast.network import get_local_ip_for_target
from tvcast.server.http_server import MediaServer


def _write_selftest_srt(path: Path, label: str, duration_sec: int = 60) -> None:
    lines: list[str] = []
    idx = 1
    for sec in range(0, duration_sec, 5):
        mm, ss = divmod(sec, 60)
        end_sec = sec + 4
        emm, ess = divmod(end_sec, 60)
        lines.append(
            f"{idx}\n"
            f"00:{mm:02d}:{ss:02d},000 --> 00:{emm:02d}:{ess:02d},500\n"
            f"{label} at {mm:02d}:{ss:02d}\n"
        )
        idx += 1
    path.write_text("\n".join(lines), encoding="utf-8")


def generate_selftest_media(
    temp_dir: Path, ffmpeg_bin: str, log: VerboseLogger
) -> tuple[Path, Path]:
    """Generate 60s MKV & MP4 test clips with burned time/frame counter, 3 tones, and 2 SRTs."""
    srt1 = temp_dir / "st_en.srt"
    srt2 = temp_dir / "st_hi.srt"
    _write_selftest_srt(srt1, "SUBTITLE ONE - English", 60)
    _write_selftest_srt(srt2, "SUBTITLE TWO - Hindi", 60)

    mkv_path = temp_dir / "selftest.mkv"
    mp4_path = temp_dir / "selftest.mp4"

    vf = (
        "drawtext=text='TIME %{pts\\:hms}  FRAME %{n}':"
        "fontcolor=white:fontsize=28:box=1:boxcolor=black@0.7:x=(w-text_w)/2:y=40"
    )
    cmd_mkv = [
        ffmpeg_bin, "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=0x1e293b:s=640x360:r=24:d=60",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=60",
        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=60",
        "-f", "lavfi", "-i", "sine=frequency=1320:sample_rate=48000:duration=60",
        "-i", str(srt1),
        "-i", str(srt2),
        "-vf", vf,
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-map", "2:a:0",
        "-map", "3:a:0",
        "-map", "4:0",
        "-map", "5:0",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ac", "2", "-b:a", "128k",
        "-c:s", "srt",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:0", "title=LOW TONE",
        "-metadata:s:a:1", "language=hin", "-metadata:s:a:1", "title=HIGH TONE",
        "-metadata:s:a:2", "language=tel", "-metadata:s:a:2", "title=VERY HIGH TONE",
        "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English",
        "-metadata:s:s:1", "language=hin", "-metadata:s:s:1", "title=Hindi",
        "-disposition:a:0", "default",
        str(mkv_path),
    ]
    log.debug("SELFTEST", f"Generating MKV: {' '.join(cmd_mkv)}")
    res_mkv = run_subprocess(cmd_mkv, capture_output=True, text=True)
    if res_mkv.returncode != 0 or not mkv_path.exists():
        raise RuntimeError(f"Failed generating selftest MKV: {res_mkv.stderr}")

    cmd_mp4 = [
        ffmpeg_bin, "-y", "-loglevel", "error",
        "-i", str(mkv_path),
        "-map", "0:v:0", "-map", "0:a:0", "-map", "0:a:1", "-map", "0:a:2",
        "-map", "0:s:0", "-map", "0:s:1",
        "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text",
        "-movflags", "+faststart",
        str(mp4_path),
    ]
    log.debug("SELFTEST", f"Generating MP4: {' '.join(cmd_mp4)}")
    res_mp4 = run_subprocess(cmd_mp4, capture_output=True, text=True)
    if res_mp4.returncode != 0 or not mp4_path.exists():
        raise RuntimeError(f"Failed generating selftest MP4: {res_mp4.stderr}")

    return mkv_path, mp4_path


def _ask_yes_no(prompt: str, auto_mode: bool) -> bool:
    if auto_mode:
        print(f"{prompt} [auto-skip visual check]")
        return True
    while True:
        ans = input(f"{prompt} [y/n]: ").strip().lower()
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no"):
            return False
        print("Please answer y or n.")


def _log_step_telemetry(label: str, session: PlaybackSession) -> None:
    tr = session.tracker
    ms = session.media_server
    print(
        f"  [TV Telemetry: {label}] state={tr.last_player_state} idle_reason={tr.last_idle_reason} "
        f"sid={tr.current_session_id} activeTrackIds={tr.confirmed_active_tracks} "
        f"/video_reqs={ms.request_count if ms else 0} /sub_reqs={ms.sub_request_count if ms else 0} "
        f"cid={tr.current_content_id}"
    )


def _run_selftest_for_container(
    container_label: str,
    src_path: Path,
    cast: pychromecast.Chromecast,
    laptop_ip: str,
    port: int,
    temp_dir: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    auto_mode: bool,
    log: VerboseLogger,
) -> dict[str, bool]:
    print(f"\n==================== SELF-TEST: {container_label.upper()} ====================")
    sub_dir = temp_dir / f"st_{container_label}"
    sub_dir.mkdir(exist_ok=True)

    info = inspect_media(src_path, ffprobe_bin, log)
    print_tracks(info)

    sub_mgr = SubtitleManager(src_path, info.subtitle_tracks, sub_dir, ffmpeg_bin, log)
    sub_mgr.convert_all_sync(max_wait=15.0)

    audio_mgr = AudioManager(
        src_path, info, sub_dir, ffmpeg_bin, log, container_pref=container_label
    )
    a1, a2, a3 = info.audio_tracks[0], info.audio_tracks[1], info.audio_tracks[2]
    v1 = audio_mgr.build_variant_sync(a1, transcode_to_aac=False)
    v2 = audio_mgr.build_variant_sync(a2, transcode_to_aac=False)
    v3 = audio_mgr.build_variant_sync(a3, transcode_to_aac=False)

    srv = MediaServer(v1, port, log, subtitle_manager=sub_mgr)
    srv.start()

    tracker = CastEventTracker(log)
    cast.register_status_listener(tracker)
    cast.register_connection_listener(tracker)
    cast.register_launch_error_listener(tracker)
    mc = cast.media_controller
    mc.register_status_listener(tracker)

    session = PlaybackSession(
        mc=mc,
        media_server=srv,
        tracker=tracker,
        info=info,
        sub_manager=sub_mgr,
        audio_manager=audio_mgr,
        laptop_ip=laptop_ip,
        port=srv.port,
        video_title=f"Selftest ({container_label.upper()})",
        active_audio=a1,
        active_sub=None,
        burned_subs=False,
        log=log,
        sub_mode="sideload",
        temp_dir=sub_dir,
    )

    results: dict[str, bool] = {
        "audio_switch": False,
        "audio_switch_back": False,
        "sub_on": False,
        "sub_switch": False,
        "sub_off": False,
        "sub_timing": False,
        "sub_after_audio_swap": False,
    }

    try:
        print("\n[Step 1] Loading Track 1 (440 Hz LOW TONE)...")
        ok1 = session.load_video(v1, a1, current_time=0.0)
        _log_step_telemetry("Track 1", session)
        hear_low1 = ok1 and _ask_yes_no("Do you hear a LOW tone (440 Hz)?", auto_mode)

        print("\n[Step 2] Switching to Track 2 (880 Hz HIGH TONE)...")
        pos, _, _ = get_position_and_duration(mc, info.duration)
        session.active_audio = a2
        ok2 = session.load_video(v2, a2, current_time=pos)
        _log_step_telemetry("Track 2", session)
        hear_high = ok2 and _ask_yes_no("Do you now hear a HIGH tone (880 Hz)?", auto_mode)

        print("\n[Step 3] Switching to Track 3 (1320 Hz VERY HIGH TONE)...")
        pos, _, _ = get_position_and_duration(mc, info.duration)
        session.active_audio = a3
        ok3 = session.load_video(v3, a3, current_time=pos)
        _log_step_telemetry("Track 3", session)
        hear_vhigh = ok3 and _ask_yes_no("Do you now hear a VERY HIGH tone (1320 Hz)?", auto_mode)

        print("\n[Step 4] Switching back to Track 1 (440 Hz LOW TONE)...")
        pos, _, _ = get_position_and_duration(mc, info.duration)
        session.active_audio = a1
        ok4 = session.load_video(v1, a1, current_time=pos)
        _log_step_telemetry("Track 1 again", session)
        hear_low_back = ok4 and _ask_yes_no("Do you hear the LOW tone (440 Hz) again?", auto_mode)

        results["audio_switch"] = bool(hear_low1 and hear_high and hear_vhigh)
        results["audio_switch_back"] = bool(hear_low_back)

        print("\n[Step 5] Enabling Subtitle 1 ('SUBTITLE ONE - English')...")
        sub1, sub2 = info.subtitle_tracks[0], info.subtitle_tracks[1]
        sub_req_before = srv.sub_request_count
        sub1_ok = session.activate_subtitle(sub1)
        time.sleep(1.5)
        _log_step_telemetry("Sub 1 ON", session)
        see_sub1 = sub1_ok and _ask_yes_no("Do you see 'SUBTITLE ONE - English at MM:SS' on the TV?", auto_mode)
        results["sub_on"] = bool(see_sub1)

        print("\n[Step 6] Switching live to Subtitle 2 ('SUBTITLE TWO - Hindi')...")
        sub2_ok = session.activate_subtitle(sub2)
        time.sleep(1.5)
        _log_step_telemetry("Sub 2 ON", session)
        see_sub2 = sub2_ok and _ask_yes_no("Do you see 'SUBTITLE TWO - Hindi at MM:SS' on the TV?", auto_mode)
        results["sub_switch"] = bool(see_sub2)

        timing_ok = see_sub2 and _ask_yes_no(
            "Does the subtitle timestamp match the on-screen TIME counter?", auto_mode
        )
        results["sub_timing"] = bool(timing_ok)

        print("\n[Step 7] Turning subtitles OFF...")
        sub_off_ok = session.activate_subtitle(None)
        time.sleep(1.0)
        _log_step_telemetry("Subs OFF", session)
        gone = sub_off_ok and _ask_yes_no("Are the subtitles gone from the TV screen?", auto_mode)
        results["sub_off"] = bool(gone)

        print("\n[Step 8] Re-enabling Subtitle 1 and swapping audio to Track 2...")
        session.activate_subtitle(sub1)
        pos, _, _ = get_position_and_duration(mc, info.duration)
        session.active_audio = a2
        swap_ok = session.load_video(v2, a2, current_time=pos)
        time.sleep(1.5)
        _log_step_telemetry("Sub after Audio Swap", session)
        post_swap_ok = (
            swap_ok
            and session.confirmed_sub_id == sub1.track_id
            and _ask_yes_no("Do you hear HIGH tone AND still see 'SUBTITLE ONE'?", auto_mode)
        )
        results["sub_after_audio_swap"] = bool(post_swap_ok)
        if srv.sub_request_count == sub_req_before:
            print("  [NOTE] /sub/*.vtt was pre-fetched on load (before step 5) or not fetched.")
    finally:
        detach_cast_listeners(cast, mc, tracker)
        sid = getattr(getattr(mc, "status", None), "media_session_id", None)
        if sid is not None:
            try:
                mc.stop()
            except Exception:
                pass
        srv.stop()

    return results


def run_selftest(args: argparse.Namespace, temp_dir: Path, log: VerboseLogger) -> int:
    """Phase 0 self-test runner for both MKV and MP4 variants reusing the same firewall-allowed port."""
    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        print_ffmpeg_install_instructions()
        return 1

    print("\n=== Phase 0: Generating 60s Self-Test Media (3 Tones + 2 SRTs) ===")
    mkv_path, mp4_path = generate_selftest_media(temp_dir, ffmpeg_bin, log)
    print(f"Generated:\n  MKV: {mkv_path}\n  MP4: {mp4_path}")

    cast, browser = discover_and_select_cast(args.tv_ip, args.discovery_timeout, log)
    try:
        tv_ip = cast.cast_info.host
        laptop_ip = get_local_ip_for_target(tv_ip)
        print(f"\nDetected active laptop LAN IP: {laptop_ip}")
        print(f"Connecting to {cast.cast_info.friendly_name or tv_ip}...")
        cast.wait(timeout=10)
        if cast.status is None and not getattr(cast.socket_client, "is_connected", False):
            print(f"[FAIL] Could not connect to TV at {tv_ip}:8009.")
            return 1

        # Reuse args.port for both phases so a single Windows Firewall rule suffices
        mkv_res = _run_selftest_for_container(
            "mkv", mkv_path, cast, laptop_ip, args.port, temp_dir, ffmpeg_bin, ffprobe_bin, args.selftest_auto, log
        )
        mp4_res = _run_selftest_for_container(
            "mp4", mp4_path, cast, laptop_ip, args.port, temp_dir, ffmpeg_bin, ffprobe_bin, args.selftest_auto, log
        )

        print("\n==================== SELF-TEST SUMMARY ====================")
        metrics = [
            ("audio_switch", "Audio switch (1->2->3)"),
            ("audio_switch_back", "Audio switch-back (->1)"),
            ("sub_on", "Subtitle ON"),
            ("sub_switch", "Subtitle switch (1->2)"),
            ("sub_off", "Subtitle OFF"),
            ("sub_timing", "Subtitle timing"),
            ("sub_after_audio_swap", "Subtitle after audio swap"),
        ]
        print(f"{'Check':<28} | {'MKV':<6} | {'MP4':<6}")
        print("-" * 46)
        for key, label in metrics:
            m_val = "PASS" if mkv_res[key] else "FAIL"
            p_val = "PASS" if mp4_res[key] else "FAIL"
            print(f"{label:<28} | {m_val:<6} | {p_val:<6}")

        mkv_subs_ok = mkv_res["sub_on"] and mkv_res["sub_switch"]
        mp4_subs_ok = mp4_res["sub_on"] and mp4_res["sub_switch"]
        mkv_aud_ok = mkv_res["audio_switch"] and mkv_res["audio_switch_back"]
        mp4_aud_ok = mp4_res["audio_switch"] and mp4_res["audio_switch_back"]

        print("\nRecommendation:")
        if mp4_subs_ok and not mkv_subs_ok:
            print("  MP4 variants work with live subtitles; MKV sideloaded subtitles do not. Use --container mp4.")
        elif mkv_subs_ok and mp4_subs_ok:
            print("  Both MKV and MP4 variants work with audio switching and live sideloaded subtitles.")
        elif (mkv_aud_ok or mp4_aud_ok) and not mkv_subs_ok and not mp4_subs_ok:
            print(
                "  Audio switching passes, but sideloaded WebVTT is NOT rendered by this TV on either container. "
                "Use --sub-mode burn as the recommended subtitle mode."
            )
        else:
            print("  Review failed checks above with --verbose logs to diagnose network or codec issues.")
        return 0
    finally:
        try:
            cast.disconnect(timeout=3)
        except Exception:
            pass
        if browser is not None:
            try:
                browser.stop_discovery()
            except Exception:
                pass
