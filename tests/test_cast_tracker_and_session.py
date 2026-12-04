"""Unit tests for CastEventTracker stale-status filtering and PlaybackSession serialization."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import threading
import unittest

from tvcast.cast.session import PlaybackSession
from tvcast.cast.tracker import CastEventTracker
from tvcast.logging_utils import VerboseLogger
from tvcast.media.audio import AudioManager
from tvcast.media.subtitles import SubtitleManager
from tvcast.models import AudioTrack, MediaInfo


class FakeMediaController:
    def __init__(self, tracker: CastEventTracker) -> None:
        self.tracker = tracker
        self.status = SimpleNamespace(
            player_state="IDLE",
            current_time=0.0,
            duration=120.0,
            media_session_id=None,
            last_updated=None,
            current_subtitle_tracks=[],
        )
        self.session_active_event = threading.Event()
        self.calls: list[tuple[str, object]] = []

    def play_media(self, url, content_type, **kwargs):
        self.calls.append(("play_media", (url, content_type, kwargs)))
        self.session_active_event.set()
        self.status.media_session_id = 42
        self.status.player_state = "PLAYING"
        self.tracker.new_media_status(
            SimpleNamespace(
                player_state="PLAYING",
                idle_reason=None,
                current_time=0.0,
                duration=120.0,
                content_id=url,
                media_session_id=42,
                current_subtitle_tracks=[],
                subtitle_tracks=[],
            )
        )

    def seek(self, position):
        self.calls.append(("seek", position))

    def update_status(self):
        self.calls.append(("update_status", None))

    def enable_subtitle(self, track_id):
        self.calls.append(("enable_subtitle", track_id))

    def disable_subtitle(self):
        self.calls.append(("disable_subtitle", None))


class CastTrackerAndSessionTests(unittest.TestCase):
    def test_negative_hls_duration_falls_back_and_seeks_cleanly(self) -> None:
        from tvcast.cast.session import get_position_and_duration

        mc = FakeMediaController(CastEventTracker(VerboseLogger(verbose=False, print_to_stdout=False)))
        mc.status.duration = -1
        mc.status.current_time = 45.0
        mc.status.player_state = "PAUSED"
        pos, dur, state = get_position_and_duration(mc, fallback_duration=9389.68, hls_offset_sec=100.0)
        self.assertEqual(state, "PAUSED")
        self.assertAlmostEqual(pos, 145.0)
        self.assertAlmostEqual(dur, 9389.68)

        # Verify seek_to_position seeks buffered HLS locally vs jumping beyond encoded window
        import tempfile
        from unittest.mock import MagicMock
        from tvcast.media.hls import HlsStreamManager

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "clip.mkv"
            vid.write_bytes(b"1234")
            a1 = AudioTrack(1, 1, 0, "aac", "eng", None, 2, True, False)
            info = MediaInfo(
                path=vid, container_ext="mkv", format_name="matroska", duration=9000.0,
                start_time=0.0, video_codec="h264", video_profile="High", pix_fmt="yuv420p",
                width=1280, height=720, audio_codec="aac", audio_channels=2, audio_tracks=[a1],
            )
            log = VerboseLogger(verbose=False, print_to_stdout=False)
            hls_mgr = HlsStreamManager(vid, info, root, "ffmpeg", log)
            s1_dir = hls_mgr.hls_root / "s1"
            s1_dir.mkdir(parents=True)
            (s1_dir / "index.m3u8").write_text(
                "#EXTM3U\n#EXTINF:10.0,\na.ts\n#EXTINF:10.0,\nb.ts\n#EXT-X-ENDLIST\n",
                encoding="utf-8",
            )
            hls_mgr.start_stream = MagicMock(return_value=("s2", root / "hls" / "s2" / "index.m3u8"))

            sess = PlaybackSession(
                mc=mc, media_server=None, tracker=mc.tracker, info=info,
                sub_manager=SubtitleManager(vid, [], root, None, log),
                audio_manager=AudioManager(vid, info, root, None, log),
                laptop_ip="192.168.1.2", port=8765, video_title="clip",
                active_audio=a1, active_sub=None, burned_subs=False, log=log,
                stream_mode="hls", hls_manager=hls_mgr,
            )
            sess.current_hls_stream_id = "s1"
            # When Cast reports positive VOD duration and target is within 0..17s -> local seek without restarting HLS
            mc.status.duration = 20.0
            sess.seek_to_position(12.0)
            self.assertIn(("seek", 12.0), mc.calls)
            hls_mgr.start_stream.assert_not_called()

            # Beyond encoded window (e.g. 600s) -> restarts HLS at 600s
            sess.seek_to_position(600.0)
            hls_mgr.start_stream.assert_called_once()
            self.assertAlmostEqual(sess.hls_base_offset_sec, 600.0)

    def test_hls_restart_does_not_cancel_parent_session_token(self) -> None:
        import shutil
        import tempfile
        from tvcast.concurrency import CancellationToken, run_subprocess
        from tvcast.media.hls import HlsStreamManager

        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("ffmpeg not installed")

        log = VerboseLogger(verbose=False, print_to_stdout=False)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mkv = root / "sample.mkv"
            res = run_subprocess([
                ffmpeg_bin, "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=128x72:r=24:d=6",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=6",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", str(mkv),
            ])
            self.assertEqual(res.returncode, 0)
            a1 = AudioTrack(1, 1, 0, "aac", "eng", None, 2, True, False)
            info = MediaInfo(
                path=mkv, container_ext="mkv", format_name="matroska", duration=6.0,
                start_time=0.0, video_codec="h264", video_profile="High", pix_fmt="yuv420p",
                width=128, height=72, audio_codec="aac", audio_channels=2, audio_tracks=[a1],
            )
            parent_tok = CancellationToken()
            hls_mgr = HlsStreamManager(mkv, info, root, ffmpeg_bin, log)
            try:
                sid1, p1 = hls_mgr.start_stream(a1, transcode_to_aac=False, start_time_sec=0.0, token=parent_tok)
                self.assertEqual(sid1, "s1")
                self.assertTrue(p1.exists())
                self.assertFalse(parent_tok.is_cancelled)

                # Second stream start (simulating HLS jump seek) must NOT cancel parent_tok
                sid2, p2 = hls_mgr.start_stream(a1, transcode_to_aac=False, start_time_sec=2.0, token=parent_tok)
                self.assertEqual(sid2, "s2")
                self.assertTrue(p2.exists())
                self.assertFalse(parent_tok.is_cancelled)
            finally:
                hls_mgr.stop()
    def test_tracker_ignores_stale_content_id(self) -> None:
        log = VerboseLogger(verbose=False, print_to_stdout=False)
        tr = CastEventTracker(log)
        tr.begin_load("http://192.168.1.2:8765/video?a=0&load=1", old_session_id=10)

        # Stale status from an earlier load
        tr.new_media_status(
            SimpleNamespace(
                player_state="IDLE",
                idle_reason="ERROR",
                current_time=5.0,
                duration=100.0,
                content_id="http://192.168.1.2:8765/video?a=0&load=0",
                media_session_id=10,
                current_subtitle_tracks=[],
                subtitle_tracks=[],
            )
        )
        self.assertFalse(tr.error_event.is_set())
        self.assertEqual(tr.last_player_state, "UNKNOWN")
        self.assertIsNone(tr.current_session_id)

        tr.new_launch_error("Launch timeout")
        self.assertTrue(tr.error_event.is_set())
        self.assertIn("Launch timeout", tr.last_error or "")

    def test_playback_session_load_video_hls_and_file(self) -> None:
        log = VerboseLogger(verbose=False, print_to_stdout=False)
        tr = CastEventTracker(log)
        mc = FakeMediaController(tr)
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "clip.mkv"
            vid.write_bytes(b"1234")
            a1 = AudioTrack(1, 1, 0, "aac", "eng", None, 2, True, False)
            info = MediaInfo(
                path=vid,
                container_ext="mkv",
                format_name="matroska",
                duration=120.0,
                start_time=0.0,
                video_codec="h264",
                video_profile="High",
                pix_fmt="yuv420p",
                width=1280,
                height=720,
                audio_codec="aac",
                audio_channels=2,
                audio_tracks=[a1],
            )
            sub_mgr = SubtitleManager(vid, [], root, None, log)
            audio_mgr = AudioManager(vid, info, root, None, log)
            sess = PlaybackSession(
                mc=mc,
                media_server=None,
                tracker=tr,
                info=info,
                sub_manager=sub_mgr,
                audio_manager=audio_mgr,
                laptop_ip="192.168.1.2",
                port=8765,
                video_title="clip",
                active_audio=a1,
                active_sub=None,
                burned_subs=False,
                log=log,
                stream_mode="hls",
            )
            ok = sess.load_video(root / "index.m3u8", a1, hls_stream_id="s1")
            self.assertTrue(ok)
            self.assertEqual(mc.calls[0][0], "play_media")
            url, ctype, _ = mc.calls[0][1]
            self.assertIn("/hls/s1/index.m3u8", url)
            self.assertEqual(ctype, "application/x-mpegURL")

    def test_hls_purges_old_streams_on_switch_and_stop(self) -> None:
        import tempfile
        from unittest.mock import MagicMock, patch
        from tvcast.media.hls import HlsStreamManager

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "clip.mkv"
            vid.write_bytes(b"1234")
            a1 = AudioTrack(1, 1, 0, "aac", "eng", None, 2, True, False)
            info = MediaInfo(
                path=vid, container_ext="mkv", format_name="matroska", duration=120.0,
                start_time=0.0, video_codec="h264", video_profile="High", pix_fmt="yuv420p",
                width=1280, height=720, audio_codec="aac", audio_channels=2, audio_tracks=[a1],
            )
            log = VerboseLogger(verbose=False, print_to_stdout=False)
            hls_mgr = HlsStreamManager(vid, info, root, "ffmpeg", log)

            old_s1 = hls_mgr.hls_root / "s1"
            old_s1.mkdir(parents=True)
            (old_s1 / "seg_00000.ts").write_bytes(b"old")

            def fake_popen(cmd, **_kwargs):
                pl = Path(cmd[-1])
                pl.parent.mkdir(parents=True, exist_ok=True)
                (pl.parent / "seg_00000.ts").write_bytes(b"new")
                pl.write_text("#EXTM3U\n#EXTINF:2.0,\nseg_00000.ts\n", encoding="utf-8")
                proc = MagicMock()
                proc.stdout = None
                proc.stderr = None
                proc.poll.return_value = 0
                proc.returncode = 0
                proc.wait.return_value = 0
                return proc

            with patch("tvcast.media.hls.popen_subprocess", side_effect=fake_popen):
                sid, playlist = hls_mgr.start_stream(a1, transcode_to_aac=False, ready_timeout=2.0)

            self.assertEqual(sid, "s1")
            self.assertTrue(playlist.exists())

            # Starting s2 must remove s1's stale segments
            with patch("tvcast.media.hls.popen_subprocess", side_effect=fake_popen):
                sid2, playlist2 = hls_mgr.start_stream(a1, transcode_to_aac=False, ready_timeout=2.0)
            self.assertEqual(sid2, "s2")
            self.assertTrue(playlist2.exists())
            self.assertFalse((hls_mgr.hls_root / "s1").exists())

            # Stopping with purge_files=True clears hls_root completely
            hls_mgr.stop(purge_files=True)
            self.assertFalse(hls_mgr.hls_root.exists())

    def test_stale_temp_cleanup_and_roomier_drive_selection(self) -> None:
        import os
        import tempfile
        from unittest.mock import patch
        from tvcast.logging_utils import cleanup_stale_temp_dirs, create_work_temp_dir, remove_work_temp_dir

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            low_root = base / "low_temp"
            roomy_root = base / "roomy_drive"
            low_root.mkdir()
            roomy_root.mkdir()

            # Dead-PID stale directory must be removed, live-PID directory preserved
            dead_dir = low_root / "cast_gui_dead1"
            dead_dir.mkdir()
            (dead_dir / ".tvcast.pid").write_text("99999999", encoding="utf-8")
            (dead_dir / "leftover.ts").write_bytes(b"abc")

            live_dir = low_root / "cast_gui_live1"
            live_dir.mkdir()
            (live_dir / ".tvcast.pid").write_text(str(os.getpid()), encoding="utf-8")

            removed = cleanup_stale_temp_dirs(roots=[low_root], min_age_sec=9999.0)
            self.assertEqual(removed, 1)
            self.assertFalse(dead_dir.exists())
            self.assertTrue(live_dir.exists())

            # When low_root is tight, create_work_temp_dir selects roomier candidate root
            def fake_free(path: Path) -> int:
                s = str(path)
                if "low_temp" in s:
                    return 200 * 1024**2
                if "roomy_drive" in s:
                    return 50 * 1024**3
                return 1 * 1024**3

            with patch("tvcast.logging_utils._candidate_temp_roots", return_value=[low_root, roomy_root]), \
                 patch("tvcast.logging_utils.get_free_disk_bytes", side_effect=fake_free):
                work_dir = create_work_temp_dir("cast_gui_", min_free_bytes=4 * 1024**3)
                try:
                    self.assertEqual(work_dir.parent, roomy_root)
                    self.assertTrue((work_dir / ".tvcast.pid").is_file())
                finally:
                    remove_work_temp_dir(work_dir)

    def test_hls_deferred_purge_keeps_previous_until_load_finishes(self) -> None:
        import tempfile
        from unittest.mock import MagicMock, patch
        from tvcast.media.hls import HlsStreamManager

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "clip.mkv"
            vid.write_bytes(b"1234")
            a1 = AudioTrack(1, 1, 0, "aac", "eng", None, 2, True, False)
            info = MediaInfo(
                path=vid, container_ext="mkv", format_name="matroska", duration=120.0,
                start_time=0.0, video_codec="h264", video_profile="High", pix_fmt="yuv420p",
                width=1280, height=720, audio_codec="aac", audio_channels=2, audio_tracks=[a1],
            )
            log = VerboseLogger(verbose=False, print_to_stdout=False)
            hls_mgr = HlsStreamManager(vid, info, root, "ffmpeg", log)

            def fake_popen(cmd, **_kwargs):
                pl = Path(cmd[-1])
                pl.parent.mkdir(parents=True, exist_ok=True)
                (pl.parent / "seg_00000.ts").write_bytes(b"seg")
                pl.write_text("#EXTM3U\n#EXTINF:2.0,\nseg_00000.ts\n", encoding="utf-8")
                proc = MagicMock()
                proc.stdout = None
                proc.stderr = None
                proc.poll.return_value = 0
                proc.returncode = 0
                proc.wait.return_value = 0
                return proc

            with patch("tvcast.media.hls.popen_subprocess", side_effect=fake_popen), \
                 patch("tvcast.media.hls.get_free_disk_bytes", return_value=2 * 1024**3):
                s1, _ = hls_mgr.start_stream(a1, transcode_to_aac=False, ready_timeout=2.0)
                self.assertEqual(s1, "s1")
                s2, p2 = hls_mgr.start_stream(a1, transcode_to_aac=False, ready_timeout=2.0, defer_purge=True)
                self.assertEqual(s2, "s2")
                # s1 must remain readable while TV transitions to s2
                self.assertTrue((hls_mgr.hls_root / "s1").exists())

                tr = CastEventTracker(log)
                mc = FakeMediaController(tr)
                sess = PlaybackSession(
                    mc=mc, media_server=None, tracker=tr, info=info,
                    sub_manager=SubtitleManager(vid, [], root, None, log),
                    audio_manager=AudioManager(vid, info, root, None, log),
                    laptop_ip="192.168.1.2", port=8765, video_title="clip",
                    active_audio=a1, active_sub=None, burned_subs=False, log=log,
                    stream_mode="hls", hls_manager=hls_mgr,
                )
                ok = sess.load_video(p2, a1, hls_stream_id="s2")
                self.assertTrue(ok)
                # After load_video finishes, s1 is purged while s2 remains
                self.assertFalse((hls_mgr.hls_root / "s1").exists())
                self.assertTrue((hls_mgr.hls_root / "s2").exists())

    def test_tracker_drop_detection_and_encoder_bitrate_cap(self) -> None:
        from tvcast.media.ffmpeg import encoder_args

        self.assertIn("2.5M", encoder_args("h264_nvenc", max_bitrate_mbps=2.5))
        self.assertIn("5M", encoder_args("h264_nvenc", max_bitrate_mbps=2.5))
        self.assertIn("4M", encoder_args("libx264"))

        log = VerboseLogger(verbose=False, print_to_stdout=False)
        tr = CastEventTracker(log)
        tr.begin_load("http://192.168.1.2:8765/hls/s1/index.m3u8?load=1", old_session_id=None)
        tr.new_media_status(SimpleNamespace(
            player_state="PLAYING", idle_reason=None, current_time=10.0, duration=-1,
            content_id="http://192.168.1.2:8765/hls/s1/index.m3u8?load=1",
            media_session_id=1, current_subtitle_tracks=[], subtitle_tracks=[],
        ))

        # Transient blip recovered quickly -> no drop reported
        tr.new_connection_status(SimpleNamespace(status="LOST"))
        tr.new_connection_status(SimpleNamespace(status="CONNECTED"))
        tr.new_media_status(SimpleNamespace(
            player_state="PAUSED", idle_reason=None, current_time=10.0, duration=-1,
            content_id="http://192.168.1.2:8765/hls/s1/index.m3u8?load=1",
            media_session_id=1, current_subtitle_tracks=[], subtitle_tracks=[],
        ))
        reason, recheck = tr.get_drop_reason(now=1000.0)
        self.assertIsNone(reason)
        self.assertFalse(recheck)

        # Receiver reset to UNKNOWN/None while connected -> triggers drop after grace
        tr.new_media_status(SimpleNamespace(
            player_state="UNKNOWN", idle_reason=None, current_time=0, duration=None,
            content_id=None, media_session_id=None, current_subtitle_tracks=[], subtitle_tracks=[],
        ))
        start_ts = tr.receiver_idle_since
        self.assertIsNotNone(start_ts)
        reason_early, recheck_early = tr.get_drop_reason(now=start_ts + 2.5, idle_grace_sec=6.0)
        self.assertIsNone(reason_early)
        self.assertTrue(recheck_early)
        reason_late, _ = tr.get_drop_reason(now=start_ts + 6.5, idle_grace_sec=6.0)
        self.assertIsNotNone(reason_late)

    def test_event_hls_with_negative_cast_duration_always_jumps_even_with_endlist(self) -> None:
        import tempfile
        from unittest.mock import MagicMock
        from tvcast.media.hls import HlsStreamManager

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "clip.mkv"
            vid.write_bytes(b"1234")
            a1 = AudioTrack(1, 1, 0, "aac", "eng", None, 2, True, False)
            info = MediaInfo(
                path=vid, container_ext="mkv", format_name="matroska", duration=9000.0,
                start_time=0.0, video_codec="h264", video_profile="High", pix_fmt="yuv420p",
                width=1280, height=720, audio_codec="aac", audio_channels=2, audio_tracks=[a1],
            )
            log = VerboseLogger(verbose=False, print_to_stdout=False)
            hls_mgr = HlsStreamManager(vid, info, root, "ffmpeg", log)
            s1_dir = hls_mgr.hls_root / "s1"
            s1_dir.mkdir(parents=True)
            pl = s1_dir / "index.m3u8"
            # Even with #EXT-X-ENDLIST on disk, Chromecast EVENT session keeps status.duration == -1
            pl.write_text("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:EVENT\n#EXTINF:20.0,\na.ts\n#EXT-X-ENDLIST\n", encoding="utf-8")
            s2_pl = hls_mgr.hls_root / "s2" / "index.m3u8"
            s2_pl.parent.mkdir(parents=True)
            s2_pl.write_text("#EXTM3U\n#EXTINF:20.0,\na.ts\n#EXT-X-ENDLIST\n", encoding="utf-8")
            hls_mgr.start_stream = MagicMock(return_value=("s2", s2_pl))

            mc = FakeMediaController(CastEventTracker(log))
            mc.status.duration = -1  # Chromecast reports -1 on EVENT playlist
            sess = PlaybackSession(
                mc=mc, media_server=None, tracker=mc.tracker, info=info,
                sub_manager=SubtitleManager(vid, [], root, None, log),
                audio_manager=AudioManager(vid, info, root, None, log),
                laptop_ip="192.168.1.2", port=8765, video_title="clip",
                active_audio=a1, active_sub=None, burned_subs=False, log=log,
                stream_mode="hls", hls_manager=hls_mgr,
            )
            sess.current_hls_stream_id = "s1"

            # Must restart HLS cleanly instead of calling mc.seek while Cast duration <= 0
            sess.seek_to_position(10.0)
            hls_mgr.start_stream.assert_called_once()
            self.assertEqual(sess.current_hls_stream_id, "s2")

            # Only when Chromecast itself reports duration > 0 does buffered local mc.seek run
            sess.hls_base_offset_sec = 10.0
            hls_mgr.start_stream.reset_mock()
            mc.calls.clear()
            mc.status.duration = 20.0
            sess.seek_to_position(15.0)
            hls_mgr.start_stream.assert_not_called()
            self.assertIn(("seek", 5.0), mc.calls)


if __name__ == "__main__":
    unittest.main()
