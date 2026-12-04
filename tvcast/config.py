"""Configuration constants, supported codecs/containers, and ISO-639 language tables."""

from __future__ import annotations

SAFE_CONTAINERS = {"mp4", "m4v", "mkv"}
STRICT_MP4_CONTAINERS = {"mp4", "m4v"}
SAFE_VIDEO_CODECS = {"h264"}
SAFE_AUDIO_CODECS = {"aac", "mp3"}
SAFE_PIX_FMTS = {"yuv420p", "yuvj420p"}

TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text", "utf8"}
IMAGE_SUB_CODECS = {
    "hdmv_pgs_subtitle",
    "pgssub",
    "dvd_subtitle",
    "vobsub",
    "dvb_subtitle",
    "dvbsub",
    "xsub",
}
EXTERNAL_SUB_EXTS = {".srt", ".vtt", ".ass", ".ssa"}

DEFAULT_HTTP_PORT = 8765
DEFAULT_HLS_SEGMENT_SEC = 2
DEFAULT_MAX_BITRATE_MBPS = 4.0
QUALITY_PRESETS: dict[str, float] = {
    "Balanced (4M)": 4.0,
    "Hotspot (2.5M)": 2.5,
    "High (6M)": 6.0,
}

LANG_NAMES = {
    "en": "English",
    "eng": "English",
    "te": "Telugu",
    "tel": "Telugu",
    "hi": "Hindi",
    "hin": "Hindi",
    "ta": "Tamil",
    "tam": "Tamil",
    "ml": "Malayalam",
    "mal": "Malayalam",
    "kn": "Kannada",
    "kan": "Kannada",
    "mr": "Marathi",
    "mar": "Marathi",
    "bn": "Bengali",
    "ben": "Bengali",
    "gu": "Gujarati",
    "guj": "Gujarati",
    "pa": "Punjabi",
    "pan": "Punjabi",
    "ur": "Urdu",
    "urd": "Urdu",
    "es": "Spanish",
    "spa": "Spanish",
    "fr": "French",
    "fre": "French",
    "fra": "French",
    "de": "German",
    "ger": "German",
    "deu": "German",
    "it": "Italian",
    "ita": "Italian",
    "pt": "Portuguese",
    "por": "Portuguese",
    "ru": "Russian",
    "rus": "Russian",
    "ja": "Japanese",
    "jpn": "Japanese",
    "ko": "Korean",
    "kor": "Korean",
    "zh": "Chinese",
    "chi": "Chinese",
    "zho": "Chinese",
    "ar": "Arabic",
    "ara": "Arabic",
    "tr": "Turkish",
    "tur": "Turkish",
    "nl": "Dutch",
    "dut": "Dutch",
    "nld": "Dutch",
    "pl": "Polish",
    "pol": "Polish",
    "vi": "Vietnamese",
    "vie": "Vietnamese",
    "th": "Thai",
    "tha": "Thai",
    "id": "Indonesian",
    "ind": "Indonesian",
}

ISO_639_1 = {
    "eng": "en",
    "tel": "te",
    "hin": "hi",
    "tam": "ta",
    "mal": "ml",
    "kan": "kn",
    "mar": "mr",
    "ben": "bn",
    "guj": "gu",
    "pan": "pa",
    "urd": "ur",
    "spa": "es",
    "fre": "fr",
    "fra": "fr",
    "ger": "de",
    "deu": "de",
    "ita": "it",
    "por": "pt",
    "rus": "ru",
    "jpn": "ja",
    "kor": "ko",
    "chi": "zh",
    "zho": "zh",
    "ara": "ar",
    "tur": "tr",
    "dut": "nl",
    "nld": "nl",
    "pol": "pl",
    "vie": "vi",
    "tha": "th",
    "ind": "id",
}

CONTENT_TYPE_MAP = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".m3u8": "application/x-mpegURL",
}

VPN_KEYWORDS = (
    "wireguard",
    "openvpn",
    "nord",
    "mullvad",
    "proton",
    "tailscale",
    "zerotier",
    "cisco",
    "anyconnect",
    "fortinet",
    "pulse",
    "expressvpn",
    "surfshark",
    "tap-windows",
    "wintun",
)
