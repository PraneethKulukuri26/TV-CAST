"""FFprobe media inspection, external subtitle discovery, and Chromecast compatibility checks."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlparse

from tvcast.concurrency import CancellationToken, run_subprocess
from tvcast.config import (
    EXTERNAL_SUB_EXTS,
    IMAGE_SUB_CODECS,
    ISO_639_1,
    LANG_NAMES,
    SAFE_AUDIO_CODECS,
    SAFE_CONTAINERS,
    SAFE_PIX_FMTS,
    SAFE_VIDEO_CODECS,
    TEXT_SUB_CODECS,
)
from tvcast.logging_utils import VerboseLogger, format_channels, format_seconds, languages_match
from tvcast.models import AudioTrack, CompatibilityReport, MediaInfo, SubtitleTrack


def _parse_sub_language_token(token: str) -> str | None:
    """Return normalized language token only when it is a known language code or region tag."""
    low = token.lower()
    if low in LANG_NAMES or low in ISO_639_1:
        return low
    if "-" in low:
        base, region = low.split("-", 1)
        if (base in LANG_NAMES or base in ISO_639_1) and 2 <= len(region) <= 4 and region.isalnum():
            return low
    return None


def discover_external_subtitles(video_path: Path, start_track_id: int) -> list[SubtitleTrack]:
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
        if entry.suffix.lower() not in EXTERNAL_SUB_EXTS:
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
            elif low in ("sdh", "cc") or (low == "hi" and lang is not None):
                is_sdh = True
            else:
                parsed_lang = _parse_sub_language_token(tok) if lang is None else None
                if parsed_lang is not None:
                    lang = parsed_lang
                elif low == "hi":
                    is_sdh = True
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


def inspect_media(
    video_path: Path | str,
    ffprobe_bin: str,
    log: VerboseLogger,
    token: CancellationToken | None = None,
) -> MediaInfo:
    """Run ffprobe to inspect container, video stream, and all audio & subtitle tracks."""
    is_remote_url = isinstance(video_path, str) and urlparse(video_path).scheme.lower() in (
        "http",
        "https",
        "rtsp",
        "rtmp",
    )
    target_str = str(video_path)
    if not is_remote_url:
        local_path = Path(target_str)
        ext = local_path.suffix.lower().lstrip(".")
    else:
        url_path = urlparse(target_str).path or "/video.mp4"
        local_path = Path(url_path if url_path != "/" else "video.mp4")
        ext = local_path.suffix.lower().lstrip(".")

    cmd = [
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        target_str,
    ]
    res = run_subprocess(cmd, capture_output=True, text=True, timeout=30, token=token)
    if res.returncode != 0 or not (res.stdout or "").strip():
        raise RuntimeError(f"ffprobe failed to inspect {video_path}: {(res.stderr or '').strip()}")

    data = json.loads(res.stdout)
    log.debug("FFPROBE", json.dumps(data))

    fmt = data.get("format", {})
    streams = data.get("streams", [])
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    # Skip embedded cover art (attached_pic) when locating primary video stream
    video_stream = next(
        (s for s in video_streams if not (s.get("disposition") or {}).get("attached_pic")),
        video_streams[0] if video_streams else None,
    )
    video_stream_index = int(video_stream["index"]) if video_stream and "index" in video_stream else 0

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

    if not is_remote_url:
        subtitle_tracks.extend(discover_external_subtitles(local_path, len(subtitle_tracks) + 1))

    primary_audio = next((a for a in audio_tracks if a.is_default), audio_tracks[0] if audio_tracks else None)
    format_name = str(fmt.get("format_name", ""))
    if is_remote_url and not ext:
        fmt_low = format_name.lower()
        if "matroska" in fmt_low:
            ext = "mkv"
        elif "webm" in fmt_low:
            ext = "webm"
        elif "mp4" in fmt_low or "mov" in fmt_low:
            ext = "mp4"

    info = MediaInfo(
        path=local_path,
        container_ext=ext,
        format_name=format_name,
        duration=duration,
        start_time=start_time,
        video_codec=(video_stream.get("codec_name") if video_stream else None),
        video_profile=(video_stream.get("profile") if video_stream else None),
        pix_fmt=(video_stream.get("pix_fmt") if video_stream else None),
        width=(int(video_stream["width"]) if video_stream and video_stream.get("width") else None),
        height=(int(video_stream["height"]) if video_stream and video_stream.get("height") else None),
        audio_codec=(primary_audio.codec if primary_audio else None),
        audio_channels=(primary_audio.channels if primary_audio else None),
        video_stream_index=video_stream_index,
        is_remote=is_remote_url,
        source_url=(target_str if is_remote_url else None),
        audio_tracks=audio_tracks,
        subtitle_tracks=subtitle_tracks,
    )

    log.debug(
        "TRACKS",
        f"video_idx={video_stream_index} audio={[(a.num, a.stream_index, a.label, a.codec, a.channels, a.is_default) for a in audio_tracks]} "
        f"subs={[(s.track_id, s.source, s.stream_index, s.label, s.codec, s.is_image, s.is_forced) for s in subtitle_tracks]} "
        f"start_time={start_time}",
    )
    return info


def format_audio_entry(a: AudioTrack) -> str:
    flags = []
    if a.is_default:
        flags.append("[default]")
    if a.is_forced:
        flags.append("[forced]")
    flag_str = (" " + " ".join(flags)) if flags else ""
    return f"{a.num}) {a.label} ({a.codec}, {format_channels(a.channels)}){flag_str}"


def format_sub_entry(s: SubtitleTrack) -> str:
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
        print("Audio:     " + "  ".join(format_audio_entry(a) for a in info.audio_tracks))
    else:
        print("Audio:")
        for a in info.audio_tracks:
            print(f"  {format_audio_entry(a)}")

    if not info.subtitle_tracks:
        print("Subtitles: none")
    elif len(info.subtitle_tracks) <= 4:
        print("Subtitles: " + "  ".join(format_sub_entry(s) for s in info.subtitle_tracks))
    else:
        print("Subtitles:")
        for s in info.subtitle_tracks:
            print(f"  {format_sub_entry(s)}")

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
        if languages_match(spec, a.language) or spec.lower() in a.label.lower():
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
        if chosen_audio and chosen_audio.language:
            for s in info.subtitle_tracks:
                if s.is_forced and s.is_convertible and languages_match(s.language, chosen_audio.language):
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
        if languages_match(spec, s.language) or spec.lower() in s.label.lower()
    ]
    if not matches:
        raise SystemExit(
            f"Error: No subtitle track matching {sub_spec!r}. Use --list-tracks to see available tracks."
        )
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


def format_size_mb(path: Path) -> str:
    return f"{path.stat().st_size / (1024 * 1024):.1f} MB"
