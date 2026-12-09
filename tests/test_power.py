"""Unit tests for Windows SleepInhibitor thread affinity, pause timer, and Cast lifecycle integration."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tvcast.cast.tracker import CastEventTracker
from tvcast.gui.controller import CastController, CastStartRequest
from tvcast.logging_utils import VerboseLogger
from tvcast.models import AudioTrack, CastDeviceInfo, MediaInfo, SessionState
from tvcast.power import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, SleepInhibitor


def _wait_until(pred, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class SleepInhibitorTests(unittest.TestCase):
    def test_single_thread_affinity_across_multiple_caller_threads(self) -> None:
        calls: list[tuple[int, int]] = []
        done = threading.Event()

        def record_state(flags: int) -> None:
            calls.append((threading.get_ident(), flags))

        inhibitor = SleepInhibitor(pause_grace_sec=5.0, enabled=True, set_state_fn=record_state)
        caller_ids: set[int] = {threading.get_ident()}
        try:
            def worker_acquire() -> None:
                caller_ids.add(threading.get_ident())
                inhibitor.acquire()
                done.set()

            t = threading.Thread(target=worker_acquire)
            t.start()
            t.join(timeout=2)
            self.assertTrue(done.is_set())
            self.assertTrue(_wait_until(lambda: len(calls) >= 1))

            # Release from the main thread (different caller thread than acquire)
            inhibitor.release()
            self.assertTrue(_wait_until(lambda: len(calls) >= 2))
        finally:
            inhibitor.close()

        self.assertGreaterEqual(len(calls), 3)
        worker_threads = {tid for tid, _ in calls}
        self.assertEqual(len(worker_threads), 1, f"Expected single worker thread, got {worker_threads}")
        self.assertTrue(worker_threads.isdisjoint(caller_ids))
        self.assertEqual(calls[0][1], ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        self.assertEqual(calls[1][1], ES_CONTINUOUS)
        self.assertEqual(calls[-1][1], ES_CONTINUOUS)

    def test_pause_grace_timer_releases_and_resume_cancels_timer(self) -> None:
        flags_log: list[int] = []
        inhibitor = SleepInhibitor(
            pause_grace_sec=0.06,
            enabled=True,
            set_state_fn=lambda f: flags_log.append(f),
        )
        try:
            inhibitor.acquire()
            self.assertTrue(_wait_until(lambda: flags_log == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]))
            self.assertTrue(inhibitor.is_active)

            # Pause and resume before the grace timer fires -> must cancel release
            inhibitor.on_paused()
            time.sleep(0.02)
            inhibitor.acquire()
            time.sleep(0.09)
            self.assertEqual(flags_log, [ES_CONTINUOUS | ES_SYSTEM_REQUIRED])
            self.assertTrue(inhibitor.is_active)

            # Pause and stay paused -> must auto-release after grace period
            inhibitor.on_paused()
            self.assertTrue(_wait_until(lambda: len(flags_log) >= 2))
            self.assertEqual(flags_log[-1], ES_CONTINUOUS)
            self.assertFalse(inhibitor.is_active)
        finally:
            inhibitor.close()

    def test_tracker_drives_sleep_inhibitor_and_ignores_stale_and_interrupted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log = VerboseLogger(print_to_stdout=False, log_file=Path(td) / "t.log")
            flags_log: list[int] = []
            inhibitor = SleepInhibitor(
                pause_grace_sec=0.05,
                enabled=True,
                set_state_fn=lambda f: flags_log.append(f),
                log=log,
            )
            try:
                tracker = CastEventTracker(log, sleep_inhibitor=inhibitor)
                url1 = "http://127.0.0.1:8765/hls/s1/index.m3u8?load=1"
                url2 = "http://127.0.0.1:8765/hls/s2/index.m3u8?load=2"
                tracker.begin_load(url1, None)

                # Stale content_id ignored
                tracker.new_media_status(
                    SimpleNamespace(
                        player_state="PLAYING",
                        idle_reason=None,
                        current_time=5.0,
                        duration=100.0,
                        content_id="http://old/video.mp4",
                        media_session_id=99,
                        current_subtitle_tracks=[],
                        subtitle_tracks=[],
                    )
                )
                time.sleep(0.03)
                self.assertEqual(flags_log, [])

                # Buffering / Playing on expected URL -> acquire
                tracker.new_media_status(
                    SimpleNamespace(
                        player_state="BUFFERING",
                        idle_reason=None,
                        current_time=0.0,
                        duration=-1,
                        content_id=url1,
                        media_session_id=1,
                        current_subtitle_tracks=[],
                        subtitle_tracks=[],
                    )
                )
                self.assertTrue(_wait_until(lambda: len(flags_log) == 1))
                self.assertEqual(flags_log[0], ES_CONTINUOUS | ES_SYSTEM_REQUIRED)

                tracker.new_media_status(
                    SimpleNamespace(
                        player_state="PLAYING",
                        idle_reason=None,
                        current_time=1.0,
                        duration=-1,
                        content_id=url1,
                        media_session_id=1,
                        current_subtitle_tracks=[],
                        subtitle_tracks=[],
                    )
                )

                # HLS seek jump: IDLE with INTERRUPTED must not release sleep lock
                tracker.begin_load(url2, 1)
                tracker.new_media_status(
                    SimpleNamespace(
                        player_state="IDLE",
                        idle_reason="INTERRUPTED",
                        current_time=0.0,
                        duration=-1,
                        content_id=url2,
                        media_session_id=1,
                        current_subtitle_tracks=[],
                        subtitle_tracks=[],
                    )
                )
                time.sleep(0.03)
                self.assertTrue(inhibitor.is_active)
                self.assertEqual(len(flags_log), 1)

                # New stream plays, then finishes -> releases immediately
                tracker.new_media_status(
                    SimpleNamespace(
                        player_state="PLAYING",
                        idle_reason=None,
                        current_time=0.5,
                        duration=-1,
                        content_id=url2,
                        media_session_id=2,
                        current_subtitle_tracks=[],
                        subtitle_tracks=[],
                    )
                )
                tracker.new_media_status(
                    SimpleNamespace(
                        player_state="IDLE",
                        idle_reason="FINISHED",
                        current_time=0.0,
                        duration=-1,
                        content_id=url2,
                        media_session_id=2,
                        current_subtitle_tracks=[],
                        subtitle_tracks=[],
                    )
                )
                self.assertTrue(_wait_until(lambda: len(flags_log) >= 2))
                self.assertEqual(flags_log[-1], ES_CONTINUOUS)
                self.assertFalse(inhibitor.is_active)
            finally:
                inhibitor.close()
                log.close()

    def test_controller_releases_on_unreachable_tv_and_closes_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "movie.mp4"
            vid.write_bytes(b"00001111")
            flags_log: list[int] = []
            inhibitor = SleepInhibitor(
                pause_grace_sec=5.0,
                enabled=True,
                set_state_fn=lambda f: flags_log.append(f),
            )
            ctrl = CastController(
                temp_dir=root / "t",
                state_file=root / "s.json",
                log_dir=root,
                sleep_inhibitor=inhibitor,
            )
            try:
                a1 = AudioTrack(1, 1, 0, "aac", "eng", None, 2, True, False)
                ctrl.media_info = MediaInfo(
                    path=vid,
                    container_ext="mp4",
                    format_name="mov,mp4",
                    duration=60.0,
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
                req = CastStartRequest(
                    device=CastDeviceInfo("TV", "Google TV", "192.0.2.99", 8009),
                    port=18765,
                    audio=a1,
                    subtitle=None,
                )
                with patch("tvcast.gui.controller.probe_tv_port", return_value=False):
                    ctrl.start_cast(req)
                    self.assertTrue(_wait_until(lambda: ctrl.state == SessionState.ERROR))
                    self.assertTrue(_wait_until(lambda: len(flags_log) >= 2))

                self.assertEqual(flags_log[0], ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
                self.assertEqual(flags_log[1], ES_CONTINUOUS)
                self.assertFalse(inhibitor.is_active)
            finally:
                ctrl.close()

            self.assertFalse(inhibitor._thread.is_alive() if inhibitor._thread else False)

    def test_power_logs_transitions_and_detects_suspend_gap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "power.log"
            log = VerboseLogger(print_to_stdout=False, log_file=log_path)
            fake_clock = [1000.0, 100.0]
            jump_triggered = False

            def fake_clock_fn() -> tuple[float, float]:
                return (fake_clock[0], fake_clock[1])

            inhibitor = SleepInhibitor(
                pause_grace_sec=0.05,
                watchdog_interval_sec=0.03,
                suspend_gap_sec=0.5,
                enabled=True,
                set_state_fn=lambda _f: 0x80000000,
                log=log,
                clock_fn=fake_clock_fn,
            )
            try:
                inhibitor.acquire(reason="unit-test-prep")
                self.assertTrue(_wait_until(lambda: inhibitor.is_active))
                # Simulate laptop manual sleep / lid-close 25s jump while active
                fake_clock[0] += 25.0
                fake_clock[1] += 25.0
                jump_triggered = _wait_until(
                    lambda: "System sleep or pause detected" in log_path.read_text(encoding="utf-8"),
                    timeout=1.5,
                )
                self.assertTrue(jump_triggered)
                inhibitor.on_paused(reason="unit-test-pause")
                inhibitor.acquire(reason="unit-test-resume")
                inhibitor.release(reason="unit-test-done")
                self.assertTrue(_wait_until(lambda: not inhibitor.is_active))
            finally:
                inhibitor.close()
                log.close()

            text = log_path.read_text(encoding="utf-8")
            self.assertIn("[DEBUG:POWER] Sleep inhibitor worker started", text)
            self.assertIn("[DEBUG:POWER] Acquire ES_SYSTEM_REQUIRED (reason=unit-test-prep)", text)
            self.assertIn("SetThreadExecutionState(0x80000001) ok (prev=0x80000000)", text)
            self.assertIn("Suspend/freeze gap detected while active:", text)
            self.assertIn("[WARN] System sleep or pause detected", text)
            self.assertIn("Canceled pending pause sleep-release timer (reason=unit-test-resume)", text)
            self.assertIn("[DEBUG:POWER] Release ES_SYSTEM_REQUIRED (reason=unit-test-done)", text)
            self.assertIn("[DEBUG:POWER] Sleep inhibitor worker stopped", text)


if __name__ == "__main__":
    unittest.main()
