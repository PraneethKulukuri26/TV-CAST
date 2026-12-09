"""Thread-safe Chromecast event tracker with stale-status filtering."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any

from tvcast.logging_utils import VerboseLogger

if TYPE_CHECKING:
    from tvcast.power import SleepInhibitor


class CastEventTracker:
    """Receives Cast receiver, media, connection, and launch error events with per-load tracking."""

    def __init__(self, log: VerboseLogger, sleep_inhibitor: SleepInhibitor | None = None) -> None:
        self.log = log
        self.sleep_inhibitor = sleep_inhibitor
        self.playing_event = threading.Event()
        self.error_event = threading.Event()
        self.ended_event = threading.Event()
        self.track_confirm_event = threading.Event()

        self.last_error: str | None = None
        self.load_token: int = 0
        self.expected_content_id: str | None = None
        self.old_session_id: int | None = None
        self.current_content_id: str | None = None
        self.current_session_id: int | None = None
        self.confirmed_active_tracks: list[int] = []
        self.last_player_state: str = "UNKNOWN"
        self.last_idle_reason: str | None = None

        self._seen_active_playback = False
        self._seen_new_load_transition = False
        self._last_active_tracks: list[int] | None = None
        self._expected_track_ids: list[int] | None = None
        self.connection_status: str = "CONNECTED"
        self.disconnected_since: float | None = None
        self.receiver_idle_since: float | None = None
        self._lock = threading.Lock()

    def begin_load(self, expected_content_id: str, old_session_id: int | None) -> int:
        with self._lock:
            self.load_token += 1
            self.expected_content_id = expected_content_id
            self.old_session_id = old_session_id
            self.playing_event.clear()
            self.error_event.clear()
            self.ended_event.clear()
            self.last_error = None
            self._seen_active_playback = False
            self._seen_new_load_transition = False
            self.receiver_idle_since = None
            return self.load_token

    def expect_active_tracks(self, expected_ids: list[int]) -> None:
        with self._lock:
            self._expected_track_ids = list(expected_ids)
            if list(self.confirmed_active_tracks) == list(expected_ids):
                self.track_confirm_event.set()
            else:
                self.track_confirm_event.clear()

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
        content_id = getattr(status, "content_id", None)
        session_id = getattr(status, "media_session_id", None)
        active_subs = getattr(status, "current_subtitle_tracks", None)
        active_list = list(active_subs) if active_subs is not None else []

        try:
            all_fields = {
                k: v for k, v in vars(status).items()
                if k != "subtitle_tracks"
            }
            all_fields["tracks_count"] = len(getattr(status, "subtitle_tracks", []) or [])
            self.log.debug("MEDIA-FULL", repr(all_fields))
        except Exception:
            pass

        power_action: str | None = None
        with self._lock:
            matches_expected_url = (
                self.expected_content_id is None
                or content_id == self.expected_content_id
            )
            is_new_session = (
                self.old_session_id is None
                or (session_id is not None and session_id != self.old_session_id)
                or self._seen_new_load_transition
            )

            if matches_expected_url:
                self.last_player_state = str(state or "UNKNOWN")
                self.last_idle_reason = idle_reason
                if content_id:
                    self.current_content_id = content_id
                if session_id is not None:
                    self.current_session_id = session_id
                if state in ("PLAYING", "PAUSED", "BUFFERING"):
                    self.receiver_idle_since = None
                if state in ("PLAYING", "BUFFERING"):
                    power_action = "acquire"
                elif state == "PAUSED":
                    power_action = "paused"
            elif (
                self._seen_active_playback
                and self.expected_content_id is not None
                and content_id is None
                and session_id is None
                and str(state or "UNKNOWN") == "UNKNOWN"
            ):
                if self.connection_status == "CONNECTED" and self.receiver_idle_since is None:
                    self.receiver_idle_since = time.monotonic()

            if state in ("IDLE", "BUFFERING") and matches_expected_url and idle_reason != "INTERRUPTED":
                self._seen_new_load_transition = True

            if active_subs != self._last_active_tracks:
                self._last_active_tracks = list(active_list)
                self.log.debug(
                    "TRACKS-CAST",
                    f"activeTrackIds={active_list} registered_tracks={len(getattr(status, 'subtitle_tracks', []) or [])} "
                    f"session={session_id}",
                )

            if matches_expected_url:
                self.confirmed_active_tracks = active_list
                if self._expected_track_ids is not None and active_list == self._expected_track_ids:
                    self.track_confirm_event.set()

            self.log.debug(
                "MEDIA",
                f"token={self.load_token} state={state} idle_reason={idle_reason} "
                f"time={cur} dur={dur} sid={session_id} cid={content_id} activeSubs={active_list}",
            )

            if state == "PLAYING":
                if matches_expected_url and session_id is not None and is_new_session:
                    self._seen_active_playback = True
                    self.playing_event.set()
                elif not matches_expected_url:
                    self.log.debug(
                        "STALE-STATUS",
                        f"Ignored PLAYING from old content_id={content_id} (expecting {self.expected_content_id})",
                    )
            elif state == "IDLE" and idle_reason != "INTERRUPTED":
                if matches_expected_url and idle_reason in ("ERROR", "INVALID_COMMAND"):
                    self.last_error = f"Media player IDLE with reason={idle_reason}"
                    self.error_event.set()
                    power_action = "release"
                elif matches_expected_url and self._seen_active_playback:
                    if idle_reason in ("FINISHED", "CANCELLED"):
                        self.ended_event.set()
                    power_action = "release"

        if self.sleep_inhibitor is not None and power_action is not None:
            if power_action == "acquire":
                self.sleep_inhibitor.acquire(reason=f"cast {state}")
            elif power_action == "paused":
                self.sleep_inhibitor.on_paused(reason="cast PAUSED")
            elif power_action == "release":
                self.sleep_inhibitor.release(reason=f"cast IDLE ({idle_reason or 'stopped'})")

    def new_connection_status(self, status: Any) -> None:
        conn = str(getattr(status, "status", status) or "")
        self.log.debug("CONN", f"connection_status={conn}")
        with self._lock:
            self.connection_status = conn
            if conn in ("LOST", "FAILED"):
                if self.disconnected_since is None:
                    self.disconnected_since = time.monotonic()
            elif conn == "CONNECTED":
                self.disconnected_since = None

    def get_drop_reason(
        self,
        now: float | None = None,
        disconnect_grace_sec: float = 15.0,
        idle_grace_sec: float = 6.0,
    ) -> tuple[str | None, bool]:
        """Return (drop_reason, needs_status_recheck) if TV unexpectedly disconnected or reset idle."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            if self.disconnected_since is not None and (ts - self.disconnected_since) >= disconnect_grace_sec:
                return f"TV connection lost for {ts - self.disconnected_since:.0f}s.", False
            if self.receiver_idle_since is not None and self.connection_status == "CONNECTED":
                idle_age = ts - self.receiver_idle_since
                if idle_age >= idle_grace_sec:
                    return "TV exited playback (connection dropped or receiver reset).", False
                if idle_age >= 2.0:
                    return None, True
            return None, False

    def new_launch_error(self, launch_failure: Any) -> None:
        msg = f"Cast launch error: {launch_failure}"
        self.log.debug("CAST", msg)
        with self._lock:
            self.last_error = msg
            self.error_event.set()
