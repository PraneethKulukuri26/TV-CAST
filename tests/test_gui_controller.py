"""Headless unit tests for CastController concurrency, Cast->Stop->Cast reuse, and cleanup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tvcast.gui.controller import CastController, CastStartRequest, PromptRequest
from tvcast.models import AudioTrack, CastDeviceInfo, MediaInfo, SessionState


class FakeSocketClient:
    def __init__(self) -> None:
        self.is_connected = True
        self._alive = True

    def is_alive(self) -> bool:
        return self._alive


class FakeCast:
    def __init__(self, host: str) -> None:
        self.cast_info = SimpleNamespace(host=host, port=8009, friendly_name="Living Room TV")
        self.status = SimpleNamespace(volume_level=0.4, volume_muted=False)
        self.socket_client = FakeSocketClient()
        self._status_listeners: list[object] = []
        self._conn_listeners: list[object] = []
        self._launch_listeners: list[object] = []
        self.media_controller = FakeMC()

    def wait(self, timeout: float = 10) -> None:
        return None

    def register_status_listener(self, l):
        self._status_listeners.append(l)

    def register_connection_listener(self, l):
        self._conn_listeners.append(l)

    def register_launch_error_listener(self, l):
        self._launch_listeners.append(l)

    def disconnect(self, timeout: float = 3) -> None:
        self.socket_client.is_connected = False
        self.socket_client._alive = False


class FakeMC:
    def __init__(self) -> None:
        self.status = SimpleNamespace(
            player_state="IDLE",
            current_time=0.0,
            duration=60.0,
            media_session_id=None,
            last_updated=None,
            current_subtitle_tracks=[],
        )
        self.session_active_event = threading.Event()
        self._listeners: list[object] = []

    def register_status_listener(self, l):
        self._listeners.append(l)

    def play_media(self, url, content_type, **kwargs):
        self.session_active_event.set()
        self.status.media_session_id = 7
        self.status.player_state = "PLAYING"
        for l in self._listeners:
            l.new_media_status(
                SimpleNamespace(
                    player_state="PLAYING",
                    idle_reason=None,
                    current_time=0.0,
                    duration=60.0,
                    content_id=url,
                    media_session_id=7,
                    current_subtitle_tracks=[],
                    subtitle_tracks=[],
                )
            )

    def update_status(self):
        pass

    def stop(self):
        self.status.media_session_id = None
        self.status.player_state = "IDLE"


class GuiControllerTests(unittest.TestCase):
    def test_cast_stop_cast_creates_fresh_chromecast_and_cleans_temp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "movie.mp4"
            vid.write_bytes(b"000011112222")
            ctrl = CastController(
                temp_dir=root / "ctrl_tmp",
                state_file=root / "state.json",
                log_dir=root,
            )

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

            created_casts: list[FakeCast] = []

            def fake_create(dev, browser=None):
                cc = FakeCast(dev.host)
                created_casts.append(cc)
                return cc

            dev = CastDeviceInfo("TV", "Google TV", "192.168.1.50", 8009)
            req = CastStartRequest(device=dev, port=18765, audio=a1, subtitle=None)

            with patch("tvcast.gui.controller.probe_tv_port", return_value=True), patch(
                "tvcast.gui.controller.create_chromecast", side_effect=fake_create
            ), patch(
                "tvcast.gui.controller.get_local_ip_for_target", return_value="127.0.0.1"
            ):
                ctrl.start_cast(req)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and ctrl.state != SessionState.PLAYING:
                    time.sleep(0.05)
                self.assertEqual(ctrl.state, SessionState.PLAYING)
                self.assertEqual(len(created_casts), 1)

                # Stop and cast again -> must create a fresh Chromecast instance, never reuse disconnected one
                ctrl.stop_cast(disconnect_tv=True, blocking=True)
                self.assertEqual(ctrl.state, SessionState.IDLE)

                ctrl.start_cast(req)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and ctrl.state != SessionState.PLAYING:
                    time.sleep(0.05)
                self.assertEqual(ctrl.state, SessionState.PLAYING)
                self.assertEqual(len(created_casts), 2)

            extra = root / "extra.tmp"
            extra.write_bytes(b"tmp")
            ctrl.extra_temp_files.append(extra)
            ctrl.close()
            self.assertFalse(extra.exists())
            self.assertFalse((root / "ctrl_tmp").exists())

    def test_ask_on_ui_thread_marshals_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctrl = CastController(temp_dir=root / "t", state_file=root / "s.json", log_dir=root)
            try:
                def responder() -> None:
                    while True:
                        kind, payload = ctrl.ui_queue.get(timeout=2)
                        if kind == "prompt_request":
                            assert isinstance(payload, PromptRequest)
                            payload.accepted = True
                            payload.result_event.set()
                            break

                t = threading.Thread(target=responder, daemon=True)
                t.start()
                res = ctrl.ask_on_ui_thread("Confirm", "Proceed?")
                self.assertTrue(res)
                t.join(timeout=1)
            finally:
                ctrl.close()

    def test_unreachable_tv_fails_fast_before_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "movie.mkv"
            vid.write_bytes(b"00001111")
            ctrl = CastController(temp_dir=root / "t", state_file=root / "s.json", log_dir=root)
            try:
                a1 = AudioTrack(1, 1, 0, "eac3", "tel", None, 6, True, False)
                ctrl.media_info = MediaInfo(
                    path=vid, container_ext="mkv", format_name="matroska", duration=60.0,
                    start_time=0.0, video_codec="h264", video_profile="High", pix_fmt="yuv420p",
                    width=1280, height=720, audio_codec="eac3", audio_channels=6, audio_tracks=[a1],
                )
                dev = CastDeviceInfo("Manual IP", "Manual IP", "10.55.243.40", 8009)
                req = CastStartRequest(device=dev, port=8765, audio=a1, subtitle=None, stream_mode="hls")
                with patch("tvcast.gui.controller.probe_tv_port", return_value=False), patch(
                    "tvcast.gui.controller.create_chromecast"
                ) as mock_create, patch(
                    "tvcast.gui.controller.get_local_ip_for_target", return_value="10.187.17.104"
                ):
                    ctrl.start_cast(req)
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and ctrl.state != SessionState.ERROR:
                        time.sleep(0.05)
                    self.assertEqual(ctrl.state, SessionState.ERROR)
                    mock_create.assert_not_called()
                    kinds = []
                    while not ctrl.ui_queue.empty():
                        kinds.append(ctrl.ui_queue.get_nowait())
                    failed = [p for k, p in kinds if k == "cast_failed"]
                    self.assertTrue(failed)
                    self.assertIn("10.55.243.40:8009", failed[0])
            finally:
                ctrl.close()

    def test_discover_tvs_falls_back_to_reachable_last_ip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctrl = CastController(temp_dir=root / "t", state_file=root / "s.json", log_dir=root)
            try:
                ctrl.save_last_tv_ip("10.187.17.40")
                with patch("tvcast.gui.controller.discover_cast_devices") as mock_disc, patch(
                    "tvcast.gui.controller.probe_tv_port", return_value=True
                ):
                    mock_disc.side_effect = [
                        ([], None),
                        ([CastDeviceInfo("Manual (10.187.17.40)", "Manual IP", "10.187.17.40", 8009)], None),
                    ]
                    ctrl.discover_tvs(timeout=0.1)
                    deadline = time.monotonic() + 3.0
                    found = None
                    while time.monotonic() < deadline:
                        if not ctrl.ui_queue.empty():
                            k, payload = ctrl.ui_queue.get_nowait()
                            if k == "discover_done":
                                found = payload
                                break
                        time.sleep(0.05)
                    self.assertIsNotNone(found)
                    self.assertEqual(len(found), 1)
                    self.assertEqual(found[0].host, "10.187.17.40")
                    self.assertEqual(found[0].friendly_name, "Last Known TV")
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
