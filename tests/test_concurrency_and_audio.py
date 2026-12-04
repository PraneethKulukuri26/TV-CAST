"""Unit & integration tests for CancellationToken, SingleWriterExecutor, and AudioManager."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from tvcast.concurrency import CancellationToken, CancelledError, SingleWriterExecutor
from tvcast.logging_utils import VerboseLogger
from tvcast.media.audio import AudioManager
from tvcast.models import AudioTrack, MediaInfo


class ConcurrencyAndAudioTests(unittest.TestCase):
    def test_single_writer_executor_serializes_calls(self) -> None:
        exec_actor = SingleWriterExecutor(name="test-actor")
        events: list[int] = []

        def job(idx: int) -> int:
            time.sleep(0.02)
            events.append(idx)
            return idx * 2

        try:
            futs = [exec_actor.submit(job, i) for i in range(5)]
            results = [f.result(timeout=2) for f in futs]
            self.assertEqual(results, [0, 2, 4, 6, 8])
            self.assertEqual(events, [0, 1, 2, 3, 4])
        finally:
            exec_actor.shutdown(wait=True)

    def test_cancellation_token_stops_wait_and_raises(self) -> None:
        tok = CancellationToken()
        self.assertFalse(tok.is_cancelled)
        tok.cancel()
        self.assertTrue(tok.is_cancelled)
        with self.assertRaises(CancelledError):
            tok.raise_if_cancelled()

    def test_verify_variant_accepts_normalized_language_codes(self) -> None:
        log = VerboseLogger(verbose=False, print_to_stdout=False)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dummy = root / "v.mp4"
            dummy.write_bytes(b"x")
            t1 = AudioTrack(1, 1, 0, "aac", "en", None, 2, True, False)
            info = MediaInfo(
                path=dummy,
                container_ext="mkv",
                format_name="matroska",
                duration=10.0,
                start_time=0.0,
                video_codec="h264",
                video_profile="High",
                pix_fmt="yuv420p",
                width=640,
                height=360,
                audio_codec="aac",
                audio_channels=2,
                audio_tracks=[t1],
            )
            mgr = AudioManager(dummy, info, root, shutil.which("ffmpeg"), log)
            probe_out = {
                "format": {"format_name": "mov,mp4", "start_time": "0.02"},
                "streams": [
                    {"index": 1, "codec_type": "audio", "codec_name": "aac", "tags": {"language": "eng"}}
                ],
            }
            with patch("tvcast.media.audio.shutil.which", return_value="ffprobe"), patch(
                "tvcast.media.audio.run_subprocess"
            ) as mock_sub:
                mock_sub.return_value.returncode = 0
                mock_sub.return_value.stdout = json.dumps(probe_out)
                start_t = mgr._verify_variant_with_ffprobe(dummy, t1, transcode_to_aac=False)
                self.assertAlmostEqual(start_t, 0.02)

    def test_cancel_and_replace_audio_manager_with_real_ffmpeg(self) -> None:
        ffmpeg_bin = shutil.which("ffmpeg")
        ffprobe_bin = shutil.which("ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            self.skipTest("ffmpeg/ffprobe not installed")

        log = VerboseLogger(verbose=False, print_to_stdout=False)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_mkv = root / "multi.mkv"
            # Generate 4s 2-audio MKV quickly
            from tvcast.concurrency import run_subprocess

            res = run_subprocess([
                ffmpeg_bin, "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=128x72:r=10:d=4",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4",
                "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100:duration=4",
                "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ac", "2",
                "-metadata:s:a:0", "language=en",
                "-metadata:s:a:1", "language=hin",
                str(src_mkv),
            ])
            self.assertEqual(res.returncode, 0)

            from tvcast.media.probe import inspect_media

            info = inspect_media(src_mkv, ffprobe_bin, log)
            mgr = AudioManager(src_mkv, info, root, ffmpeg_bin, log)
            # Trigger first prep then immediately supersede with second
            mgr.start_prepare_async(info.audio_tracks[0], transcode_to_aac=False, cancel_existing=True)
            mgr.start_prepare_async(info.audio_tracks[1], transcode_to_aac=False, cancel_existing=True)

            item = mgr.ready_queue.get(timeout=15)
            target, path, _mode, container = item
            self.assertIsNotNone(target)
            self.assertEqual(target.audio_ordinal, 1)
            self.assertEqual(container, "mp4")
            self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
