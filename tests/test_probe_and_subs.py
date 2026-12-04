"""Unit tests for media probing, external subtitle discovery, compatibility checks, and WebVTT."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tvcast.logging_utils import VerboseLogger, get_content_type, languages_match, normalize_source_input, parse_seek_arg
from tvcast.media.probe import assess_compatibility, discover_external_subtitles, inspect_media
from tvcast.media.subtitles import clean_webvtt_text, shift_webvtt_text
from tvcast.network import local_port_matches, parse_firewall_registry_rule


class ProbeAndSubtitlesTests(unittest.TestCase):
    def test_external_subtitles_ignores_non_lang_tokens_and_supports_region(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            video = root / "Movie.mkv"
            video.write_bytes(b"")
            (root / "Movie.web.aac.en-US.forced.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8")
            (root / "Movie.sdh.hi.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhello\n", encoding="utf-8")

            subs = discover_external_subtitles(video, start_track_id=1)
            self.assertEqual(len(subs), 2)
            # First file should pick 'hi' (Hindi), second should pick 'en-us' (not 'web' or 'aac')
            by_name = {s.external_path.name: s for s in subs if s.external_path}
            s_en = by_name["Movie.web.aac.en-US.forced.srt"]
            self.assertEqual(s_en.language, "en-us")
            self.assertTrue(s_en.is_forced)
            self.assertIn("web", (s_en.title or "").lower())

            s_hi = by_name["Movie.sdh.hi.vtt"]
            self.assertEqual(s_hi.language, "hi")
            self.assertTrue(s_hi.is_sdh)

    def test_inspect_media_skips_attached_pic_and_infers_remote_ext(self) -> None:
        fake_probe = {
            "format": {"format_name": "matroska,webm", "duration": "120.5", "start_time": "0.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "mjpeg",
                    "disposition": {"attached_pic": 1},
                },
                {
                    "index": 1,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "pix_fmt": "yuv420p",
                    "width": 1920,
                    "height": 1080,
                    "disposition": {"attached_pic": 0},
                },
                {
                    "index": 2,
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "channels": 2,
                    "tags": {"language": "eng", "title": "English Stereo"},
                    "disposition": {"default": 1},
                },
            ],
        }
        log = VerboseLogger(verbose=False, print_to_stdout=False)
        with patch("tvcast.media.probe.run_subprocess") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = json.dumps(fake_probe)
            mock_run.return_value.stderr = ""

            info = inspect_media("https://example.com/stream?id=42", "ffprobe", log)
            self.assertEqual(info.video_codec, "h264")
            self.assertEqual(info.video_stream_index, 1)
            self.assertEqual(info.container_ext, "mkv")
            self.assertEqual(get_content_type(info.path, info.format_name), "video/x-matroska")
            report = assess_compatibility(info)
            self.assertTrue(report.is_safe)

    def test_webvtt_clean_and_shift(self) -> None:
        raw = "\ufeff1\r\n00:00:01.000 --> 00:00:03.000\r\n{\\an8}Hello\r\nm 0 0 l 10 10\r\n\r\n"
        cleaned = clean_webvtt_text(raw)
        self.assertTrue(cleaned.startswith("WEBVTT"))
        self.assertIn("Hello", cleaned)
        self.assertNotIn("{\\an8}", cleaned)
        self.assertNotIn("m 0 0", cleaned)

        shifted = shift_webvtt_text(cleaned, 1.5)
        self.assertIn("00:00:02.500 --> 00:00:04.500", shifted)

        # HLS offset normalization + dropping past cues + keeping straddling cue
        vtt_multi = clean_webvtt_text(
            "WEBVTT\n\n"
            "00:55.000 --> 00:57.000\nEarly cue\n\n"
            "01:17:42.500 --> 01:17:45.000\nStraddle cue\n\n"
            "01:17:50.000 --> 01:17:53.000\nScene cue\n"
        )
        self.assertIn("00:00:55.000 --> 00:00:57.000", vtt_multi)
        hls_shifted = shift_webvtt_text(vtt_multi, -4663.0, drop_before_zero=True)
        self.assertNotIn("Early cue", hls_shifted)
        self.assertIn("00:00:00.000 --> 00:00:02.000\nStraddle cue", hls_shifted)
        self.assertIn("00:00:07.000 --> 00:00:10.000\nScene cue", hls_shifted)

    def test_language_and_seek_helpers(self) -> None:
        self.assertTrue(languages_match("en", "eng"))
        self.assertTrue(languages_match("deu", "ger"))
        self.assertTrue(languages_match("en-US", "English"))
        self.assertFalse(languages_match("und", "eng"))
        self.assertEqual(parse_seek_arg("1:02:03"), 3723.0)
        self.assertIsNone(parse_seek_arg("-5"))
        self.assertEqual(normalize_source_input('"https://example.com/a.mp4"'), ("https://example.com/a.mp4", True))

    def test_firewall_registry_rule_parser_and_local_log_file(self) -> None:
        raw = "v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=6|Profile=Private|Profile=Public|LPort=8765|Name=Cast|"
        parsed = parse_firewall_registry_rule("fallback", raw)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["DisplayName"], "Cast")
        self.assertTrue(local_port_matches(parsed["LocalPort"], 8765))
        self.assertFalse(local_port_matches(parsed["LocalPort"], 9000))

        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / "test.log"
            logger = VerboseLogger(verbose=False, print_to_stdout=False, log_file=log_file)
            logger.info("hello info")
            logger.debug("CAT", "hidden debug still persisted")
            logger.close()
            txt = log_file.read_text(encoding="utf-8")
            self.assertIn("hello info", txt)
            self.assertIn("[DEBUG:CAT] hidden debug still persisted", txt)


if __name__ == "__main__":
    unittest.main()
