"""Unit tests for MediaServer HTTP Range, CORS, WebVTT, and HLS routes."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from tvcast.logging_utils import VerboseLogger
from tvcast.media.subtitles import SubtitleManager
from tvcast.models import SubtitleTrack
from tvcast.server.http_server import MediaServer, parse_range_header


class HttpServerTests(unittest.TestCase):
    def test_parse_range_header_edge_cases(self) -> None:
        self.assertIsNone(parse_range_header("bytes=-10", 0))
        self.assertEqual(parse_range_header("BYTES=0-9", 100), (0, 9))
        self.assertEqual(parse_range_header("bytes=90-", 100), (90, 99))
        self.assertEqual(parse_range_header("bytes=-10", 100), (90, 99))
        self.assertIsNone(parse_range_header("bytes=100-110", 100))

    def test_video_range_subtitles_and_hls_routes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "sample.mp4"
            vid.write_bytes(b"0123456789ABCDEF")
            vtt = root / "sub_1.vtt"
            vtt.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nLine 1\n", encoding="utf-8")
            hls_dir = root / "hls" / "s1"
            hls_dir.mkdir(parents=True)
            (hls_dir / "index.m3u8").write_text("#EXTM3U\n", encoding="utf-8")

            log = VerboseLogger(verbose=False, print_to_stdout=False)
            trk = SubtitleTrack(
                track_id=1,
                source="external",
                codec="webvtt",
                language="eng",
                title=None,
                is_default=False,
                is_forced=False,
                is_sdh=False,
                is_image=False,
                is_convertible=True,
                vtt_path=vtt,
            )
            trk.ready_event.set()
            sub_mgr = SubtitleManager(vid, [trk], root, None, log)
            srv = MediaServer(vid, 8765, log, subtitle_manager=sub_mgr, hls_root=root / "hls", bind_socket=False)

            client = srv.app.test_client()
            r_full = client.get("/video")
            self.assertEqual(r_full.status_code, 200)
            self.assertEqual(r_full.data, b"0123456789ABCDEF")
            self.assertEqual(r_full.headers.get("Access-Control-Allow-Origin"), "*")

            r_part = client.get("/video", headers={"Range": "bytes=4-7"})
            self.assertEqual(r_part.status_code, 206)
            self.assertEqual(r_part.data, b"4567")
            self.assertEqual(r_part.headers.get("Content-Range"), "bytes 4-7/16")

            r_bad = client.get("/video", headers={"Range": "bytes=99-120"})
            self.assertEqual(r_bad.status_code, 416)

            r_sub = client.get("/sub/1.vtt")
            self.assertEqual(r_sub.status_code, 200)
            self.assertIn("text/vtt", r_sub.content_type)
            self.assertIn(b"Line 1", r_sub.data)

            # Query ?o= shifts cues for jumped HLS timeline without altering stored file
            vtt.write_text(
                "WEBVTT\n\n00:05.000 --> 00:07.000\nOld\n\n01:17:50.000 --> 01:17:52.000\nAt77m\n",
                encoding="utf-8",
            )
            r_sub_off = client.get("/sub/1.vtt?d=0&o=4663000")
            self.assertEqual(r_sub_off.status_code, 200)
            body = r_sub_off.data.decode("utf-8")
            self.assertNotIn("Old", body)
            self.assertIn("00:00:07.000 --> 00:00:09.000\nAt77m", body)

            r_hls = client.get("/hls/s1/index.m3u8")
            self.assertEqual(r_hls.status_code, 200)
            self.assertIn(b"#EXTM3U", r_hls.data)

            # Traversal attempt must fail cleanly
            r_trav = client.get("/hls/s1/../../sample.mp4")
            self.assertEqual(r_trav.status_code, 404)

            # Stop before start must not hang
            srv.stop()

    def test_http11_keep_alive_reuses_connection(self) -> None:
        import http.client

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "sample.mp4"
            vid.write_bytes(b"0123456789ABCDEF")
            hls_dir = root / "hls" / "s1"
            hls_dir.mkdir(parents=True)
            (hls_dir / "index.m3u8").write_text("#EXTM3U\n#EXTINF:2.0,\nseg_00000.ts\n", encoding="utf-8")
            (hls_dir / "seg_00000.ts").write_bytes(b"TSDATA")

            log = VerboseLogger(verbose=False, print_to_stdout=False)
            srv = MediaServer(vid, 18765, log, hls_root=root / "hls", bind_socket=True)
            srv.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
                try:
                    conn.request("GET", "/hls/s1/index.m3u8")
                    r1 = conn.getresponse()
                    b1 = r1.read()
                    self.assertEqual(r1.version, 11)
                    self.assertEqual(r1.status, 200)
                    self.assertIn(b"#EXTM3U", b1)

                    # Same HTTPConnection must stay open and serve next segment
                    sock_before = conn.sock
                    conn.request("GET", "/hls/s1/seg_00000.ts")
                    r2 = conn.getresponse()
                    b2 = r2.read()
                    self.assertIs(conn.sock, sock_before)
                    self.assertEqual(r2.version, 11)
                    self.assertEqual(r2.status, 200)
                    self.assertEqual(b2, b"TSDATA")
                finally:
                    conn.close()
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
