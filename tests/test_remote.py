"""Tests for offline Phone Remote Flask Blueprint, QR PNG helper, and CastController facade."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from tvcast.gui.app import build_qr_png_bytes
from tvcast.gui.controller import CastController
from tvcast.logging_utils import VerboseLogger
from tvcast.models import AudioTrack, MediaInfo, SessionState, SubtitleTrack
from tvcast.server.http_server import MediaServer


class PhoneRemoteTests(unittest.TestCase):
    def test_remote_routes_require_token_and_dispatch_actions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log = VerboseLogger(print_to_stdout=False, log_file=root / "srv.log")
            calls: list[tuple[str, dict]] = []
            state = {"title": "Test", "state": "PLAYING", "position": 12.0, "duration": 100.0}

            def get_state() -> dict:
                return dict(state)

            def dispatch(action: str, payload: dict) -> None:
                calls.append((action, payload))
                if action == "seek" and "position" in payload:
                    state["position"] = float(payload["position"])
                elif action == "toggle":
                    state["state"] = "PAUSED"
                elif action == "bad":
                    raise ValueError("bad")

            srv = MediaServer(
                None,
                0,
                log,
                bind_socket=False,
                remote_get_state=get_state,
                remote_dispatch_command=dispatch,
                remote_token="abc123",
            )
            client = srv.app.test_client()

            self.assertEqual(client.get("/remote").status_code, 401)
            self.assertEqual(client.get("/remote?token=wrong").status_code, 401)
            self.assertEqual(client.get("/api/remote/state").status_code, 401)
            self.assertEqual(client.post("/api/remote/toggle", json={}).status_code, 401)

            page = client.get("/remote?token=abc123")
            self.assertEqual(page.status_code, 200)
            html = page.get_data(as_text=True)
            self.assertIn("TV Cast Remote", html)
            self.assertNotIn("https://", html)
            self.assertNotIn("http://", html)

            st = client.get("/api/remote/state", headers={"X-Remote-Token": "abc123"})
            self.assertEqual(st.status_code, 200)
            self.assertEqual(st.get_json()["state"], "PLAYING")

            bad = client.post("/api/remote/unknown", headers={"X-Remote-Token": "abc123"}, json={})
            self.assertEqual(bad.status_code, 400)

            res = client.post(
                "/api/remote/seek",
                headers={"X-Remote-Token": "abc123"},
                json={"position": 45},
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.get_json()["position"], 45.0)
            self.assertEqual(calls, [("seek", {"position": 45})])
            log.close()

            log_text = (root / "srv.log").read_text(encoding="utf-8")
            self.assertIn("-> 401 (missing token)", log_text)
            self.assertIn("-> 401 (invalid token)", log_text)
            self.assertIn("Phone Remote opened from", log_text)
            self.assertIn("[DEBUG:REMOTE] ip=", log_text)
            self.assertIn("POST /api/remote/unknown -> 400 (unknown action)", log_text)
            self.assertIn("POST /api/remote/seek payload={'position': 45}", log_text)

    def test_live_http_server_mounts_remote_on_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log = VerboseLogger(print_to_stdout=False, log_file=root / "live.log")
            dispatched: list[tuple[str, dict]] = []

            srv = MediaServer(
                None,
                18790,
                log,
                bind_socket=True,
                remote_get_state=lambda: {"title": "Demo", "state": "PAUSED", "position": 3.0, "duration": 60.0},
                remote_dispatch_command=lambda a, p: dispatched.append((a, p)),
            )
            srv.start()
            try:
                self.assertIsNotNone(srv.remote_token)
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
                conn.request("GET", f"/remote?token={srv.remote_token}")
                r1 = conn.getresponse()
                body = r1.read().decode("utf-8")
                self.assertEqual(r1.status, 200)
                self.assertIn("Stop Casting", body)

                conn.request(
                    "POST",
                    "/api/remote/seek",
                    body=json.dumps({"delta": 10}),
                    headers={"Content-Type": "application/json", "X-Remote-Token": srv.remote_token},
                )
                r2 = conn.getresponse()
                payload = json.loads(r2.read().decode("utf-8"))
                self.assertEqual(r2.status, 200)
                self.assertEqual(payload["title"], "Demo")
                self.assertEqual(dispatched, [("seek", {"delta": 10})])
                conn.close()
            finally:
                srv.stop()
                log.close()

    def test_controller_remote_state_dispatch_and_qr_png(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctrl = CastController(temp_dir=root / "t", state_file=root / "s.json", log_dir=root)
            try:
                a0 = AudioTrack(1, 1, 0, "aac", "tel", "Telugu", 2, True, False)
                a1 = AudioTrack(2, 2, 1, "eac3", "eng", "English", 6, False, False)
                s1 = SubtitleTrack(1, "embedded", "subrip", "eng", "English", True, False, False, False, True, 3, 0)
                info = MediaInfo(
                    path=root / "demo.mkv",
                    container_ext="mkv",
                    format_name="matroska,webm",
                    duration=120.0,
                    start_time=0.0,
                    video_codec="h264",
                    video_profile="Main",
                    pix_fmt="yuv420p",
                    width=1920,
                    height=1080,
                    audio_codec="aac",
                    audio_channels=2,
                    audio_tracks=[a0, a1],
                    subtitle_tracks=[s1],
                )
                ctrl.media_info = info
                ctrl.state = SessionState.PLAYING
                ctrl.active_cast = SimpleNamespace(
                    cast_info=SimpleNamespace(host="192.168.1.50"),
                    status=SimpleNamespace(volume_level=0.35, volume_muted=False),
                    media_controller=SimpleNamespace(status=None),
                    socket_client=None,
                    set_volume=lambda _v: None,
                    set_volume_muted=lambda _m: None,
                    disconnect=lambda timeout=3: None,
                )
                ctrl.sub_manager = SimpleNamespace(get_delay=lambda: 0.5)
                ctrl.audio_manager = SimpleNamespace(cache={}, cancel=lambda: None)
                ctrl.session = SimpleNamespace(
                    video_title="Demo Movie",
                    stream_mode="hls",
                    active_audio=a0,
                    active_sub=s1,
                    confirmed_sub_id=1,
                    burned_subs=False,
                    sub_manager=ctrl.sub_manager,
                    audio_transcode_prefs={0: False},
                    generated_temp_files=[],
                    get_position_duration_state=lambda: (25.0, 120.0, "PLAYING"),
                )

                snapshot = ctrl.get_remote_state()
                self.assertEqual(snapshot["title"], "Demo Movie")
                self.assertEqual(snapshot["tier"], "HLS")
                self.assertEqual(snapshot["active_audio_id"], 0)
                self.assertEqual(snapshot["active_subtitle_id"], 1)
                self.assertAlmostEqual(snapshot["volume"], 0.35, places=2)
                self.assertEqual(len(snapshot["audio_tracks"]), 2)
                self.assertEqual(len(snapshot["subtitle_tracks"]), 1)

                with patch.object(ctrl, "select_audio") as mock_audio, patch.object(
                    ctrl, "select_subtitle"
                ) as mock_sub, patch.object(ctrl, "seek_relative") as mock_seek:
                    ctrl.dispatch_remote_command("seek", {"delta": -10})
                    mock_seek.assert_called_once_with(-10.0)

                    # eac3 is not AAC -> auto transcodes to AAC when triggered from phone
                    ctrl.dispatch_remote_command("audio", {"track_id": 1})
                    mock_audio.assert_called_once_with(a1, True)

                    ctrl.dispatch_remote_command("subtitle", {"track_id": None})
                    mock_sub.assert_called_once_with(None)

                with patch("tvcast.gui.controller.get_local_ip_for_target", return_value="192.168.137.1"):
                    url = ctrl.get_remote_url(preferred_port=18791)
                self.assertTrue(url.startswith("http://192.168.137.1:"))
                self.assertIn(f"/remote?token={ctrl.remote_token}", url)

                png = build_qr_png_bytes(url, scale=4)
                self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
