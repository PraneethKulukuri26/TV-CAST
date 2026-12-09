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
        self.tries: int | None = 2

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

    def test_seek_holds_target_until_tv_catches_up_without_snapback(self) -> None:
        from datetime import datetime

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "movie.mp4"
            vid.write_bytes(b"0000")
            ctrl = CastController(temp_dir=root / "t", state_file=root / "s.json", log_dir=root)
            try:
                seek_gate = threading.Event()
                seek_started = threading.Event()
                mc = FakeMC()
                mc.status.player_state = "PLAYING"
                mc.status.current_time = 240.0
                mc.status.duration = 3600.0
                mc.status.last_updated = datetime(2026, 12, 4, 12, 0, 0)

                seek_calls: list[float] = []

                def fake_seek_to_position(target: float) -> None:
                    seek_calls.append(target)
                    seek_started.set()
                    seek_gate.wait(timeout=2.0)

                ctrl.session = SimpleNamespace(
                    mc=mc,
                    generated_temp_files=[],
                    get_position_duration_state=lambda: (mc.status.current_time, mc.status.duration, mc.status.player_state),
                    seek_to_position=fake_seek_to_position,
                    check_subtitle_fetch_diagnostic=lambda: None,
                )

                ctrl.seek_to(1757.0)
                self.assertTrue(seek_started.wait(timeout=2.0))

                # While seek/FFmpeg is running and mc.status still shows old 240s, must hold 1757s
                state, pos, _ = ctrl.poll_playback()
                self.assertEqual(state, "SEEKING")
                self.assertAlmostEqual(pos, 1757.0)

                # Release seek_to_position, while mc.status briefly still carries old 240s
                seek_gate.set()
                time.sleep(0.1)
                state2, pos2, _ = ctrl.poll_playback()
                self.assertEqual(state2, "SEEKING")
                self.assertAlmostEqual(pos2, 1757.0)

                # Once TV emits fresh status near 1757s, snap lock releases smoothly
                mc.status.current_time = 1757.4
                mc.status.last_updated = datetime(2026, 12, 4, 12, 0, 2)
                ctrl._pending_seek_done_at = time.monotonic() - 0.5
                state3, pos3, _ = ctrl.poll_playback()
                self.assertEqual(state3, "PLAYING")
                self.assertAlmostEqual(pos3, 1757.4)
                self.assertEqual(seek_calls, [1757.0])
            finally:
                seek_gate.set()
                ctrl.close()

    def test_rapid_relative_seeks_accumulate_and_coalesce(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctrl = CastController(temp_dir=root / "t", state_file=root / "s.json", log_dir=root)
            try:
                gate = threading.Event()
                started = threading.Event()
                ctrl._cast_actor.submit(lambda: (started.set(), gate.wait(timeout=2.0)))
                self.assertTrue(started.wait(timeout=2.0))

                mc = FakeMC()
                mc.status.player_state = "PLAYING"
                mc.status.current_time = 100.0
                mc.status.duration = 1000.0

                executed: list[float] = []
                ctrl.session = SimpleNamespace(
                    mc=mc,
                    generated_temp_files=[],
                    get_position_duration_state=lambda: (mc.status.current_time, mc.status.duration, mc.status.player_state),
                    seek_to_position=lambda target: executed.append(target),
                    check_subtitle_fetch_diagnostic=lambda: None,
                )

                ctrl.seek_relative(30.0)
                ctrl.seek_relative(30.0)
                ctrl.seek_relative(-10.0)

                state, pos, _ = ctrl.poll_playback()
                self.assertEqual(state, "SEEKING")
                self.assertAlmostEqual(pos, 150.0)

                gate.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not executed:
                    time.sleep(0.02)
                self.assertEqual(executed, [150.0])
            finally:
                gate.set()
                ctrl.close()

    def test_poll_playback_reports_receiver_drop_with_last_position(self) -> None:
        from tvcast.cast.tracker import CastEventTracker
        from tvcast.logging_utils import VerboseLogger
        from tvcast.models import SessionState

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctrl = CastController(temp_dir=root / "t", state_file=root / "s.json", log_dir=root)
            try:
                log = VerboseLogger(verbose=False, print_to_stdout=False)
                tr = CastEventTracker(log)
                tr.begin_load("http://192.168.1.2:8765/hls/s1/index.m3u8?load=1", old_session_id=None)
                tr.new_media_status(SimpleNamespace(
                    player_state="PLAYING", idle_reason=None, current_time=267.5, duration=-1,
                    content_id="http://192.168.1.2:8765/hls/s1/index.m3u8?load=1",
                    media_session_id=4, current_subtitle_tracks=[], subtitle_tracks=[],
                ))
                mc = FakeMC()
                mc.status.player_state = "PLAYING"
                mc.status.current_time = 267.5
                ctrl.tracker = tr
                ctrl.state = SessionState.PLAYING
                ctrl.session = SimpleNamespace(
                    mc=mc,
                    generated_temp_files=[],
                    get_position_duration_state=lambda: (mc.status.current_time, 9000.0, mc.status.player_state),
                    check_subtitle_fetch_diagnostic=lambda: None,
                )

                # Record last known active position before drop
                st0, pos0, _ = ctrl.poll_playback()
                self.assertEqual(st0, "PLAYING")
                self.assertAlmostEqual(pos0, 267.5)

                # Simulate TV receiver reset past grace window
                mc.status.player_state = "UNKNOWN"
                mc.status.current_time = 0.0
                tr.new_media_status(SimpleNamespace(
                    player_state="UNKNOWN", idle_reason=None, current_time=0.0, duration=None,
                    content_id=None, media_session_id=None, current_subtitle_tracks=[], subtitle_tracks=[],
                ))
                tr.receiver_idle_since = time.monotonic() - 10.0

                st1, pos1, _ = ctrl.poll_playback()
                self.assertEqual(st1, "DROPPED")
                self.assertAlmostEqual(pos1, 267.5)

                events = []
                while not ctrl.ui_queue.empty():
                    events.append(ctrl.ui_queue.get_nowait())
                dropped = [payload for kind, payload in events if kind == "cast_dropped"]
                self.assertEqual(len(dropped), 1)
                self.assertAlmostEqual(dropped[0][1], 267.5)
            finally:
                ctrl.close()

    def test_start_cast_handshake_error_logs_to_file_and_notifies_ui(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "movie.mp4"
            vid.write_bytes(b"000011112222")
            ctrl = CastController(temp_dir=root / "t", state_file=root / "s.json", log_dir=root)
            try:
                a1 = AudioTrack(1, 1, 0, "aac", "eng", None, 2, True, False)
                ctrl.media_info = MediaInfo(
                    path=vid, container_ext="mp4", format_name="mov,mp4", duration=60.0,
                    start_time=0.0, video_codec="h264", video_profile="High", pix_fmt="yuv420p",
                    width=1280, height=720, audio_codec="aac", audio_channels=2, audio_tracks=[a1],
                )
                dev = CastDeviceInfo("TV", "Google TV", "10.55.243.40", 8009)
                req = CastStartRequest(device=dev, port=18765, audio=a1, subtitle=None)

                with patch("tvcast.gui.controller.probe_tv_port", return_value=True), patch(
                    "tvcast.gui.controller.create_chromecast",
                    side_effect=TimeoutError("Cast handshake timed out"),
                ):
                    ctrl.start_cast(req)
                    deadline = time.monotonic() + 5.0
                    failed_msg = None
                    while time.monotonic() < deadline:
                        try:
                            kind, payload = ctrl.ui_queue.get(timeout=0.05)
                            if kind == "cast_failed":
                                failed_msg = str(payload)
                                break
                        except Exception:
                            pass
                    self.assertIn("Cast handshake timed out", failed_msg or "")

                log_text = ctrl.log_file_path.read_text(encoding="utf-8")
                self.assertIn("[Cast Failed] Cast handshake timed out", log_text)
                self.assertIn("[DEBUG:CAST-ERR]", log_text)
            finally:
                ctrl.close()

    def test_prompt_pre_cast_options_safe_media_and_remote_sets_stream_mode(self) -> None:
        from tvcast.gui.app import CastRemoteGUI

        dev = CastDeviceInfo("Smart TV", "Smart TV", "192.168.29.55", 8009)
        audio = AudioTrack(1, 1, 0, "aac", None, None, 2, False, False)
        safe_mkv = MediaInfo(
            path=Path("Godzilla.mkv"),
            container_ext="mkv",
            format_name="matroska,webm",
            duration=7819.87,
            start_time=0.0,
            video_codec="h264",
            video_profile="Main",
            pix_fmt="yuv420p",
            width=1920,
            height=1080,
            audio_codec="aac",
            audio_channels=2,
            audio_tracks=[audio],
        )
        remote_mp4 = MediaInfo(
            path=Path("remote.mp4"),
            container_ext="mp4",
            format_name="mov,mp4",
            duration=120.0,
            start_time=0.0,
            video_codec="h264",
            video_profile="High",
            pix_fmt="yuv420p",
            width=1920,
            height=1080,
            audio_codec="aac",
            audio_channels=2,
            audio_tracks=[],
            is_remote=True,
            source_url="https://example.com/video.mp4",
        )

        for selected_mode in ("file", "hls"):
            stub = SimpleNamespace(
                manual_ip_var=SimpleNamespace(get=lambda: ""),
                port_var=SimpleNamespace(get=lambda: "8765"),
                tv_combo=SimpleNamespace(current=lambda: 0),
                ctrl=SimpleNamespace(discovered_devices=[dev], log=None),
                stream_mode_var=SimpleNamespace(get=lambda m=selected_mode: m),
                container_var=SimpleNamespace(get=lambda: "auto"),
                direct_stream_var=SimpleNamespace(get=lambda: False),
                quality_var=SimpleNamespace(get=lambda: "Balanced (4M)"),
            )

            req_mkv = CastRemoteGUI._prompt_pre_cast_options(stub, safe_mkv, audio, None)
            self.assertIsNotNone(req_mkv)
            self.assertEqual(req_mkv.stream_mode, selected_mode)
            self.assertEqual(req_mkv.video_transcode_mode, "as_is")

            req_remote = CastRemoteGUI._prompt_pre_cast_options(stub, remote_mp4, None, None)
            self.assertIsNotNone(req_remote)
            self.assertEqual(req_remote.stream_mode, selected_mode)

    def test_create_chromecast_uses_host_service_without_browser_zeroconf(self) -> None:
        from pychromecast.const import CAST_TYPE_CHROMECAST, SERVICE_TYPE_HOST, SERVICE_TYPE_MDNS
        from pychromecast.models import CastInfo, ServiceInfo
        from pychromecast.socket_client import get_host_from_service
        from tvcast.cast.discovery import create_chromecast

        mdns_info = CastInfo(
            services=[ServiceInfo(SERVICE_TYPE_MDNS, "Smart-TV._googlecast._tcp.local.")],
            uuid="u-1",
            model_name="Smart TV",
            friendly_name="Smart TV",
            host="192.168.29.55",
            port=8009,
            cast_type=CAST_TYPE_CHROMECAST,
            manufacturer="TCL",
        )
        dev = CastDeviceInfo(
            friendly_name="Smart TV",
            model_name="Smart TV",
            host="192.168.29.55",
            port=8009,
            uuid="u-1",
            cast_info=mdns_info,
        )
        closed_zc = SimpleNamespace(
            get_service_info=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("Zeroconf closed"))
        )
        browser = SimpleNamespace(zc=closed_zc)

        with patch("tvcast.cast.discovery.probe_tv_port", return_value=True):
            cc = create_chromecast(dev, browser=browser)

        try:
            self.assertIsNone(cc.socket_client.zconf)
            self.assertEqual(len(cc.socket_client.services), 1)
            svc = cc.socket_client.services[0]
            self.assertEqual(svc.type, SERVICE_TYPE_HOST)
            host, port, _ = get_host_from_service(svc, closed_zc)
            self.assertEqual((host, port), ("192.168.29.55", 8009))
        finally:
            for sock in getattr(cc.socket_client, "socketpair", ()):
                sock.close()

    def test_start_cast_clears_reconnect_retry_limit_after_wait(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "movie.mp4"
            vid.write_bytes(b"00001111")
            ctrl = CastController(temp_dir=root / "t", state_file=root / "s.json", log_dir=root)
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
                fake_cast = FakeCast("192.168.1.50")
                dev = CastDeviceInfo("TV", "Google TV", "192.168.1.50", 8009)
                req = CastStartRequest(device=dev, port=18766, audio=a1, subtitle=None)

                with patch("tvcast.gui.controller.probe_tv_port", return_value=True), patch(
                    "tvcast.gui.controller.create_chromecast", return_value=fake_cast
                ), patch(
                    "tvcast.gui.controller.get_local_ip_for_target", return_value="127.0.0.1"
                ):
                    ctrl.start_cast(req)
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and ctrl.state != SessionState.PLAYING:
                        time.sleep(0.05)
                    self.assertEqual(ctrl.state, SessionState.PLAYING)
                    self.assertIsNone(fake_cast.socket_client.tries)
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
