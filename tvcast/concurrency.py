"""Cooperative cancellation tokens, tracked subprocess registry, and serialized Cast executor."""

from __future__ import annotations

from concurrent.futures import Future
import queue
import subprocess
import sys
import threading
from typing import Any, Callable


class CancelledError(RuntimeError):
    """Raised when an operation is aborted due to a newer user action or shutdown."""


def _windows_creation_flags(hide_window: bool) -> int:
    if sys.platform == "win32" and hide_window:
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


class ProcessRegistry:
    """Tracks active child Popen processes for deterministic termination on cancel/exit."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen[Any]] = set()

    def register(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._procs.add(proc)

    def unregister(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._procs.discard(proc)

    @staticmethod
    def terminate_proc(proc: subprocess.Popen[Any], timeout: float = 2.5) -> None:
        if proc.poll() is not None:
            return
        if sys.platform == "win32":
            # Kill entire process tree so wrapper shims (e.g. Chocolatey ffmpeg.EXE) don't orphan child processes
            try:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=3.0,
                    creationflags=flags,
                )
                proc.wait(timeout=1.5)
                return
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=timeout)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass

    def cancel_all(self) -> None:
        with self._lock:
            snapshot = list(self._procs)
        for proc in snapshot:
            self.terminate_proc(proc)


class CancellationToken:
    """Thread-safe cooperative cancellation signal linked to child subprocesses."""

    def __init__(
        self,
        registry: ProcessRegistry | None = None,
        parent: CancellationToken | None = None,
    ) -> None:
        self._event = threading.Event()
        self._registry = registry or ProcessRegistry()
        self._parent = parent
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen[Any]] = set()

    @property
    def is_cancelled(self) -> bool:
        if self._event.is_set():
            return True
        return self._parent is not None and self._parent.is_cancelled

    def wait(self, timeout: float) -> bool:
        return self._event.wait(timeout=timeout)

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled:
            raise CancelledError("Operation cancelled")

    def track_process(self, proc: subprocess.Popen[Any]) -> None:
        self._registry.register(proc)
        with self._lock:
            if self.is_cancelled:
                # Cancel happened concurrently with spawn
                self._registry.terminate_proc(proc)
                return
            self._procs.add(proc)

    def untrack_process(self, proc: subprocess.Popen[Any]) -> None:
        self._registry.unregister(proc)
        with self._lock:
            self._procs.discard(proc)

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            procs = list(self._procs)
        for proc in procs:
            self._registry.terminate_proc(proc)


def popen_subprocess(
    cmd: list[str],
    *,
    cwd: str | None = None,
    stdout: Any = subprocess.PIPE,
    stderr: Any = subprocess.PIPE,
    text: bool = False,
    bufsize: int = -1,
    hide_window: bool = True,
    token: CancellationToken | None = None,
) -> subprocess.Popen[Any]:
    """Launch a subprocess with UTF-8 decoding (when text=True), optional window hiding, and tracking."""
    if token is not None:
        token.raise_if_cancelled()

    kwargs: dict[str, Any] = {
        "cwd": cwd,
        "stdout": stdout,
        "stderr": stderr,
        "bufsize": bufsize,
    }
    if text:
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
    flags = _windows_creation_flags(hide_window)
    if flags:
        kwargs["creationflags"] = flags

    proc = subprocess.Popen(cmd, **kwargs)
    if token is not None:
        token.track_process(proc)
        if token.is_cancelled:
            token.untrack_process(proc)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
            raise CancelledError("Operation cancelled")
    return proc


def run_subprocess(
    cmd: list[str],
    *,
    cwd: str | None = None,
    capture_output: bool = True,
    text: bool = True,
    timeout: float | None = None,
    hide_window: bool = True,
    token: CancellationToken | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Run a subprocess synchronously with UTF-8 safety and optional CancellationToken support."""
    if token is None:
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "capture_output": capture_output,
            "timeout": timeout,
        }
        if text:
            kwargs["text"] = True
            kwargs["encoding"] = "utf-8"
            kwargs["errors"] = "replace"
        flags = _windows_creation_flags(hide_window)
        if flags:
            kwargs["creationflags"] = flags
        return subprocess.run(cmd, **kwargs)

    stdout_opt = subprocess.PIPE if capture_output else None
    stderr_opt = subprocess.PIPE if capture_output else None
    proc = popen_subprocess(
        cmd,
        cwd=cwd,
        stdout=stdout_opt,
        stderr=stderr_opt,
        text=text,
        hide_window=hide_window,
        token=token,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        ProcessRegistry.terminate_proc(proc)
        raise
    finally:
        token.untrack_process(proc)

    token.raise_if_cancelled()
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


class SingleWriterExecutor:
    """Serializes Cast commands on a single dedicated worker thread so RPCs never race."""

    def __init__(self, name: str = "cast-command-actor") -> None:
        self._queue: queue.Queue[tuple[Callable[[], Any], Future[Any]] | None] = queue.Queue()
        self._closed = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            fn, fut = item
            if fut.set_running_or_notify_cancel():
                try:
                    res = fn()
                except BaseException as exc:
                    fut.set_exception(exc)
                else:
                    fut.set_result(res)

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future[Any]:
        fut: Future[Any] = Future()
        with self._lock:
            if self._closed:
                fut.set_exception(RuntimeError("SingleWriterExecutor is closed"))
                return fut
            self._queue.put((lambda: fn(*args, **kwargs), fut))
        return fut

    def shutdown(self, wait: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._queue.put(None)
        if wait and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)
