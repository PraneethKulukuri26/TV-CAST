"""Windows idle-sleep inhibitor backed by a single affinity-safe daemon thread."""

from __future__ import annotations

import atexit
import ctypes
import queue
import sys
import threading
import time
from typing import Any, Callable

from tvcast.logging_utils import VerboseLogger

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
DEFAULT_PAUSE_RELEASE_SEC = 600.0
DEFAULT_WATCHDOG_INTERVAL_SEC = 2.0
DEFAULT_SUSPEND_GAP_SEC = 10.0


class SleepInhibitor:
    """Prevent Windows idle sleep while keeping display sleep allowed, using one worker thread.

    Win32's SetThreadExecutionState tracks execution-state flags per OS thread, so all calls
    must run inside a single dedicated thread to guarantee acquire() and release() match.
    """

    def __init__(
        self,
        *,
        pause_grace_sec: float = DEFAULT_PAUSE_RELEASE_SEC,
        watchdog_interval_sec: float = DEFAULT_WATCHDOG_INTERVAL_SEC,
        suspend_gap_sec: float = DEFAULT_SUSPEND_GAP_SEC,
        enabled: bool | None = None,
        set_state_fn: Callable[[int], Any] | None = None,
        log: VerboseLogger | None = None,
        clock_fn: Callable[[], tuple[float, float]] | None = None,
    ) -> None:
        self._enabled = (sys.platform == "win32") if enabled is None else bool(enabled)
        self._pause_grace_sec = max(0.0, float(pause_grace_sec))
        self._watchdog_interval_sec = max(0.02, float(watchdog_interval_sec))
        self._suspend_gap_sec = max(0.05, float(suspend_gap_sec))
        self._set_state_fn = set_state_fn or self._default_set_state
        self._log = log
        self._clock_fn = clock_fn or (lambda: (time.time(), time.monotonic()))

        self._lock = threading.Lock()
        self._active = False
        self._closed = False
        self._pause_seq = 0
        self._pause_timer: threading.Timer | None = None
        self._commands: queue.Queue[str | None] = queue.Queue()
        self._thread: threading.Thread | None = None

        if self._enabled:
            self._thread = threading.Thread(
                target=self._worker,
                name="tvcast-sleep-inhibitor",
                daemon=True,
            )
            self._thread.start()
            atexit.register(self.close)
        elif self._log is not None:
            self._log.debug("POWER", "Sleep inhibitor disabled (non-Windows platform).")

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def _log_debug(self, msg: str) -> None:
        if self._log is not None:
            self._log.debug("POWER", msg)

    @staticmethod
    def _default_set_state(flags: int) -> int:
        return int(ctypes.windll.kernel32.SetThreadExecutionState(flags))

    def _apply_state(self, flags: int) -> None:
        try:
            res = self._set_state_fn(flags)
            tid = threading.get_ident()
            if res == 0:
                self._log_debug(f"SetThreadExecutionState({flags:#x}) returned 0 (failed) [thread={tid}].")
            elif res is not None:
                self._log_debug(f"SetThreadExecutionState({flags:#x}) ok (prev={int(res) & 0xFFFFFFFF:#x}) [thread={tid}].")
            else:
                self._log_debug(f"SetThreadExecutionState({flags:#x}) applied [thread={tid}].")
        except Exception as err:
            self._log_debug(f"SetThreadExecutionState({flags:#x}) failed: {err!r}")

    def _check_suspend_gap(self, prev_wall: float, prev_mono: float) -> tuple[float, float]:
        now_wall, now_mono = self._clock_fn()
        wall_delta = now_wall - prev_wall
        mono_delta = now_mono - prev_mono
        threshold = self._watchdog_interval_sec + self._suspend_gap_sec
        if (wall_delta >= threshold or mono_delta >= threshold) and self.is_active:
            gap = max(wall_delta, mono_delta)
            self._log_debug(
                f"Suspend/freeze gap detected while active: wall_delta={wall_delta:.2f}s "
                f"mono_delta={mono_delta:.2f}s (threshold={threshold:.2f}s)"
            )
            if self._log is not None:
                self._log.info(
                    f"[WARN] System sleep or pause detected (~{gap:.1f}s); "
                    "manual sleep or lid close can drop Wi-Fi/hotspot and TV playback."
                )
        return now_wall, now_mono

    def _worker(self) -> None:
        self._log_debug(f"Sleep inhibitor worker started [thread={threading.get_ident()}].")
        last_wall, last_mono = self._clock_fn()
        while True:
            try:
                cmd = self._commands.get(timeout=self._watchdog_interval_sec)
            except queue.Empty:
                last_wall, last_mono = self._check_suspend_gap(last_wall, last_mono)
                continue

            last_wall, last_mono = self._check_suspend_gap(last_wall, last_mono)
            if cmd is None:
                self._apply_state(ES_CONTINUOUS)
                break
            if cmd == "acquire":
                self._apply_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            elif cmd == "release":
                self._apply_state(ES_CONTINUOUS)
        self._log_debug(f"Sleep inhibitor worker stopped [thread={threading.get_ident()}].")

    def _cancel_pause_timer_locked(self) -> bool:
        self._pause_seq += 1
        had_timer = self._pause_timer is not None
        if self._pause_timer is not None:
            self._pause_timer.cancel()
            self._pause_timer = None
        return had_timer

    def _on_pause_timeout(self, seq: int) -> None:
        with self._lock:
            if self._closed or seq != self._pause_seq or not self._active:
                return
            self._pause_timer = None
            self._active = False
            self._log_debug(
                f"Pause grace ({self._pause_grace_sec:.0f}s) elapsed; releasing ES_SYSTEM_REQUIRED."
            )
            self._commands.put("release")

    def acquire(self, reason: str = "playback") -> None:
        """Keep the system awake during active prep/buffering/playback and cancel any pause timer."""
        if not self._enabled:
            return
        with self._lock:
            had_timer = self._cancel_pause_timer_locked()
            if had_timer:
                self._log_debug(f"Canceled pending pause sleep-release timer (reason={reason}).")
            if not self._closed and not self._active:
                self._active = True
                self._log_debug(f"Acquire ES_SYSTEM_REQUIRED (reason={reason}).")
                self._commands.put("acquire")

    def on_paused(self, reason: str = "paused") -> None:
        """Allow idle sleep after pause_grace_sec if playback stays paused."""
        if not self._enabled:
            return
        with self._lock:
            self._cancel_pause_timer_locked()
            if self._closed or not self._active:
                return
            if self._pause_grace_sec <= 0.0:
                self._active = False
                self._log_debug(f"Paused with 0s grace (reason={reason}); releasing ES_SYSTEM_REQUIRED.")
                self._commands.put("release")
                return
            seq = self._pause_seq
            timer = threading.Timer(self._pause_grace_sec, self._on_pause_timeout, args=(seq,))
            timer.daemon = True
            self._pause_timer = timer
            timer.start()
            self._log_debug(
                f"Playback paused (reason={reason}); scheduling sleep release in {self._pause_grace_sec:.0f}s."
            )

    def release(self, reason: str = "idle") -> None:
        """Immediately restore normal Windows idle-sleep behavior."""
        if not self._enabled:
            return
        with self._lock:
            self._cancel_pause_timer_locked()
            if not self._closed and self._active:
                self._active = False
                self._log_debug(f"Release ES_SYSTEM_REQUIRED (reason={reason}).")
                self._commands.put("release")

    def close(self) -> None:
        """Release any active execution state and stop the dedicated worker thread."""
        if not self._enabled:
            return
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._cancel_pause_timer_locked()
            self._active = False
            self._log_debug("Closing sleep inhibitor.")
            self._commands.put(None)
            thread = self._thread
        try:
            atexit.unregister(self.close)
        except Exception:
            pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
