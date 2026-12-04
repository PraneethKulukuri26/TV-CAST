"""Core domain models and session state enums."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import threading
from typing import Any

from tvcast.config import ISO_639_1
from tvcast.logging_utils import format_track_name


class SessionState(str, Enum):
    """Lifecycle states for a GUI or CLI casting session."""

    IDLE = "IDLE"
    INSPECTING = "INSPECTING"
    PREPARING = "PREPARING"
    LOADING = "LOADING"
    PLAYING = "PLAYING"
    PAUSED = "PAUSED"
    BUFFERING = "BUFFERING"
    ERROR = "ERROR"


@dataclass
class AudioTrack:
    """Represents a single audio stream inside a media container."""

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
    """Represents an embedded or external subtitle track."""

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
        base = low.split("-", 1)[0]
        mapped = ISO_639_1.get(base, base[:2] if len(base) == 3 else base)
        if "-" in low:
            return f"{mapped}-{low.split('-', 1)[1]}"
        return mapped

    @property
    def label(self) -> str:
        base = format_track_name(self.language, self.title, self.track_id)
        if self.is_sdh and "sdh" not in base.lower():
            return f"{base} SDH"
        return base


@dataclass
class MediaInfo:
    """Metadata and stream inventory extracted via ffprobe."""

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
    video_stream_index: int = 0
    is_remote: bool = False
    source_url: str | None = None
    audio_tracks: list[AudioTrack] = field(default_factory=list)
    subtitle_tracks: list[SubtitleTrack] = field(default_factory=list)


@dataclass
class CompatibilityReport:
    """Assessment of whether a media source + audio selection is TV-safe."""

    is_safe: bool
    container_only_issue: bool
    risks: list[str]
    info: MediaInfo


@dataclass
class CastDeviceInfo:
    """Lightweight Cast target descriptor safe to cache across disconnects."""

    friendly_name: str
    model_name: str
    host: str
    port: int
    uuid: Any = None
    cast_info: Any = None

    @property
    def display_label(self) -> str:
        name = self.friendly_name or "<unnamed>"
        return f"{name} ({self.host})"
