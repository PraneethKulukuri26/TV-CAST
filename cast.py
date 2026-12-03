"""Laptop-to-TV Chromecast local video caster (CLI with multi-track audio & subtitles)."""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from flask import Flask, Response, request
import pychromecast
from werkzeug.serving import make_server

if sys.platform == "win32":
    import msvcrt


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


@dataclass
class AudioTrack:
    num: int
    stream_index: int
    audio_ordinal: int
    codec: str
    language: str | None
    title: str | None
    channels: int | None
    is_default: bool
    is_forced: bool

    @property
    def bcp47_lang(self) -> str | None:
        if not self.language or self.language.lower() == "und":
            return None
        low = self.language.lower()
        return ISO_639_1.get(low, low)

    @property
    def label(self) -> str:
        return format_track_name(self.language, self.title, self.num)


@dataclass
class SubtitleTrack:
    track_id: int
    source: str  # "embedded" or "external"
    codec: str
    language: str | None
    title: str | None
    is_default: bool
    is_forced: bool
    is_sdh: bool
    is_image: bool
    is_convertible: bool
    stream_index: int | None = None
    sub_ordinal: int | None = None
    external_path: Path | None = None
    vtt_path: Path | None = None
    failed: bool = False
    error_msg: str | None = None
    ready_event: threading.Event = field(default_factory=threading.Event, repr=False)

    @property
    def bcp47_lang(self) -> str:
        if not self.language or self.language.lower() == "und":
            return "en"
        low = self.language.lower()
        return ISO_639_1.get(low, low[:2] if len(low) == 3 else low)

    @property
    def label(self) -> str:
        base = format_track_name(self.language, self.title, self.track_id)
        if self.is_sdh and "sdh" not in base.lower():
            return f"{base} SDH"
        return base


@dataclass
class MediaInfo:
    path: Path
    container_ext: str
    format_name: str
    duration: float | None
    start_time: float
    video_codec: str | None
    video_profile: str | None
    pix_fmt: str | None
    width: int | None
    height: int | None
    audio_codec: str | None
    audio_channels: int | None
    audio_tracks: list[AudioTrack] = field(default_factory=list)
    subtitle_tracks: list[SubtitleTrack] = field(default_factory=list)


@dataclass
class CompatibilityReport:
    is_safe: bool
    container_only_issue: bool
    risks: list[str]
    info: MediaInfo


class VerboseLogger:
    """Thread-safe printer for normal status and --verbose diagnostic logs."""

    def __init__(self, verbose: bool) -> None:
        self.verbose = verbose
        self._lock = threading.Lock()

    def info(self, msg: str) -> None:
        with self._lock:
            print(msg, flush=True)

    def debug(self, category: str, msg: str) -> None:
        if not self.verbose:
            return
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        with self._lock:
            print(f"[{ts}] [VERBOSE:{category}] {msg}", flush=True)


def format_seconds(seconds: float | None) -> str:
    """Format seconds as HH:MM:SS or MM:SS."""
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(seconds)
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_channels(channels: int | None) -> str:
    """Format channel count as 2.0 / 5.1 / 7.1."""
    if not channels:
        return "?"
    mapping = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}
    return mapping.get(channels, f"{channels}ch")


def format_track_name(lang_code: str | None, title: str | None, fallback_num: int) -> str:
    """Produce a readable language/title label, handling 'und' or missing tags."""
    if lang_code and lang_code.lower() != "und":
        low = lang_code.lower()
        name = LANG_NAMES.get(low, low.upper())
        if title and title.strip() and title.strip().lower() not in (name.lower(), low, "/us"):
            return f"{name} ({title.strip()})"
        return name
    if title and title.strip() and title.strip() != "/us":
        return title.strip()
    return f"Track {fallback_num}"


def _languages_match(lang_a: str | None, lang_b: str | None) -> bool:
    """Compare two language codes or names loosely (e.g. 'eng' == 'en' == 'English')."""
    if not lang_a or not lang_b:
        return False
    a = lang_a.strip().lower()
    b = lang_b.strip().lower()
    if a == "und" or b == "und":
        return False
    if a == b:
        return True
    norm_a = ISO_639_1.get(a, LANG_NAMES.get(a, a)).lower()
    norm_b = ISO_639_1.get(b, LANG_NAMES.get(b, b)).lower()
    name_a = LANG_NAMES.get(a, a).lower()
    name_b = LANG_NAMES.get(b, b).lower()
    return norm_a == norm_b or name_a == name_b


def parse_seek_arg(raw: str) -> float | None:
    """Parse seconds (e.g. '120', '90.5') or timestamp ('01:30', '1:02:03')."""
    raw = raw.strip()
    if not raw:
        return None
    if ":" in raw:
        parts = raw.split(":")
        if len(parts) not in (2, 3):
            return None
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if any(n < 0 for n in nums):
            return None
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    try:
        val = float(raw)
        return val if val >= 0 else None
    except ValueError:
        return None


def get_content_type(file_path: Path) -> str:
    """Return a Cast-friendly MIME Content-Type for the video file."""
    ext = file_path.suffix.lower()
    if ext in CONTENT_TYPE_MAP:
        return CONTENT_TYPE_MAP[ext]
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or "application/octet-stream"


# ---------------------------------------------------------------------------
# Windows networking checks
# ---------------------------------------------------------------------------

def _run_powershell_json(script: str, timeout: int = 12) -> dict[str, Any] | None:
    """Execute a PowerShell script via EncodedCommand and parse JSON output."""
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-EncodedCommand", encoded],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return None


def _rule_covers_profile(rule_profile: str, active_categories: set[str]) -> bool:
    """Return True if a Windows Firewall rule profile string applies to active profiles."""
    if not rule_profile:
        return False
    norm = rule_profile.lower()
    if "any" in norm:
        return True
    for cat in active_categories:
        cat_l = cat.lower()
        if cat_l == "domainauthenticated" and "domain" in norm:
            return True
        if cat_l in norm:
            return True
    return False


def check_windows_networking(port: int, log: VerboseLogger) -> None:
    """Run startup Windows network profile, firewall, and adapter checks."""
    print("\n=== Windows Networking Checks ===")
    if sys.platform != "win32":
        print("[SKIP] Not running on Windows; skipping Windows Firewall/profile checks.")
        return

    ps_script = f"""
$profiles = @(Get-NetConnectionProfile -ErrorAction SilentlyContinue | ForEach-Object {{
    [PSCustomObject]@{{
        InterfaceAlias = $_.InterfaceAlias
        Name = $_.Name
        Category = $_.NetworkCategory.ToString()
        IPv4Connectivity = $_.IPv4Connectivity.ToString()
    }}
}})

$fwProfiles = @(Get-NetFirewallProfile -ErrorAction SilentlyContinue | ForEach-Object {{
    [PSCustomObject]@{{
        Name = $_.Name
        Enabled = [bool]$_.Enabled
        DefaultInboundAction = $_.DefaultInboundAction.ToString()
    }}
}})

$portRules = @(
    Get-NetFirewallPortFilter -ErrorAction SilentlyContinue |
    Where-Object {{ $_.Protocol -eq 'TCP' -and ($_.LocalPort -eq '{port}' -or $_.LocalPort -contains '{port}') }} |
    ForEach-Object {{
        $rule = $_ | Get-NetFirewallRule -ErrorAction SilentlyContinue
        if ($rule -and $rule.Enabled -eq 'True' -and $rule.Direction -eq 'Inbound' -and $rule.Action -eq 'Allow') {{
            $af = $rule | Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue
            [PSCustomObject]@{{
                DisplayName = $rule.DisplayName
                Profile = $rule.Profile.ToString()
                Program = $af.Program
            }}
        }}
    }}
)

$pythonRules = @(
    Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue |
    Where-Object {{ $_.Program -like '*python*' }} |
    ForEach-Object {{
        $rule = $_ | Get-NetFirewallRule -ErrorAction SilentlyContinue
        if ($rule -and $rule.Enabled -eq 'True' -and $rule.Direction -eq 'Inbound' -and $rule.Action -eq 'Allow') {{
            $pf = $rule | Get-NetFirewallPortFilter -ErrorAction SilentlyContinue
            if (-not $pf -or $pf.Protocol -eq 'Any' -or $pf.Protocol -eq 'TCP') {{
                [PSCustomObject]@{{
                    DisplayName = $rule.DisplayName
                    Profile = $rule.Profile.ToString()
                    Program = $_.Program
                    LocalPort = $pf.LocalPort
                }}
            }}
        }}
    }}
)

$adapters = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object {{ $_.IPAddress -ne '127.0.0.1' -and $_.IPAddress -notlike '169.254.*' }} |
    ForEach-Object {{
        $ad = Get-NetAdapter -InterfaceIndex $_.InterfaceIndex -ErrorAction SilentlyContinue
        [PSCustomObject]@{{
            InterfaceAlias = $_.InterfaceAlias
            IPAddress = $_.IPAddress
            Description = if ($ad) {{ $ad.InterfaceDescription }} else {{ '' }}
            Status = if ($ad) {{ $ad.Status.ToString() }} else {{ '' }}
        }}
    }}
)

[PSCustomObject]@{{
    NetProfiles = $profiles
    FwProfiles = $fwProfiles
    PortRules = $portRules
    PythonRules = $pythonRules
    Adapters = $adapters
}} | ConvertTo-Json -Depth 5
"""

    data = _run_powershell_json(ps_script)
    if data is None:
        print("[FAIL] Could not query Windows Firewall / network profile via PowerShell.")
        print("       Ensure PowerShell NetSecurity cmdlets are available.")
        return

    log.debug("NET", f"Network probe data: {json.dumps(data)}")

    # 1. Active network profile check (Public vs Private)
    net_profiles = data.get("NetProfiles") or []
    active_categories: set[str] = set()
    public_profiles: list[str] = []

    for prof in net_profiles:
        cat = str(prof.get("Category", ""))
        alias = str(prof.get("InterfaceAlias", ""))
        name = str(prof.get("Name", ""))
        if cat:
            active_categories.add(cat)
        if cat.lower() == "public":
            public_profiles.append(f"{alias} ({name})")

    if not net_profiles:
        print("[FAIL] No active network connection profiles detected.")
    elif public_profiles:
        print(
            "[FAIL] Active network profile is PUBLIC: "
            + ", ".join(public_profiles)
        )
        print(
            "       Public profiles often block mDNS device discovery and inbound TV connections."
        )
        print(
            "       Recommended: switch your Wi-Fi/network profile to Private in Windows Settings."
        )
    else:
        summary = ", ".join(
            f"{p.get('InterfaceAlias')}={p.get('Category')}" for p in net_profiles
        )
        print(f"[PASS] Active network profile(s): {summary}")

    # 2. Windows Firewall inbound port check
    fw_profiles = data.get("FwProfiles") or []
    port_rules = data.get("PortRules") or []
    python_rules = data.get("PythonRules") or []

    if not active_categories:
        active_categories = {"Private", "Public"}

    matching_port_rules = [
        r for r in port_rules if _rule_covers_profile(str(r.get("Profile", "")), active_categories)
    ]
    matching_python_rules = [
        r for r in python_rules
        if _rule_covers_profile(str(r.get("Profile", "")), active_categories)
        and (
            str(r.get("LocalPort", "Any")) in ("Any", str(port))
            or (isinstance(r.get("LocalPort"), list) and str(port) in [str(x) for x in r["LocalPort"]])
        )
    ]

    # Determine if any active profile has Firewall enabled with default Block (or NotConfigured = Block)
    fw_blocking_profiles: list[str] = []
    for fwp in fw_profiles:
        pname = str(fwp.get("Name", ""))
        enabled = bool(fwp.get("Enabled", True))
        inbound = str(fwp.get("DefaultInboundAction", "Block"))
        if (
            _rule_covers_profile(pname, active_categories)
            and enabled
            and inbound.lower() in ("block", "notconfigured")
        ):
            fw_blocking_profiles.append(pname)

    current_py_paths = {
        os.path.normcase(os.path.realpath(p))
        for p in (sys.executable, getattr(sys, "_base_executable", None))
        if p
    }
    matching_python_rules = [
        r for r in matching_python_rules
        if os.path.normcase(os.path.expandvars(str(r.get("Program", "")))) in current_py_paths
    ]

    if not fw_blocking_profiles:
        print(f"[PASS] Windows Firewall is not blocking inbound port {port} on active profiles.")
    elif matching_port_rules:
        names = ", ".join(str(r.get("DisplayName")) for r in matching_port_rules[:3])
        print(f"[PASS] Windows Firewall allows inbound TCP port {port} (rule: {names}).")
    elif matching_python_rules:
        names = ", ".join(str(r.get("DisplayName")) for r in matching_python_rules[:3])
        print(
            f"[PASS] Windows Firewall has an inbound Allow rule for Python ({names}); "
            f"port {port} should be reachable."
        )
    else:
        print(
            f"[FAIL] Windows Firewall will likely block inbound TCP port {port} "
            f"(active profile(s): {', '.join(fw_blocking_profiles)}; default inbound = Block)."
        )
        print("       To allow it, run this command in an Administrator PowerShell (not run automatically):")
        print(
            f'       New-NetFirewallRule -DisplayName "Laptop-to-TV Cast (HTTP {port})" '
            f'-Direction Inbound -Protocol TCP -LocalPort {port} -Action Allow -Profile Private,Public'
        )

    # 3. Active IPv4 / VPN sanity check
    adapters = data.get("Adapters") or []
    up_adapters = [a for a in adapters if str(a.get("Status", "")).lower() == "up"]
    if not up_adapters:
        print("[FAIL] No active non-loopback IPv4 network adapters found.")
    else:
        ip_list = ", ".join(f"{a.get('InterfaceAlias')}: {a.get('IPAddress')}" for a in up_adapters)
        print(f"[PASS] Active IPv4 interface(s): {ip_list}")

    vpn_adapters = [
        a for a in up_adapters
        if any(
            kw in f"{a.get('InterfaceAlias', '')} {a.get('Description', '')}".lower()
            for kw in VPN_KEYWORDS
        )
    ]
    if vpn_adapters:
        vpn_names = ", ".join(str(a.get("InterfaceAlias")) for a in vpn_adapters)
        print(
            f"[WARN] Possible VPN adapter active ({vpn_names}). "
            "VPNs can block mDNS discovery or misroute local traffic."
        )


def get_local_ip_for_target(target_ip: str | None) -> str:
    """Detect the laptop's active LAN IP at runtime (preferring route to target_ip)."""
    probe_targets = []
    if target_ip:
        probe_targets.append((target_ip, 8009))
    probe_targets.extend([("8.8.8.8", 80), ("192.168.1.1", 80)])

    for host, port in probe_targets:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((host, port))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
        except OSError:
            pass
        finally:
            sock.close()

    # Fallback via hostname resolution
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except OSError:
        pass

    raise RuntimeError(
        "Could not detect an active local LAN IPv4 address. "
        "Ensure Wi-Fi or Hotspot is connected."
    )


# ---------------------------------------------------------------------------
# Media format inspection & optional user-confirmed remux / transcode
# ---------------------------------------------------------------------------

def print_ffmpeg_install_instructions() -> None:
    print("\nffmpeg / ffprobe was not found on PATH.")
    print("To install FFmpeg on Windows, run one of the following in PowerShell:")
    print("  winget install Gyan.FFmpeg")
    print("  # or with Chocolatey: choco install ffmpeg")
    print("  # or download static builds from https://www.gyan.dev/ffmpeg/builds/ and add bin/ to PATH.")
    print("Restart your terminal after installing.")


def discover_external_subtitles(
    video_path: Path, start_track_id: int
) -> list[SubtitleTrack]:
    """Find external .srt/.vtt/.ass/.ssa subtitle files matching the video base name."""
    results: list[SubtitleTrack] = []
    base_stem = video_path.stem.lower()
    parent = video_path.parent
    if not parent.is_dir():
        return results

    candidates: list[Path] = []
    for entry in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file():
            continue
        ext = entry.suffix.lower()
        if ext not in EXTERNAL_SUB_EXTS:
            continue
        stem_low = entry.stem.lower()
        if stem_low == base_stem or stem_low.startswith(base_stem + "."):
            candidates.append(entry)

    track_id = start_track_id
    for sub_path in candidates:
        suffix_part = sub_path.stem[len(video_path.stem):].lstrip(".")
        tokens = [t for t in suffix_part.split(".") if t]
        lang: str | None = None
        is_forced = False
        is_sdh = False
        title_parts: list[str] = []

        for tok in tokens:
            low = tok.lower()
            if low == "forced":
                is_forced = True
            elif low in ("sdh", "cc", "hi"):
                is_sdh = True
            elif lang is None and (low in LANG_NAMES or low in ISO_639_1 or (2 <= len(low) <= 3 and low.isalpha())):
                lang = low
            else:
                title_parts.append(tok)

        ext_codec = sub_path.suffix.lower().lstrip(".")
        codec_name = "subrip" if ext_codec == "srt" else ("webvtt" if ext_codec == "vtt" else ext_codec)
        results.append(
            SubtitleTrack(
                track_id=track_id,
                source="external",
                codec=codec_name,
                language=lang,
                title=(" ".join(title_parts) if title_parts else None),
                is_default=False,
                is_forced=is_forced,
                is_sdh=is_sdh,
                is_image=False,
                is_convertible=True,
                external_path=sub_path,
            )
        )
        track_id += 1

    return results


def inspect_media(video_path: Path, ffprobe_bin: str, log: VerboseLogger) -> MediaInfo:
    """Run ffprobe to inspect container, video stream, and all audio & subtitle tracks."""
    cmd = [
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(f"ffprobe failed to inspect {video_path}: {res.stderr.strip()}")

    data = json.loads(res.stdout)
    log.debug("FFPROBE", json.dumps(data))

    fmt = data.get("format", {})
    streams = data.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)

    duration = None
    if fmt.get("duration") is not None:
        try:
            duration = float(fmt["duration"])
        except ValueError:
            duration = None

    start_time = 0.0
    for src_obj in (fmt, video_stream or {}):
        if src_obj.get("start_time") is not None:
            try:
                val = float(src_obj["start_time"])
                if abs(val) > abs(start_time):
                    start_time = val
            except ValueError:
                pass

    audio_tracks: list[AudioTrack] = []
    audio_ord = 0
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        tags = s.get("tags") or {}
        disp = s.get("disposition") or {}
        audio_tracks.append(
            AudioTrack(
                num=len(audio_tracks) + 1,
                stream_index=int(s["index"]),
                audio_ordinal=audio_ord,
                codec=str(s.get("codec_name") or "unknown"),
                language=tags.get("language"),
                title=tags.get("title"),
                channels=(int(s["channels"]) if s.get("channels") else None),
                is_default=bool(disp.get("default")),
                is_forced=bool(disp.get("forced")),
            )
        )
        audio_ord += 1

    subtitle_tracks: list[SubtitleTrack] = []
    sub_ord = 0
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        tags = s.get("tags") or {}
        disp = s.get("disposition") or {}
        codec = str(s.get("codec_name") or "unknown").lower()
        title = tags.get("title")
        is_image = codec in IMAGE_SUB_CODECS
        is_convertible = codec in TEXT_SUB_CODECS
        is_sdh = bool(disp.get("hearing_impaired")) or bool(title and "sdh" in title.lower())
        subtitle_tracks.append(
            SubtitleTrack(
                track_id=len(subtitle_tracks) + 1,
                source="embedded",
                codec=codec,
                language=tags.get("language"),
                title=title,
                is_default=bool(disp.get("default")),
                is_forced=bool(disp.get("forced")),
                is_sdh=is_sdh,
                is_image=is_image,
                is_convertible=is_convertible,
                stream_index=int(s["index"]),
                sub_ordinal=sub_ord,
            )
        )
        sub_ord += 1

    ext_subs = discover_external_subtitles(video_path, len(subtitle_tracks) + 1)
    subtitle_tracks.extend(ext_subs)

    primary_audio = next((a for a in audio_tracks if a.is_default), audio_tracks[0] if audio_tracks else None)

    info = MediaInfo(
        path=video_path,
        container_ext=video_path.suffix.lower().lstrip("."),
        format_name=str(fmt.get("format_name", "")),
        duration=duration,
        start_time=start_time,
        video_codec=(video_stream.get("codec_name") if video_stream else None),
        video_profile=(video_stream.get("profile") if video_stream else None),
        pix_fmt=(video_stream.get("pix_fmt") if video_stream else None),
        width=(int(video_stream["width"]) if video_stream and video_stream.get("width") else None),
        height=(int(video_stream["height"]) if video_stream and video_stream.get("height") else None),
        audio_codec=(primary_audio.codec if primary_audio else None),
        audio_channels=(primary_audio.channels if primary_audio else None),
        audio_tracks=audio_tracks,
        subtitle_tracks=subtitle_tracks,
    )

    log.debug(
        "TRACKS",
        f"audio={[(a.num, a.stream_index, a.label, a.codec, a.channels, a.is_default) for a in audio_tracks]} "
        f"subs={[(s.track_id, s.source, s.stream_index, s.label, s.codec, s.is_image, s.is_forced) for s in subtitle_tracks]} "
        f"start_time={start_time}",
    )
    return info


def _format_audio_entry(a: AudioTrack) -> str:
    flags = []
    if a.is_default:
        flags.append("[default]")
    if a.is_forced:
        flags.append("[forced]")
    flag_str = (" " + " ".join(flags)) if flags else ""
    return f"{a.num}) {a.label} ({a.codec}, {format_channels(a.channels)}){flag_str}"


def _format_sub_entry(s: SubtitleTrack) -> str:
    flags = []
    if s.source == "external":
        flags.append("[external]")
    if s.is_default:
        flags.append("[default]")
    if s.is_forced:
        flags.append("[forced]")
    flag_str = (" " + " ".join(flags)) if flags else ""
    if s.is_image:
        codec_desc = f"{s.codec} - image, cannot be shown as text"
    elif not s.is_convertible:
        codec_desc = f"{s.codec} - unsupported text format"
    else:
        codec_desc = s.codec
    return f"{s.track_id}) {s.label} ({codec_desc}){flag_str}"


def print_tracks(info: MediaInfo) -> None:
    """Print numbered audio and subtitle track lists."""
    if not info.audio_tracks:
        print("Audio:     none")
    elif len(info.audio_tracks) <= 4:
        print("Audio:     " + "  ".join(_format_audio_entry(a) for a in info.audio_tracks))
    else:
        print("Audio:")
        for a in info.audio_tracks:
            print(f"  {_format_audio_entry(a)}")

    if not info.subtitle_tracks:
        print("Subtitles: none")
    elif len(info.subtitle_tracks) <= 4:
        print("Subtitles: " + "  ".join(_format_sub_entry(s) for s in info.subtitle_tracks))
    else:
        print("Subtitles:")
        for s in info.subtitle_tracks:
            print(f"  {_format_sub_entry(s)}")

    if abs(info.start_time) > 0.25:
        print(
            f"[NOTE] Container start timestamp is {info.start_time:+.3f}s (non-zero). "
            "FFmpeg timestamps will be preserved as-is so subtitles remain aligned."
        )


def resolve_initial_audio(info: MediaInfo, audio_spec: str | None) -> AudioTrack | None:
    """Select initial audio track from --audio <index|lang> or file default."""
    if not info.audio_tracks:
        if audio_spec:
            print(f"[WARN] File has no audio tracks; ignoring --audio {audio_spec!r}.")
        return None

    if not audio_spec:
        return next((a for a in info.audio_tracks if a.is_default), info.audio_tracks[0])

    spec = audio_spec.strip()
    if spec.isdigit():
        idx = int(spec)
        for a in info.audio_tracks:
            if a.num == idx:
                return a
        raise SystemExit(
            f"Error: Audio track #{idx} not found. Available: 1..{len(info.audio_tracks)}."
        )

    for a in info.audio_tracks:
        if _languages_match(spec, a.language) or spec.lower() in a.label.lower():
            return a
    raise SystemExit(
        f"Error: No audio track matching {audio_spec!r}. Use --list-tracks to see available tracks."
    )


def resolve_initial_subtitle(
    info: MediaInfo,
    sub_spec: str | None,
    chosen_audio: AudioTrack | None,
) -> SubtitleTrack | None:
    """Select initial subtitle track from --sub <index|lang|off> or forced-track rule."""
    if not info.subtitle_tracks:
        if sub_spec and sub_spec.strip().lower() != "off":
            print(f"[WARN] File has no subtitle tracks; ignoring --sub {sub_spec!r}.")
        return None

    if sub_spec is None:
        # Default: off, unless a forced subtitle track exists in the chosen audio language
        if chosen_audio and chosen_audio.language:
            for s in info.subtitle_tracks:
                if s.is_forced and s.is_convertible and _languages_match(s.language, chosen_audio.language):
                    return s
        return None

    spec = sub_spec.strip()
    if spec.lower() == "off":
        return None

    if spec.isdigit():
        idx = int(spec)
        for s in info.subtitle_tracks:
            if s.track_id == idx:
                return s
        raise SystemExit(
            f"Error: Subtitle track #{idx} not found. Available: 1..{len(info.subtitle_tracks)}."
        )

    matches = [
        s for s in info.subtitle_tracks
        if _languages_match(spec, s.language) or spec.lower() in s.label.lower()
    ]
    if not matches:
        raise SystemExit(
            f"Error: No subtitle track matching {sub_spec!r}. Use --list-tracks to see available tracks."
        )
    # Prefer convertible text track over image track if both match
    text_match = next((s for s in matches if s.is_convertible), None)
    return text_match or matches[0]


def assess_compatibility(
    info: MediaInfo, selected_audio: AudioTrack | None = None
) -> CompatibilityReport:
    """Evaluate Chromecast / Google TV playback safety without forcing MKV conversion."""
    risks: list[str] = []

    container_ok = (
        info.container_ext in SAFE_CONTAINERS
        and (
            "mp4" in info.format_name.lower()
            or "matroska" in info.format_name.lower()
        )
    )
    if not container_ok:
        risks.append(
            f"Container is .{info.container_ext or '?'} ({info.format_name}); "
            "Chromecast works most reliably with MP4 or MKV."
        )

    video_ok = True
    if not info.video_codec:
        video_ok = False
        risks.append("No video stream detected.")
    elif info.video_codec.lower() not in SAFE_VIDEO_CODECS:
        video_ok = False
        codec_upper = info.video_codec.upper()
        if info.video_codec.lower() in {"hevc", "h265", "av1"}:
            risks.append(
                f"Video codec is {codec_upper}. Some newer TCL Google TVs play it, "
                "but many models or Chromecast receivers reject it or stutter (H.264 is the safe baseline)."
            )
        else:
            risks.append(
                f"Video codec is {codec_upper}, which Chromecast does not reliably support (H.264 is safe)."
            )
    elif info.pix_fmt and info.pix_fmt.lower() not in SAFE_PIX_FMTS:
        video_ok = False
        risks.append(
            f"H.264 pixel format is {info.pix_fmt} (e.g. 10-bit), which hardware Cast decoders often reject (8-bit yuv420p is safe)."
        )

    audio_codec = selected_audio.codec if selected_audio else info.audio_codec
    audio_ok = True
    if audio_codec and audio_codec.lower() not in SAFE_AUDIO_CODECS:
        audio_ok = False
        acodec_upper = audio_codec.upper()
        if audio_codec.lower() in {"ac3", "eac3", "dts", "truehd"}:
            risks.append(
                f"Audio codec is {acodec_upper} (surround codec). Chromecast receivers frequently fail or play silent video with AC3/DTS/TrueHD (AAC is safe)."
            )
        else:
            risks.append(
                f"Audio codec is {acodec_upper}, which may not play on Chromecast (AAC is safe)."
            )

    is_safe = container_ok and video_ok and audio_ok
    container_only_issue = (not container_ok) and video_ok and audio_ok
    return CompatibilityReport(
        is_safe=is_safe,
        container_only_issue=container_only_issue,
        risks=risks,
        info=info,
    )


_VTT_CUE_RE = re.compile(
    r"^(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})(.*)$"
)


def _hms_to_ms(hrs: str | None, mins: str, secs: str, ms: str) -> int:
    h = int(hrs) if hrs else 0
    return ((h * 3600) + (int(mins) * 60) + int(secs)) * 1000 + int(ms)


def _ms_to_vtt_ts(total_ms: int) -> str:
    if total_ms < 0:
        total_ms = 0
    hrs, rem = divmod(total_ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{ms:03d}"


def shift_webvtt_text(vtt_text: str, delay_sec: float) -> str:
    """Shift all WebVTT cue timestamps by delay_sec seconds (clamped >= 0)."""
    if abs(delay_sec) < 1e-6:
        return vtt_text
    shift_ms = int(round(delay_sec * 1000))
    out_lines: list[str] = []
    for line in vtt_text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        eol = line[len(stripped):]
        m = _VTT_CUE_RE.match(stripped)
        if m:
            h1, m1, s1, ms1, h2, m2, s2, ms2, tail = m.groups()
            t1 = _hms_to_ms(h1, m1, s1, ms1) + shift_ms
            t2 = _hms_to_ms(h2, m2, s2, ms2) + shift_ms
            if t2 <= 0 and t1 <= 0:
                # Keep cue at 00:00:00.000 rather than dropping cue headers
                t1, t2 = 0, 1
            else:
                t1 = max(0, t1)
                t2 = max(t1 + 1, t2)
            out_lines.append(f"{_ms_to_vtt_ts(t1)} --> {_ms_to_vtt_ts(t2)}{tail}{eol}")
        else:
            out_lines.append(line)
    return "".join(out_lines)


def _run_ffmpeg_conversion(
    ffmpeg_bin: str,
    src_path: Path,
    remux_only: bool,
    copy_video_transcode_audio: bool,
    audio_ordinal: int = 0,
    burn_sub_ordinal: int | None = None,
) -> Path:
    """Remux, transcode, or burn-in an image subtitle to a temporary MP4 file."""
    fd, tmp_name = tempfile.mkstemp(prefix="cast_tmp_", suffix=".mp4")
    os.close(fd)
    out_path = Path(tmp_name)

    cmd = [ffmpeg_bin, "-y", "-i", str(src_path)]
    if burn_sub_ordinal is not None:
        cmd.extend([
            "-filter_complex",
            f"[0:v:0][0:s:{burn_sub_ordinal}]overlay[v]",
            "-map",
            "[v]",
            "-map",
            f"0:a:{audio_ordinal}?",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "21",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-ac", "2",
            "-b:a", "192k",
        ])
    elif remux_only:
        cmd.extend(["-map", "0:v:0", "-map", f"0:a:{audio_ordinal}?", "-c", "copy"])
    elif copy_video_transcode_audio:
        cmd.extend([
            "-map", "0:v:0", "-map", f"0:a:{audio_ordinal}?",
            "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "192k",
        ])
    else:
        cmd.extend([
            "-map", "0:v:0", "-map", f"0:a:{audio_ordinal}?",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "21",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-ac", "2",
            "-b:a", "192k",
        ])
    cmd.extend(["-movflags", "+faststart", str(out_path)])

    mode_label = (
        "Burning in image subtitle & transcoding to MP4"
        if burn_sub_ordinal is not None
        else (
            "Remuxing to MP4"
            if remux_only
            else ("Copying video + transcoding audio to AAC" if copy_video_transcode_audio else "Transcoding to H.264 + AAC MP4")
        )
    )
    print(f"\n{mode_label} -> {out_path}")
    print("This may take a moment depending on file length...")

    res = subprocess.run(cmd)
    if res.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        if out_path.exists():
            out_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed with exit code {res.returncode}.")

    print(f"Done! Temp file ready ({out_path.stat().st_size / (1024 * 1024):.1f} MB).")
    return out_path


class SubtitleManager:
    """Converts text subtitles to WebVTT in background and handles delay shifting."""

    def __init__(
        self,
        src_path: Path,
        tracks: list[SubtitleTrack],
        temp_dir: Path,
        ffmpeg_bin: str | None,
        log: VerboseLogger,
    ) -> None:
        self.src_path = src_path
        self.tracks = tracks
        self.temp_dir = temp_dir
        self.ffmpeg_bin = ffmpeg_bin
        self.log = log
        self.delay_sec = 0.0
        self._lock = threading.Lock()
        self._bg_thread: threading.Thread | None = None

        for t in self.tracks:
            if not t.is_convertible:
                t.ready_event.set()

    def get_track(self, track_id: int) -> SubtitleTrack | None:
        return next((t for t in self.tracks if t.track_id == track_id), None)

    def convertible_tracks(self) -> list[SubtitleTrack]:
        return [t for t in self.tracks if t.is_convertible and not t.failed]

    def _convert_external_track(self, track: SubtitleTrack) -> None:
        assert track.external_path is not None
        out_path = self.temp_dir / f"sub_{track.track_id}.vtt"
        try:
            if track.external_path.suffix.lower() == ".vtt":
                raw = track.external_path.read_bytes()
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = raw.decode("cp1252", errors="replace")
                out_path.write_text(text, encoding="utf-8")
                track.vtt_path = out_path
                self.log.debug("SUB", f"Copied external WebVTT #{track.track_id} -> {out_path}")
                return

            if not self.ffmpeg_bin:
                raise RuntimeError("ffmpeg not installed to convert external subtitle")

            for enc in ("UTF-8", "cp1252"):
                cmd = [
                    self.ffmpeg_bin,
                    "-y",
                    "-sub_charenc",
                    enc,
                    "-i",
                    str(track.external_path),
                    "-c:s",
                    "webvtt",
                    str(out_path),
                ]
                self.log.debug("SUB", f"Running: {' '.join(cmd)}")
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                    track.vtt_path = out_path
                    self.log.debug("SUB", f"Converted external sub #{track.track_id} ({enc}) -> {out_path}")
                    return

            raise RuntimeError("ffmpeg failed to convert external subtitle (encoding or format error)")
        except Exception as err:
            track.failed = True
            track.error_msg = str(err)
            print(f"[WARN] Skipping subtitle #{track.track_id} ({track.label}): {err}")
        finally:
            track.ready_event.set()

    def _convert_embedded_batch(self, embedded: list[SubtitleTrack]) -> None:
        if not embedded:
            return
        if not self.ffmpeg_bin:
            for t in embedded:
                t.failed = True
                t.error_msg = "ffmpeg not installed"
                t.ready_event.set()
            return

        # Try fast single-pass extraction for all embedded text subtitle tracks at once
        cmd = [self.ffmpeg_bin, "-y", "-i", str(self.src_path)]
        outputs: list[tuple[SubtitleTrack, Path]] = []
        for t in embedded:
            out_path = self.temp_dir / f"sub_{t.track_id}.vtt"
            cmd.extend(["-map", f"0:{t.stream_index}", "-c:s", "webvtt", str(out_path)])
            outputs.append((t, out_path))

        self.log.debug("SUB", f"Batch subtitle extraction: {' '.join(cmd)}")
        t0 = time.monotonic()
        res = subprocess.run(cmd, capture_output=True, text=True)
        elapsed = time.monotonic() - t0

        if res.returncode == 0 and all(p.exists() and p.stat().st_size > 0 for _, p in outputs):
            for t, p in outputs:
                t.vtt_path = p
                t.ready_event.set()
            self.log.debug(
                "SUB",
                f"Converted {len(outputs)} embedded subtitle track(s) in {elapsed:.2f}s.",
            )
            return

        # Fallback: convert individually so one corrupt stream doesn't break the rest
        self.log.debug("SUB", "Batch subtitle extraction failed; falling back to per-track extraction.")
        for t, out_path in outputs:
            single_cmd = [
                self.ffmpeg_bin,
                "-y",
                "-i",
                str(self.src_path),
                "-map",
                f"0:{t.stream_index}",
                "-c:s",
                "webvtt",
                str(out_path),
            ]
            self.log.debug("SUB", f"Single subtitle extraction: {' '.join(single_cmd)}")
            r = subprocess.run(single_cmd, capture_output=True, text=True)
            if r.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                t.vtt_path = out_path
                self.log.debug("SUB", f"Converted subtitle #{t.track_id} -> {out_path}")
            else:
                t.failed = True
                t.error_msg = (r.stderr or "conversion failed").strip().splitlines()[-1] if r.stderr else "conversion failed"
                print(f"[WARN] Skipping subtitle #{t.track_id} ({t.label}): {t.error_msg}")
            t.ready_event.set()

    def start_conversion(self) -> None:
        """Convert external subtitles immediately and embedded text subtitles in background."""
        ext_tracks = [t for t in self.tracks if t.source == "external" and t.is_convertible]
        for t in ext_tracks:
            self._convert_external_track(t)

        emb_tracks = [t for t in self.tracks if t.source == "embedded" and t.is_convertible]
        if emb_tracks:
            self._bg_thread = threading.Thread(
                target=self._convert_embedded_batch,
                args=(emb_tracks,),
                name="subtitle-converter",
                daemon=True,
            )
            self._bg_thread.start()

    def wait_for_track(self, track_id: int, timeout: float = 20.0) -> SubtitleTrack | None:
        t = self.get_track(track_id)
        if not t:
            return None
        t.ready_event.wait(timeout=timeout)
        if t.failed or not t.vtt_path or not t.vtt_path.exists():
            return None
        return t

    def get_vtt_bytes(self, track_id: int) -> bytes | None:
        t = self.wait_for_track(track_id, timeout=20.0)
        if not t or not t.vtt_path:
            return None
        text = t.vtt_path.read_text(encoding="utf-8", errors="replace")
        with self._lock:
            delay = self.delay_sec
        if abs(delay) >= 1e-6:
            text = shift_webvtt_text(text, delay)
        return text.encode("utf-8")

    def shift_delay(self, delta_sec: float) -> float:
        with self._lock:
            self.delay_sec = round(self.delay_sec + delta_sec, 2)
            return self.delay_sec

    def get_delay(self) -> float:
        with self._lock:
            return self.delay_sec


class AudioManager:
    """Remuxes/caches single-audio-track variants in the background for fast switching."""

    def __init__(
        self,
        src_path: Path,
        info: MediaInfo,
        initial_audio: AudioTrack | None,
        initial_served_path: Path,
        temp_dir: Path,
        ffmpeg_bin: str | None,
        log: VerboseLogger,
    ) -> None:
        self.src_path = src_path
        self.info = info
        self.temp_dir = temp_dir
        self.ffmpeg_bin = ffmpeg_bin
        self.log = log

        self.cache: dict[int, Path] = {}
        if initial_audio is not None:
            self.cache[initial_audio.audio_ordinal] = initial_served_path

        self._lock = threading.Lock()
        self.busy = False
        self._active_proc: subprocess.Popen[str] | None = None
        self.ready_queue: queue.Queue[tuple[AudioTrack, Path] | tuple[None, str]] = queue.Queue()

    def cancel(self) -> None:
        proc = self._active_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def build_variant_sync(
        self, target: AudioTrack, transcode_to_aac: bool
    ) -> Path:
        """Synchronously build a single-audio variant (used for initial --audio non-default)."""
        if target.audio_ordinal in self.cache:
            return self.cache[target.audio_ordinal]
        if not self.ffmpeg_bin:
            raise RuntimeError("ffmpeg is required to select a non-default audio track.")

        use_mp4 = self.info.container_ext in STRICT_MP4_CONTAINERS or (
            self.info.video_codec in SAFE_VIDEO_CODECS
            and (transcode_to_aac or target.codec.lower() in SAFE_AUDIO_CODECS)
        )
        ext = ".mp4" if use_mp4 else ".mkv"
        out_path = self.temp_dir / f"audio_{target.audio_ordinal}{ext}"

        cmd = [
            self.ffmpeg_bin, "-y", "-i", str(self.src_path),
            "-map", "0:v:0", "-map", f"0:a:{target.audio_ordinal}",
            "-c:v", "copy",
        ]
        if transcode_to_aac:
            cmd.extend(["-c:a", "aac", "-ac", "2", "-b:a", "192k"])
        else:
            cmd.extend(["-c:a", "copy"])
        if use_mp4:
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(str(out_path))

        self.log.debug("AUDIO", f"Initial audio remux: {' '.join(cmd)}")
        print(f"\nPreparing {target.label} audio track ({'AAC transcode' if transcode_to_aac else 'stream copy'})...")
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
            raise RuntimeError(f"ffmpeg failed preparing audio track: {res.stderr[-300:]}")
        self.cache[target.audio_ordinal] = out_path
        return out_path

    def start_prepare_async(
        self, target: AudioTrack, transcode_to_aac: bool
    ) -> bool:
        """Start background remux/transcode for target audio track with progress printing."""
        with self._lock:
            if self.busy:
                return False
            self.busy = True

        def worker() -> None:
            try:
                if not self.ffmpeg_bin:
                    raise RuntimeError("ffmpeg not found on PATH")
                use_mp4 = self.info.container_ext in STRICT_MP4_CONTAINERS or (
                    self.info.video_codec in SAFE_VIDEO_CODECS
                    and (transcode_to_aac or target.codec.lower() in SAFE_AUDIO_CODECS)
                )
                ext = ".mp4" if use_mp4 else ".mkv"
                out_path = self.temp_dir / f"audio_{target.audio_ordinal}{ext}"

                cmd = [
                    self.ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(self.src_path),
                    "-map", "0:v:0", "-map", f"0:a:{target.audio_ordinal}",
                    "-c:v", "copy",
                ]
                if transcode_to_aac:
                    cmd.extend(["-c:a", "aac", "-ac", "2", "-b:a", "192k"])
                else:
                    cmd.extend(["-c:a", "copy"])
                if use_mp4:
                    cmd.extend(["-movflags", "+faststart"])
                cmd.extend(["-progress", "pipe:1", "-nostats", str(out_path)])

                self.log.debug("AUDIO", f"Background audio remux: {' '.join(cmd)}")
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                )
                self._active_proc = proc
                stderr_chunks: list[str] = []

                def drain_stderr() -> None:
                    assert proc.stderr is not None
                    for err_line in proc.stderr:
                        stderr_chunks.append(err_line)

                err_thread = threading.Thread(target=drain_stderr, daemon=True)
                err_thread.start()

                total_us = int((self.info.duration or 0) * 1_000_000)
                last_pct = -10
                last_print = time.monotonic()

                assert proc.stdout is not None
                for line in proc.stdout:
                    line = line.strip()
                    if line.startswith("out_time_us=") and total_us > 0:
                        try:
                            cur_us = int(line.split("=", 1)[1])
                            pct = min(99, max(0, int((cur_us * 100) / total_us)))
                            now = time.monotonic()
                            if pct >= last_pct + 10 or (now - last_print >= 2.0 and pct != last_pct):
                                self.log.info(f"\nPreparing {target.label} audio... {pct}%")
                                last_pct = pct
                                last_print = now
                        except ValueError:
                            pass

                proc.wait()
                err_thread.join(timeout=2)
                self._active_proc = None
                stderr_data = "".join(stderr_chunks)
                if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
                    raise RuntimeError((stderr_data or "ffmpeg audio remux failed").strip()[-300:])

                self.cache[target.audio_ordinal] = out_path
                self.log.info(f"\nPreparing {target.label} audio... 100%")
                self.ready_queue.put((target, out_path))
            except Exception as err:
                self.ready_queue.put((None, str(err)))
            finally:
                with self._lock:
                    self.busy = False

        threading.Thread(target=worker, name="audio-remux", daemon=True).start()
        return True


def _offer_image_sub_burn(
    sub_track: SubtitleTrack,
    info: MediaInfo,
    selected_audio: AudioTrack | None,
    ffmpeg_bin: str | None,
) -> Path | None:
    """Warn about image-based subtitle and optionally burn into H.264 MP4 after confirmation."""
    print(
        f"\n[WARN] Subtitle #{sub_track.track_id} ({sub_track.label}) is image-based "
        f"({sub_track.codec}) and cannot be shown as a live Cast text track."
    )
    if not ffmpeg_bin:
        print("ffmpeg is required to burn subtitles into the video. Skipping subtitle.")
        return None
    est_min = max(1, int((info.duration or 600) / 60 * 0.6))
    est_max = max(est_min + 1, int((info.duration or 600) / 60 * 1.4))
    choice = input(
        f"Burn this subtitle into the video via ffmpeg? (Requires full H.264 re-encode, rough estimate ~{est_min}-{est_max} min) [y/N]: "
    ).strip().lower()
    if choice != "y":
        return None
    audio_ord = selected_audio.audio_ordinal if selected_audio else 0
    return _run_ffmpeg_conversion(
        ffmpeg_bin,
        info.path,
        remux_only=False,
        copy_video_transcode_audio=False,
        audio_ordinal=audio_ord,
        burn_sub_ordinal=sub_track.sub_ordinal,
    )


def prepare_media_file(
    video_path: Path,
    args: argparse.Namespace,
    temp_dir: Path,
    log: VerboseLogger,
) -> tuple[MediaInfo, Path, AudioTrack | None, SubtitleTrack | None, bool]:
    """
    Inspect media & tracks with ffprobe, handle --list-tracks, prompt on risky codecs.
    Returns (info, served_path, chosen_audio, chosen_sub, burned_subs).
    """
    print("\n=== Media Format & Track Inspection ===")
    ffprobe_bin = shutil.which("ffprobe")
    ffmpeg_bin = shutil.which("ffmpeg")

    if not ffprobe_bin:
        print_ffmpeg_install_instructions()
        if args.list_tracks:
            raise SystemExit(1)
        choice = input("\nProceed casting WITHOUT format inspection? [y/N]: ").strip().lower()
        if choice != "y":
            raise SystemExit(1)
        fallback_info = MediaInfo(
            path=video_path,
            container_ext=video_path.suffix.lower().lstrip("."),
            format_name="",
            duration=None,
            start_time=0.0,
            video_codec=None,
            video_profile=None,
            pix_fmt=None,
            width=None,
            height=None,
            audio_codec=None,
            audio_channels=None,
        )
        return fallback_info, video_path, None, None, False

    info = inspect_media(video_path, ffprobe_bin, log)
    res_str = f"{info.width}x{info.height}" if info.width and info.height else "unknown resolution"
    print(
        f"File:      {video_path.name}\n"
        f"Container: .{info.container_ext or '?'} ({info.format_name})\n"
        f"Video:     {info.video_codec or 'none'} "
        f"({info.pix_fmt or '?'}, {res_str})\n"
        f"Duration:  {format_seconds(info.duration)}"
    )
    print_tracks(info)

    if args.list_tracks:
        raise SystemExit(0)

    chosen_audio = resolve_initial_audio(info, args.audio)
    chosen_sub = resolve_initial_subtitle(info, args.sub, chosen_audio)

    if chosen_audio:
        print(f"Selected Audio:     {_format_audio_entry(chosen_audio)}")
    if chosen_sub:
        print(f"Selected Subtitle:  {_format_sub_entry(chosen_sub)}")
    else:
        print("Selected Subtitle:  Off")

    # Handle explicitly chosen image-based subtitle upfront
    if chosen_sub and chosen_sub.is_image:
        burned_path = _offer_image_sub_burn(chosen_sub, info, chosen_audio, ffmpeg_bin)
        if burned_path is not None:
            return info, burned_path, chosen_audio, None, True
        chosen_sub = None

    report = assess_compatibility(info, chosen_audio)
    if report.is_safe:
        print("[PASS] Format is playable directly on TV (no conversion needed).")
        return info, video_path, chosen_audio, chosen_sub, False

    print("\n[WARN] Compatibility risks detected:")
    for idx, risk in enumerate(report.risks, start=1):
        print(f"  {idx}. {risk}")

    video_is_safe = (
        info.video_codec
        and info.video_codec.lower() in SAFE_VIDEO_CODECS
        and (not info.pix_fmt or info.pix_fmt.lower() in SAFE_PIX_FMTS)
    )

    print("\nOptions (no automatic conversion will happen without your choice):")
    if report.container_only_issue:
        print("  (a) Remux container to temp MP4 (fast, lossless: -c copy)")
    elif video_is_safe:
        print("  (a) Copy H.264 video + transcode audio to AAC temp MP4 (fast)")
    print("  (b) Transcode with ffmpeg (-c:v libx264 -c:a aac) to a temp MP4 file")
    print("  (c) Cast the original file as-is anyway")
    print("  (q) Quit")

    valid = {"b", "c", "q"}
    if report.container_only_issue or video_is_safe:
        valid.add("a")

    while True:
        choice = input(f"\nChoose [{'/'.join(sorted(valid))}]: ").strip().lower()
        if choice in valid:
            break
        print(f"Invalid choice. Enter one of: {', '.join(sorted(valid))}")

    if choice == "q":
        raise SystemExit(0)
    if choice == "c":
        return info, video_path, chosen_audio, chosen_sub, False

    if not ffmpeg_bin:
        print_ffmpeg_install_instructions()
        raise SystemExit(1)

    audio_ord = chosen_audio.audio_ordinal if chosen_audio else 0
    if choice == "a":
        tmp_path = _run_ffmpeg_conversion(
            ffmpeg_bin,
            video_path,
            remux_only=report.container_only_issue,
            copy_video_transcode_audio=(not report.container_only_issue and bool(video_is_safe)),
            audio_ordinal=audio_ord,
        )
    else:
        tmp_path = _run_ffmpeg_conversion(
            ffmpeg_bin,
            video_path,
            remux_only=False,
            copy_video_transcode_audio=False,
            audio_ordinal=audio_ord,
        )
    return info, tmp_path, chosen_audio, chosen_sub, False


# ---------------------------------------------------------------------------
# HTTP Media Server (0.0.0.0:8000 in background thread)
# ---------------------------------------------------------------------------

def parse_range_header(range_header: str, file_size: int) -> tuple[int, int] | None:
    """
    Parse an HTTP Range header ('bytes=start-end', 'bytes=start-', 'bytes=-suffix').
    Returns (start, end) inclusive, or None if invalid/unsatisfiable.
    """
    match = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
    if not match:
        return None
    start_str, end_str = match.groups()
    if not start_str and not end_str:
        return None

    if not start_str:
        suffix_len = int(end_str)
        if suffix_len <= 0:
            return None
        start = max(0, file_size - suffix_len)
        end = file_size - 1
        return (start, end)

    start = int(start_str)
    end = int(end_str) if end_str else file_size - 1
    if start >= file_size or start < 0:
        return None
    end = min(end, file_size - 1)
    if end < start:
        return None
    return (start, end)


class MediaServer:
    """Background HTTP server serving video variants (Range + CORS) and WebVTT subtitles."""

    def __init__(
        self,
        file_path: Path,
        port: int,
        log: VerboseLogger,
        subtitle_manager: SubtitleManager | None = None,
    ) -> None:
        self.file_path = file_path
        self.port = port
        self.log = log
        self.subtitle_manager = subtitle_manager
        self.content_type = get_content_type(file_path)

        self._variants_lock = threading.Lock()
        self._video_variants: dict[str, Path] = {"default": file_path}

        self.first_request_event = threading.Event()
        self.request_count = 0
        self.sub_request_count = 0
        self.first_sub_request_event = threading.Event()
        self.client_ips: set[str] = set()
        self._stats_lock = threading.Lock()

        self._app = self._build_app()
        self._server = make_server("0.0.0.0", port, self._app, threaded=True)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="media-http-server", daemon=True
        )

    def register_video_variant(self, audio_key: str, path: Path) -> None:
        with self._variants_lock:
            self._video_variants[audio_key] = path
            self.file_path = path
            self.content_type = get_content_type(path)

    def _resolve_video_path(self, audio_key: str | None) -> tuple[Path, str]:
        with self._variants_lock:
            if audio_key and audio_key in self._video_variants:
                p = self._video_variants[audio_key]
                return p, get_content_type(p)
            return self.file_path, self.content_type

    def _build_app(self) -> Flask:
        app = Flask(__name__)

        # Silence werkzeug's default noisy logger; we log via VerboseLogger.
        werkzeug_logger = logging.getLogger("werkzeug")
        werkzeug_logger.setLevel(logging.ERROR)

        @app.after_request
        def add_cors_headers(resp: Response) -> Response:
            resp.headers["Access-Control-Allow-Origin"] = "*"
            resp.headers["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Range, Content-Type, Origin, Accept"
            resp.headers["Access-Control-Expose-Headers"] = (
                "Content-Range, Content-Length, Accept-Ranges"
            )
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            return resp

        @app.route("/video", methods=["GET", "HEAD", "OPTIONS"])
        def serve_video() -> Response:
            client_ip = request.remote_addr or "unknown"
            range_hdr = request.headers.get("Range")
            audio_key = request.args.get("a")
            target_path, target_ctype = self._resolve_video_path(audio_key)

            if request.method == "OPTIONS":
                self._record_request(client_ip, "OPTIONS", "/video", range_hdr, 204)
                return Response(status=204)

            if not target_path.exists():
                self._record_request(client_ip, request.method, "/video", range_hdr, 404)
                return Response("File not found", status=404)

            file_size = target_path.stat().st_size
            chunk_size = 256 * 1024  # 256 KiB

            if range_hdr:
                byte_range = parse_range_header(range_hdr, file_size)
                if byte_range is None:
                    resp = Response(status=416)
                    resp.headers["Content-Range"] = f"bytes */{file_size}"
                    resp.headers["Accept-Ranges"] = "bytes"
                    self._record_request(client_ip, request.method, "/video", range_hdr, 416)
                    return resp

                start, end = byte_range
                length = end - start + 1
                self._record_request(client_ip, request.method, "/video", range_hdr, 206)

                if request.method == "HEAD":
                    resp = Response(status=206, content_type=target_ctype)
                    resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
                    resp.headers["Content-Length"] = str(length)
                    resp.headers["Accept-Ranges"] = "bytes"
                    return resp

                def generate_range():
                    remaining = length
                    try:
                        with open(target_path, "rb") as f:
                            f.seek(start)
                            while remaining > 0:
                                data = f.read(min(chunk_size, remaining))
                                if not data:
                                    break
                                remaining -= len(data)
                                yield data
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return

                resp = Response(
                    generate_range(),
                    status=206,
                    content_type=target_ctype,
                    direct_passthrough=True,
                )
                resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
                resp.headers["Content-Length"] = str(length)
                resp.headers["Accept-Ranges"] = "bytes"
                return resp

            # No Range header -> 200 OK full response
            self._record_request(client_ip, request.method, "/video", None, 200)
            if request.method == "HEAD":
                resp = Response(status=200, content_type=target_ctype)
                resp.headers["Content-Length"] = str(file_size)
                resp.headers["Accept-Ranges"] = "bytes"
                return resp

            def generate_full():
                try:
                    with open(target_path, "rb") as f:
                        while True:
                            data = f.read(chunk_size)
                            if not data:
                                break
                            yield data
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            resp = Response(
                generate_full(),
                status=200,
                content_type=target_ctype,
                direct_passthrough=True,
            )
            resp.headers["Content-Length"] = str(file_size)
            resp.headers["Accept-Ranges"] = "bytes"
            return resp

        @app.route("/sub/<int:track_id>.vtt", methods=["GET", "HEAD", "OPTIONS"])
        def serve_subtitle(track_id: int) -> Response:
            client_ip = request.remote_addr or "unknown"
            path_label = f"/sub/{track_id}.vtt"

            if request.method == "OPTIONS":
                self._record_sub_request(client_ip, "OPTIONS", path_label, 204)
                return Response(status=204)

            if not self.subtitle_manager:
                self._record_sub_request(client_ip, request.method, path_label, 404)
                return Response("Subtitles unavailable", status=404)

            vtt_bytes = self.subtitle_manager.get_vtt_bytes(track_id)
            if vtt_bytes is None:
                self._record_sub_request(client_ip, request.method, path_label, 404)
                return Response("Subtitle track not found", status=404)

            self._record_sub_request(client_ip, request.method, path_label, 200)
            headers = {
                "Content-Length": str(len(vtt_bytes)),
            }
            if request.method == "HEAD":
                return Response(
                    status=200,
                    content_type="text/vtt; charset=utf-8",
                    headers=headers,
                )
            return Response(
                vtt_bytes,
                status=200,
                content_type="text/vtt; charset=utf-8",
                headers=headers,
            )

        return app

    def _record_request(
        self, client_ip: str, method: str, path: str, range_hdr: str | None, status_code: int
    ) -> None:
        with self._stats_lock:
            self.request_count += 1
            self.client_ips.add(client_ip)
            self.first_request_event.set()
        self.log.debug(
            "HTTP",
            f"ip={client_ip} method={method} path={path} Range={range_hdr or '<none>'} status={status_code}",
        )

    def _record_sub_request(
        self, client_ip: str, method: str, path: str, status_code: int
    ) -> None:
        with self._stats_lock:
            self.sub_request_count += 1
            self.client_ips.add(client_ip)
            self.first_sub_request_event.set()
        delay = self.subtitle_manager.get_delay() if self.subtitle_manager else 0.0
        self.log.debug(
            "HTTP-SUB",
            f"ip={client_ip} method={method} path={path} delay={delay:+.1f}s status={status_code}",
        )

    def start(self) -> None:
        self._thread.start()
        self.log.debug("HTTP", f"Media server listening on 0.0.0.0:{self.port} ({self.content_type})")

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)
        self.log.debug("HTTP", "Media server stopped.")


# ---------------------------------------------------------------------------
# Cast Discovery, Listeners, and Playback Control
# ---------------------------------------------------------------------------

class CastEventTracker:
    """Receives Cast receiver, media, connection, and launch error events."""

    def __init__(self, log: VerboseLogger) -> None:
        self.log = log
        self.playing_event = threading.Event()
        self.error_event = threading.Event()
        self.ended_event = threading.Event()
        self.last_error: str | None = None
        self._seen_active_playback = False
        self._last_active_tracks: list[int] | None = None

    def reset_for_reload(self) -> None:
        self.playing_event.clear()
        self.error_event.clear()
        self.ended_event.clear()
        self.last_error = None
        self._seen_active_playback = False

    def new_cast_status(self, status: Any) -> None:
        self.log.debug(
            "CAST",
            f"app={getattr(status, 'display_name', None)} "
            f"status_text={getattr(status, 'status_text', None)} "
            f"vol={getattr(status, 'volume_level', None)}",
        )

    def new_media_status(self, status: Any) -> None:
        state = getattr(status, "player_state", None)
        idle_reason = getattr(status, "idle_reason", None)
        cur = getattr(status, "current_time", None)
        dur = getattr(status, "duration", None)
        active_subs = getattr(status, "current_subtitle_tracks", None)
        if active_subs != self._last_active_tracks:
            self._last_active_tracks = list(active_subs) if active_subs is not None else None
            self.log.debug(
                "TRACKS-CAST",
                f"activeTrackIds={active_subs} registered_tracks={len(getattr(status, 'subtitle_tracks', []) or [])}",
            )
        self.log.debug(
            "MEDIA",
            f"state={state} idle_reason={idle_reason} time={cur} duration={dur} activeSubs={active_subs}",
        )
        if state == "PLAYING":
            self._seen_active_playback = True
            self.playing_event.set()
        elif state == "IDLE":
            if idle_reason in ("ERROR", "INVALID_COMMAND"):
                self.last_error = f"Media player IDLE with reason={idle_reason}"
                self.error_event.set()
            elif self._seen_active_playback and idle_reason in ("FINISHED", "CANCELLED"):
                self.ended_event.set()

    def new_connection_status(self, status: Any) -> None:
        self.log.debug("CONN", f"connection_status={getattr(status, 'status', status)}")

    def new_launch_error(self, launch_failure: Any) -> None:
        msg = f"Cast launch error: {launch_failure}"
        self.log.debug("CAST", msg)
        self.last_error = msg
        self.error_event.set()


def discover_and_select_cast(
    tv_ip: str | None, discovery_timeout: float, log: VerboseLogger
) -> tuple[pychromecast.Chromecast, Any]:
    """Discover Cast devices via mDNS (or connect via --tv-ip) and return (cast, browser)."""
    if tv_ip:
        print(f"\n=== Connecting Directly to TV ({tv_ip}) ===")
        cast = pychromecast.get_chromecast_from_host(
            (tv_ip, 8009, None, None, f"Manual ({tv_ip})"),
            tries=3,
            retry_wait=2,
            timeout=5,
        )
        log.debug(
            "DISCOVERY",
            f"Direct host cast_info={cast.cast_info}",
        )
        return cast, None

    print(f"\n=== Discovering Chromecast / Google TV Devices ({discovery_timeout:.0f}s) ===")
    chromecasts, browser = pychromecast.get_chromecasts(
        timeout=discovery_timeout,
        tries=2,
        retry_wait=2,
    )

    for cc in chromecasts:
        ci = cc.cast_info
        log.debug(
            "DISCOVERY",
            f"name={ci.friendly_name!r} model={ci.model_name!r} "
            f"host={ci.host}:{ci.port} cast_type={ci.cast_type!r} uuid={ci.uuid}",
        )

    if not chromecasts:
        print("[FAIL] No Cast devices found via mDNS.")
        print("\nLikely causes:")
        print("  1. Hotspot / Wi-Fi client isolation (AP isolation) is blocking device-to-device discovery.")
        print("  2. The TV and laptop are on different networks, Wi-Fi bands/guest SSIDs, or subnets.")
        print("  3. A VPN is active on the laptop and intercepting local traffic or multicast.")
        print("  4. The TV / Cast receiver is asleep, powered off, or disconnected from Wi-Fi.")
        print("  5. Windows Firewall or a Public network profile is blocking mDNS (UDP 5353).")
        print("\nManual fallback (if you know the TV's IP from TV Settings -> Network -> IP address):")
        print(f'  python cast.py "<path-to-video>" --tv-ip 192.168.x.x')
        browser.stop_discovery()
        raise SystemExit(1)

    print("\nDiscovered Cast devices:")
    for idx, cc in enumerate(chromecasts, start=1):
        ci = cc.cast_info
        print(
            f"  {idx}. {ci.friendly_name or '<unnamed>'} "
            f"| Model: {ci.model_name or 'Unknown'} "
            f"| IP: {ci.host}:{ci.port}"
        )

    if len(chromecasts) == 1:
        selected = chromecasts[0]
        print(f"\nAuto-selected the only device found: {selected.cast_info.friendly_name} ({selected.cast_info.host})")
        return selected, browser

    while True:
        raw = input(f"\nSelect a device [1-{len(chromecasts)}] (or 'q' to quit): ").strip().lower()
        if raw == "q":
            browser.stop_discovery()
            raise SystemExit(0)
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(chromecasts):
                return chromecasts[idx - 1], browser
        print(f"Please enter a number between 1 and {len(chromecasts)}, or 'q'.")


def get_position_and_duration(
    mc: Any, fallback_duration: float | None
) -> tuple[float, float | None, str]:
    """Safely compute current playback position, duration, and player state."""
    status = mc.status
    state = getattr(status, "player_state", None) or "UNKNOWN"
    duration = getattr(status, "duration", None) or fallback_duration

    pos = getattr(status, "current_time", 0.0) or 0.0
    if state == "PLAYING" and getattr(status, "last_updated", None) is not None:
        try:
            pos = status.adjusted_current_time
        except TypeError:
            pass

    if pos < 0:
        pos = 0.0
    if duration is not None and pos > duration:
        pos = duration
    return float(pos), (float(duration) if duration is not None else None), str(state)


class PlaybackSession:
    """Coordinates active audio/subtitle state, Cast reloads, and live track switching."""

    def __init__(
        self,
        mc: Any,
        media_server: MediaServer,
        tracker: CastEventTracker,
        info: MediaInfo,
        sub_manager: SubtitleManager,
        audio_manager: AudioManager,
        laptop_ip: str,
        port: int,
        video_title: str,
        active_audio: AudioTrack | None,
        active_sub: SubtitleTrack | None,
        burned_subs: bool,
        log: VerboseLogger,
    ) -> None:
        self.mc = mc
        self.media_server = media_server
        self.tracker = tracker
        self.info = info
        self.sub_manager = sub_manager
        self.audio_manager = audio_manager
        self.laptop_ip = laptop_ip
        self.port = port
        self.video_title = video_title
        self.active_audio = active_audio
        self.active_sub = active_sub
        self.burned_subs = burned_subs
        self.log = log

        self.current_served_path: Path = media_server.file_path
        self.sub_enabled_at: float | None = None
        self.sub_requests_baseline: int = 0

    def build_media_info(self) -> dict[str, Any]:
        if self.burned_subs:
            return {}
        conv = self.sub_manager.convertible_tracks()
        if not conv:
            return {}
        delay_ms = int(round(self.sub_manager.get_delay() * 1000))
        tracks = []
        for t in conv:
            sub_url = f"http://{self.laptop_ip}:{self.port}/sub/{t.track_id}.vtt?d={delay_ms}"
            tracks.append(
                {
                    "trackId": t.track_id,
                    "trackContentId": sub_url,
                    "type": "TEXT",
                    "subtype": "SUBTITLES",
                    "trackContentType": "text/vtt",
                    "name": t.label,
                    "language": t.bcp47_lang,
                }
            )
        self.log.debug(
            "SUB-TRACKS",
            f"Sending {len(tracks)} track(s) to TV: "
            + ", ".join(f"id={x['trackId']} ({x['name']}, {x['language']})" for x in tracks),
        )
        return {
            "tracks": tracks,
            "textTrackStyle": {
                "backgroundColor": "#00000080",
                "foregroundColor": "#FFFFFFFF",
                "edgeType": "OUTLINE",
                "edgeColor": "#000000FF",
                "fontScale": 1.0,
            },
        }

    def load_video(
        self,
        file_path: Path,
        audio_track: AudioTrack | None,
        current_time: float | None = None,
        wait_timeout: float = 25.0,
    ) -> bool:
        self.current_served_path = file_path
        audio_ord = audio_track.audio_ordinal if audio_track else 0
        audio_key = f"a{audio_ord}"
        self.media_server.register_video_variant(audio_key, file_path)

        stat = file_path.stat()
        delay_ms = int(round(self.sub_manager.get_delay() * 1000))
        media_id = hashlib.sha1(
            f"{file_path}:{stat.st_size}:{stat.st_mtime_ns}:{delay_ms}".encode("utf-8")
        ).hexdigest()[:10]
        video_url = f"http://{self.laptop_ip}:{self.port}/video?a={audio_ord}&v={media_id}"
        content_type = get_content_type(file_path)

        self.tracker.reset_for_reload()
        media_info = self.build_media_info()

        self.log.debug("CAST", f"Loading {video_url} ({content_type}) at t={current_time}")
        self.mc.play_media(
            video_url,
            content_type,
            title=self.video_title,
            current_time=current_time,
            stream_type="BUFFERED",
            media_info=media_info or None,
        )
        self.mc.block_until_active(timeout=15)

        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            if self.tracker.playing_event.wait(timeout=0.4):
                break
            if self.tracker.error_event.is_set():
                break
            try:
                self.mc.update_status()
            except Exception:
                pass

        if not self.tracker.playing_event.is_set():
            return False

        if self.active_sub and self.active_sub.is_convertible and not self.active_sub.failed and not self.burned_subs:
            self.activate_subtitle(self.active_sub)
        return True

    def activate_subtitle(self, track: SubtitleTrack | None) -> None:
        if self.burned_subs:
            self.log.info("\n[Subs] Subtitles are burned into the video stream.")
            return
        if track is None:
            self.active_sub = None
            self.sub_enabled_at = None
            self.mc.disable_subtitle()
            self.log.info("\n[Subs] Subtitles: Off")
            return
        if track.is_image:
            ffmpeg_bin = shutil.which("ffmpeg")
            burned = _offer_image_sub_burn(track, self.info, self.active_audio, ffmpeg_bin)
            if burned is not None:
                pos, _, _ = get_position_and_duration(self.mc, self.info.duration)
                self.burned_subs = True
                self.active_sub = None
                self.log.info("\n[Subs] Reloading video with burned-in image subtitle...")
                self.load_video(burned, self.active_audio, current_time=pos)
            else:
                self.log.info("\n[Subs] Skipped image-based subtitle.")
            return
        if not track.is_convertible or track.failed:
            self.log.info(f"\n[Subs] Subtitle #{track.track_id} ({track.label}) is unavailable.")
            return

        # Ensure background conversion finished if needed
        if not track.ready_event.is_set():
            self.log.info(f"\n[Subs] Waiting briefly for {track.label} subtitle extraction...")
            track.ready_event.wait(timeout=12.0)
        if track.failed:
            self.log.info(f"\n[Subs] Subtitle #{track.track_id} failed conversion; skipping.")
            return

        self.active_sub = track
        self.sub_requests_baseline = self.media_server.sub_request_count
        self.sub_enabled_at = time.monotonic()
        self.mc.enable_subtitle(track.track_id)
        self.log.info(f"\n[Subs] Enabled: {track.label}")

    def check_subtitle_fetch_diagnostic(self) -> None:
        if self.sub_enabled_at is None:
            return
        if time.monotonic() - self.sub_enabled_at < 8.0:
            return
        if self.media_server.sub_request_count <= self.sub_requests_baseline:
            self.log.info(
                "\n[DIAGNOSTIC] Subtitles were enabled on the TV, but the TV NEVER requested /sub/*.vtt.\n"
                "             This usually indicates a CORS header, Content-Type (text/vtt), or network issue."
            )
        self.sub_enabled_at = None

    def apply_subtitle_delay(self, delta_sec: float) -> None:
        if self.burned_subs:
            self.log.info("\n[Subs] Cannot shift delay on burned-in subtitles.")
            return
        new_delay = self.sub_manager.shift_delay(delta_sec)
        self.log.info(f"\n[Subs] Subtitle delay: {new_delay:+.1f}s")
        if self.active_sub and self.active_sub.is_convertible and not self.active_sub.failed:
            before_count = self.media_server.sub_request_count
            self.mc.disable_subtitle()
            time.sleep(0.2)
            self.mc.enable_subtitle(self.active_sub.track_id)
            # Check briefly whether the TV re-fetched /sub/<id>.vtt live
            wait_end = time.monotonic() + 1.8
            while time.monotonic() < wait_end:
                if self.media_server.sub_request_count > before_count:
                    self.log.debug("SUB", "TV re-fetched WebVTT live after delay change.")
                    return
                time.sleep(0.15)
            # Receiver cached the VTT in memory for the current load -> reload at current position
            pos, _, _ = get_position_and_duration(self.mc, self.info.duration)
            self.log.debug("SUB", "TV cached VTT in session; reloading at current position with updated delay URL.")
            self.load_video(self.current_served_path, self.active_audio, current_time=pos)

    def request_audio_switch(self, target: AudioTrack) -> None:
        if self.active_audio and target.audio_ordinal == self.active_audio.audio_ordinal:
            self.log.info(f"\n[Audio] Already playing: {target.label}")
            return

        if target.audio_ordinal in self.audio_manager.cache:
            cached_path = self.audio_manager.cache[target.audio_ordinal]
            pos, _, _ = get_position_and_duration(self.mc, self.info.duration)
            self.active_audio = target
            self.log.info(f"\n[Audio] Switching (cached) to {target.label} at {format_seconds(pos)}...")
            self.load_video(cached_path, target, current_time=pos)
            return

        transcode_aac = False
        if target.codec.lower() not in SAFE_AUDIO_CODECS:
            ans = input(
                f"\n[Audio] Track '{target.label}' uses {target.codec.upper()} "
                "(may not play on TV). Transcode just audio to AAC (-c:a aac -ac 2)? [y/N]: "
            ).strip().lower()
            transcode_aac = (ans == "y")

        started = self.audio_manager.start_prepare_async(target, transcode_to_aac=transcode_aac)
        if not started:
            self.log.info("\n[Audio] Another audio track preparation is already in progress.")
        else:
            self.log.info(f"\n[Audio] Preparing {target.label} in background (controls stay active)...")

    def poll_pending_audio_swap(self) -> None:
        try:
            item = self.audio_manager.ready_queue.get_nowait()
        except queue.Empty:
            return
        target, payload = item
        if target is None:
            self.log.info(f"\n[Audio] Failed preparing audio track: {payload}")
            return
        assert isinstance(payload, Path)
        pos, _, _ = get_position_and_duration(self.mc, self.info.duration)
        self.active_audio = target
        self.log.info(f"\n[Audio] Swapping to {target.label} at {format_seconds(pos)}...")
        ok = self.load_video(payload, target, current_time=pos)
        if ok:
            self.log.info(f"[Audio] Now playing: {target.label} ({target.codec})")
        else:
            self.log.info(f"[Audio] Failed reloading TV with {target.label}: {self.tracker.last_error}")

    def status_summary(self) -> str:
        audio_str = (
            f"{self.active_audio.label} ({self.active_audio.codec})"
            if self.active_audio
            else "none"
        )
        if self.burned_subs:
            sub_str = "Burned-in"
        elif self.active_sub:
            delay = self.sub_manager.get_delay()
            delay_part = f" ({delay:+.1f}s)" if abs(delay) >= 1e-6 else ""
            sub_str = f"{self.active_sub.label}{delay_part}"
        else:
            sub_str = "Off"
        return f"Audio: {audio_str} | Subs: {sub_str}"


def _execute_control_command(
    cmd: str,
    session: PlaybackSession,
    log: VerboseLogger,
) -> bool:
    """
    Execute a single terminal playback command.
    Returns False if the user requested quit ('q'), True otherwise.
    """
    raw = cmd.strip()
    if not raw:
        return True

    # Handle case-sensitive single-letter commands ('a' vs 'A', 't' vs 'T')
    if raw in ("[", "]"):
        action = raw
        arg = ""
    else:
        parts = raw.split(maxsplit=1)
        head = parts[0]
        arg = parts[1] if len(parts) > 1 else ""
        action = head if head in ("A", "T") else head.lower()

    mc = session.mc
    fallback_duration = session.info.duration

    if action == "q":
        return False

    pos, dur, state = get_position_and_duration(mc, fallback_duration)

    if action == "p":
        if state == "PAUSED":
            mc.play()
            log.info("\n[Control] Resumed playback.")
        else:
            mc.pause()
            log.info("\n[Control] Paused playback.")
        time.sleep(0.25)
        mc.update_status()
        return True

    if action == "f":
        target = pos + 30.0
        if dur is not None:
            target = min(dur, target)
        mc.seek(target)
        log.info(f"\n[Control] Seek +30s -> {format_seconds(target)}")
        return True

    if action == "b":
        target = max(0.0, pos - 30.0)
        mc.seek(target)
        log.info(f"\n[Control] Seek -30s -> {format_seconds(target)}")
        return True

    if action == "s":
        if not arg:
            log.info("\n[Control] Usage: s <seconds> (example: s 120)")
            return True
        target = parse_seek_arg(arg)
        if target is None:
            log.info(f"\n[Control] Invalid seek time '{arg}'. Use seconds like 's 120'.")
            return True
        if dur is not None:
            target = min(dur, target)
        mc.seek(target)
        log.info(f"\n[Control] Seek -> {format_seconds(target)}")
        return True

    if action == "a":
        tracks = session.info.audio_tracks
        if len(tracks) <= 1:
            log.info("\n[Audio] Only 1 audio track available; cannot switch.")
            return True
        cur_ord = session.active_audio.audio_ordinal if session.active_audio else 0
        next_idx = (next((i for i, a in enumerate(tracks) if a.audio_ordinal == cur_ord), 0) + 1) % len(tracks)
        session.request_audio_switch(tracks[next_idx])
        return True

    if action == "A":
        tracks = session.info.audio_tracks
        if len(tracks) <= 1:
            log.info("\n[Audio] Only 1 audio track available.")
            return True
        print("\nAudio tracks:")
        for a in tracks:
            marker = "*" if session.active_audio and a.audio_ordinal == session.active_audio.audio_ordinal else " "
            print(f" {marker} {_format_audio_entry(a)}")
        pick = input(f"Pick audio [1-{len(tracks)}] (or Enter to cancel): ").strip()
        if pick.isdigit():
            num = int(pick)
            match = next((a for a in tracks if a.num == num), None)
            if match:
                session.request_audio_switch(match)
            else:
                print("Invalid audio track number.")
        return True

    if action == "t":
        all_subs = session.info.subtitle_tracks
        if not all_subs:
            log.info("\n[Subs] No subtitle tracks available for this file.")
            return True
        conv = session.sub_manager.convertible_tracks()
        if not conv:
            log.info("\n[Subs] Only image-based/unsupported subtitles exist; press 'T' to pick or burn-in.")
            return True
        if session.active_sub is None:
            session.activate_subtitle(conv[0])
        else:
            idx = next((i for i, t in enumerate(conv) if t.track_id == session.active_sub.track_id), -1)
            if idx == -1 or idx + 1 >= len(conv):
                session.activate_subtitle(None)
            else:
                session.activate_subtitle(conv[idx + 1])
        return True

    if action == "T":
        all_subs = session.info.subtitle_tracks
        if not all_subs:
            log.info("\n[Subs] No subtitle tracks available for this file.")
            return True
        print("\nSubtitle tracks:")
        off_mark = "*" if session.active_sub is None and not session.burned_subs else " "
        print(f" {off_mark} 0) Off")
        for s_trk in all_subs:
            marker = "*" if session.active_sub and s_trk.track_id == session.active_sub.track_id else " "
            print(f" {marker} {_format_sub_entry(s_trk)}")
        pick = input(f"Pick subtitle [0-{len(all_subs)}] (or Enter to cancel): ").strip()
        if pick.isdigit():
            num = int(pick)
            if num == 0:
                session.activate_subtitle(None)
            else:
                match = next((s_trk for s_trk in all_subs if s_trk.track_id == num), None)
                if match:
                    session.activate_subtitle(match)
                else:
                    print("Invalid subtitle track number.")
        return True

    if action == "[":
        if not session.info.subtitle_tracks:
            log.info("\n[Subs] No subtitle tracks available.")
            return True
        session.apply_subtitle_delay(-0.5)
        return True

    if action == "]":
        if not session.info.subtitle_tracks:
            log.info("\n[Subs] No subtitle tracks available.")
            return True
        session.apply_subtitle_delay(0.5)
        return True

    log.info(
        f"\n[Control] Unknown command '{raw}'. "
        "Use: p, f, b, s <sec>, a, A, t, T, [, ], q."
    )
    return True


def _build_controls_help(session: PlaybackSession) -> tuple[str, str]:
    """Build playback help lines and short prompt hiding unavailable track controls."""
    has_multi_audio = len(session.info.audio_tracks) > 1
    has_subs = len(session.info.subtitle_tracks) > 0
    has_conv_subs = len(session.sub_manager.convertible_tracks()) > 0 or any(
        s.is_convertible for s in session.info.subtitle_tracks
    )

    lines = [
        "  p           = pause / resume",
        "  f / b       = forward / backward 30s",
        "  s <seconds> = seek to position (e.g. s 120)",
    ]
    short_parts = ["p", "f/b", "s <sec>"]

    if has_multi_audio:
        lines.append("  a / A       = next audio track / pick audio by number")
        short_parts.extend(["a", "A"])
    else:
        lines.append("  (audio switching hidden: only 1 audio track)")

    if has_subs:
        lines.append("  t / T       = next subtitle (cycles off) / pick subtitle")
        short_parts.extend(["t", "T"])
        if has_conv_subs:
            lines.append("  [ / ]       = subtitle delay -0.5s / +0.5s")
            short_parts.append("[ ]")
    else:
        lines.append("  (subtitle controls hidden: no subtitles found)")

    lines.append("  q           = stop playback and quit")
    short_parts.append("q")
    return "\n".join(lines), "/".join(short_parts)


def run_playback_controls(
    session: PlaybackSession,
    log: VerboseLogger,
) -> None:
    """Interactive terminal playback control loop with live position, audio, and subs."""
    help_text, short_cmds = _build_controls_help(session)
    print("\nPlayback controls:")
    print(help_text + "\n")

    if sys.platform == "win32" and sys.stdin.isatty():
        _run_windows_interactive_loop(session, short_cmds, log)
    else:
        _run_line_input_loop(session, log)


def _run_windows_interactive_loop(
    session: PlaybackSession,
    short_cmds: str,
    log: VerboseLogger,
) -> None:
    """Non-blocking Windows console loop supporting single-key shortcuts and 's <sec>'."""
    cmd_buf = ""
    last_draw = 0.0
    last_status_poll = time.monotonic()
    instant_keys = {"p", "f", "b", "q", "a", "A", "t", "T", "[", "]"}

    try:
        while not session.tracker.ended_event.is_set() and not session.tracker.error_event.is_set():
            now = time.monotonic()

            session.poll_pending_audio_swap()
            session.check_subtitle_fetch_diagnostic()

            if now - last_status_poll >= 10.0:
                try:
                    session.mc.update_status()
                except Exception:
                    pass
                last_status_poll = now

            if not cmd_buf and (now - last_draw >= 1.0):
                pos, dur, state = get_position_and_duration(session.mc, session.info.duration)
                line = (
                    f"\r  [{state:<9}] {format_seconds(pos)} / {format_seconds(dur)} "
                    f"| {session.status_summary()} | ({short_cmds}): "
                )
                sys.stdout.write(line)
                sys.stdout.flush()
                last_draw = now

            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    _ = msvcrt.getwch()
                    continue
                if ch == "\x03":  # Ctrl+C
                    raise KeyboardInterrupt
                if ch in ("\r", "\n"):
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    if cmd_buf.strip():
                        keep_going = _execute_control_command(cmd_buf, session, log)
                        cmd_buf = ""
                        if not keep_going:
                            break
                    cmd_buf = ""
                    last_draw = 0.0
                elif ch == "\b":
                    if cmd_buf:
                        cmd_buf = cmd_buf[:-1]
                        sys.stdout.write("\b \b")
                        sys.stdout.flush()
                else:
                    if not cmd_buf and ch in instant_keys:
                        sys.stdout.write(ch + "\n")
                        sys.stdout.flush()
                        keep_going = _execute_control_command(ch, session, log)
                        if not keep_going:
                            break
                        last_draw = 0.0
                    elif not cmd_buf and ch.lower() in ("p", "f", "b", "q"):
                        sys.stdout.write(ch + "\n")
                        sys.stdout.flush()
                        keep_going = _execute_control_command(ch.lower(), session, log)
                        if not keep_going:
                            break
                        last_draw = 0.0
                    else:
                        cmd_buf += ch
                        sys.stdout.write(ch)
                        sys.stdout.flush()
            else:
                time.sleep(0.08)
    finally:
        sys.stdout.write("\n")
        sys.stdout.flush()


def _run_line_input_loop(
    session: PlaybackSession,
    log: VerboseLogger,
) -> None:
    """Fallback line-oriented input loop for non-TTY stdin or non-Windows consoles."""
    stop_poll = threading.Event()

    def bg_poller() -> None:
        while not stop_poll.is_set() and not session.tracker.ended_event.is_set() and not session.tracker.error_event.is_set():
            session.poll_pending_audio_swap()
            session.check_subtitle_fetch_diagnostic()
            stop_poll.wait(0.3)

    threading.Thread(target=bg_poller, name="line-bg-poller", daemon=True).start()
    try:
        while not session.tracker.ended_event.is_set() and not session.tracker.error_event.is_set():
            pos, dur, state = get_position_and_duration(session.mc, session.info.duration)
            try:
                cmd = input(f"[{state}] {format_seconds(pos)} / {format_seconds(dur)} | {session.status_summary()} > ")
            except EOFError:
                break
            session.poll_pending_audio_swap()
            if not cmd.strip():
                try:
                    session.mc.update_status()
                except Exception:
                    pass
                continue
            if not _execute_control_command(cmd, session, log):
                break
    finally:
        stop_poll.set()


# ---------------------------------------------------------------------------
# Main Entrypoint
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cast a local video file to a TCL Google TV (Chromecast built-in)."
    )
    parser.add_argument("video", help="Path to the local video file to play on the TV.")
    parser.add_argument(
        "--tv-ip",
        dest="tv_ip",
        default=None,
        help="Manual TV IP address fallback (e.g. 192.168.1.50) if mDNS discovery finds nothing.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="HTTP media server port on the laptop (default: 8000).",
    )
    parser.add_argument(
        "--discovery-timeout",
        type=float,
        default=8.0,
        help="Seconds to wait for mDNS Cast device discovery (default: 8).",
    )
    parser.add_argument(
        "--audio",
        default=None,
        help="Select audio track by 1-based index or language (e.g. --audio 2 or --audio eng).",
    )
    parser.add_argument(
        "--sub",
        default=None,
        help="Select subtitle track by 1-based index, language, or 'off' (default: off unless forced track exists).",
    )
    parser.add_argument(
        "--list-tracks",
        action="store_true",
        help="List all audio and subtitle tracks (including external subtitle files) and exit.",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Log discovery details, every incoming HTTP request, subtitle conversions, and Cast status messages.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    log = VerboseLogger(verbose=args.verbose)

    video_path = Path(args.video).expanduser().resolve()
    if not video_path.is_file():
        print(f"Error: Video file not found: {video_path}")
        return 1

    # Handle Ctrl+C / SIGTERM cleanly
    def _handle_sigint(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _handle_sigint)

    media_server: MediaServer | None = None
    browser: Any = None
    cast: pychromecast.Chromecast | None = None
    audio_manager: AudioManager | None = None
    temp_dir = Path(tempfile.mkdtemp(prefix="cast_session_"))
    extra_temp_files: list[Path] = []

    try:
        # Startup Windows network & firewall diagnostics (skip if just listing tracks)
        if not args.list_tracks:
            check_windows_networking(args.port, log)

        # Inspect format & tracks (exits early if --list-tracks)
        info, served_path, chosen_audio, chosen_sub, burned_subs = prepare_media_file(
            video_path, args, temp_dir, log
        )
        if served_path != video_path:
            extra_temp_files.append(served_path)

        ffmpeg_bin = shutil.which("ffmpeg")
        sub_manager = SubtitleManager(
            video_path, info.subtitle_tracks, temp_dir, ffmpeg_bin, log
        )
        if not burned_subs:
            sub_manager.start_conversion()

        audio_manager = AudioManager(
            video_path, info, chosen_audio, served_path, temp_dir, ffmpeg_bin, log
        )

        # If user picked a non-default audio track on startup (and didn't transcode/burn),
        # remux that track synchronously so the TV starts on the requested audio.
        if (
            chosen_audio is not None
            and chosen_audio.audio_ordinal != 0
            and served_path == video_path
            and len(info.audio_tracks) > 1
        ):
            transcode_aac = False
            if chosen_audio.codec.lower() not in SAFE_AUDIO_CODECS:
                ans = input(
                    f"\nChosen audio track '{chosen_audio.label}' uses {chosen_audio.codec.upper()}. "
                    "Transcode just audio to AAC (-c:a aac -ac 2)? [y/N]: "
                ).strip().lower()
                transcode_aac = (ans == "y")
            served_path = audio_manager.build_variant_sync(chosen_audio, transcode_to_aac=transcode_aac)

        # If user requested an initial convertible subtitle, give extraction a brief head start (max 3s)
        if chosen_sub and chosen_sub.is_convertible and not chosen_sub.ready_event.is_set():
            chosen_sub.ready_event.wait(timeout=3.0)

        # 1. Start HTTP server on 0.0.0.0:8000 in a background thread
        media_server = MediaServer(served_path, args.port, log, subtitle_manager=sub_manager)
        media_server.start()
        print(f"\nHTTP media server started on 0.0.0.0:{args.port}")

        # 2. Discover Cast devices (or connect directly via --tv-ip)
        cast, browser = discover_and_select_cast(
            args.tv_ip, args.discovery_timeout, log
        )

        tv_ip = cast.cast_info.host
        laptop_ip = get_local_ip_for_target(tv_ip)

        print(f"\nDetected active laptop LAN IP: {laptop_ip}")
        print(f"Connecting to {cast.cast_info.friendly_name or tv_ip}...")

        cast.wait(timeout=10)
        tracker = CastEventTracker(log)
        cast.register_status_listener(tracker)
        cast.register_connection_listener(tracker)
        cast.register_launch_error_listener(tracker)

        mc = cast.media_controller
        mc.register_status_listener(tracker)

        session = PlaybackSession(
            mc=mc,
            media_server=media_server,
            tracker=tracker,
            info=info,
            sub_manager=sub_manager,
            audio_manager=audio_manager,
            laptop_ip=laptop_ip,
            port=args.port,
            video_title=video_path.stem,
            active_audio=chosen_audio,
            active_sub=chosen_sub,
            burned_subs=burned_subs,
            log=log,
        )

        # 3. Tell TV to play and wait until playback actually starts
        print("Sending play command to TV...")
        started = session.load_video(served_path, chosen_audio, current_time=None, wait_timeout=25.0)

        if not started:
            if not media_server.first_request_event.is_set():
                print("\n[DIAGNOSTIC] Playback did NOT start, and the TV NEVER requested the video URL.")
                print(
                    "This points to a NETWORK or FIREWALL problem, NOT a video format problem."
                )
                print("Check:")
                print(f"  - Windows Firewall allowing inbound TCP port {args.port}")
                print(f"  - Whether the TV can reach {laptop_ip}:{args.port} (no hotspot client isolation / VPN)")
                print("  - That both devices are on the same subnet")
            else:
                print("\n[DIAGNOSTIC] The TV requested the video URL from your laptop, but playback FAILED.")
                print(
                    "This points to a CODEC / CONTAINER / FORMAT problem, not a network problem."
                )
                if tracker.last_error:
                    print(f"Cast error detail: {tracker.last_error}")
                print("Re-run and choose transcoding (-c:v libx264 -c:a aac) to fix format compatibility.")
            return 1

        print("\nPlayback started on TV!")

        # 4. Terminal controls while playing
        run_playback_controls(session, log)

        if tracker.error_event.is_set():
            print(f"\nPlayback stopped with error: {tracker.last_error}")
        elif tracker.ended_event.is_set():
            print("\nPlayback finished on TV.")

        return 0

    except KeyboardInterrupt:
        print("\nInterrupted; shutting down cleanly...")
        return 0
    finally:
        # 5. Clean shutdown: stop playback, stop discovery, stop server, cancel bg remux, remove temp files
        print("Cleaning up...")
        if audio_manager is not None:
            try:
                audio_manager.cancel()
            except Exception:
                pass
        if cast is not None:
            try:
                cast.media_controller.stop()
            except Exception:
                pass
            try:
                cast.disconnect(timeout=3)
            except Exception:
                pass
        if browser is not None:
            try:
                browser.stop_discovery()
            except Exception:
                pass
        if media_server is not None:
            try:
                media_server.stop()
            except Exception:
                pass
        for tf in extra_temp_files:
            if tf.exists():
                try:
                    tf.unlink()
                    log.debug("CLEANUP", f"Removed temp file {tf}")
                except OSError as err:
                    print(f"Warning: could not remove temp file {tf}: {err}")
        if temp_dir.exists():
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
                log.debug("CLEANUP", f"Removed temp dir {temp_dir}")
            except OSError as err:
                print(f"Warning: could not remove temp dir {temp_dir}: {err}")
        print("Shutdown complete.")


if __name__ == "__main__":
    raise SystemExit(main())
