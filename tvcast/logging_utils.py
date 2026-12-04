"""Thread-safe logging (stdout + UI sink + persistent local file) and formatting helpers."""

from __future__ import annotations

import ctypes
from datetime import datetime
import mimetypes
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from typing import Callable, TextIO
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from tvcast.config import CONTENT_TYPE_MAP, ISO_639_1, LANG_NAMES


def create_session_log_file(prefix: str = "tvcast", base_dir: Path | None = None) -> Path:
    """Create a timestamped local diagnostic log file inside logs/."""
    root = base_dir or Path.cwd()
    logs_dir = root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return logs_dir / f"{prefix}_{ts}.log"


class VerboseLogger:
    """Thread-safe logger writing to optional stdout, UI sink, and always to a local log file."""

    def __init__(
        self,
        verbose: bool = False,
        sink: Callable[[str], None] | None = None,
        print_to_stdout: bool = True,
        log_file: Path | None = None,
    ) -> None:
        self.verbose = verbose
        self.sink = sink
        self.print_to_stdout = print_to_stdout
        self.log_file = log_file
        self._lock = threading.Lock()
        self._fp: TextIO | None = None
        if log_file is not None:
            try:
                log_file.parent.mkdir(parents=True, exist_ok=True)
                self._fp = open(log_file, "a", encoding="utf-8", errors="replace")
            except OSError:
                self._fp = None

    def _write_file(self, level: str, msg: str) -> None:
        if self._fp is None:
            return
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        for line in msg.splitlines() or [""]:
            self._fp.write(f"[{ts}] [{level}] {line}\n")
        self._fp.flush()

    def info(self, msg: str) -> None:
        with self._lock:
            self._write_file("INFO", msg)
            if self.print_to_stdout:
                try:
                    print(msg, flush=True)
                except OSError:
                    pass
            if self.sink is not None:
                self.sink(msg)

    def debug(self, category: str, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        line = f"[{ts}] [VERBOSE:{category}] {msg}"
        with self._lock:
            # Always record debug diagnostics in the local log file for post-mortem debugging
            self._write_file(f"DEBUG:{category}", msg)
            if not self.verbose:
                return
            if self.print_to_stdout:
                try:
                    print(line, flush=True)
                except OSError:
                    pass
            if self.sink is not None:
                self.sink(line)

    def close(self) -> None:
        with self._lock:
            if self._fp is not None:
                try:
                    self._fp.flush()
                    self._fp.close()
                except OSError:
                    pass
                self._fp = None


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
    """Format channel count as 1.0 / 2.0 / 5.1 / 7.1."""
    if not channels:
        return "?"
    mapping = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}
    return mapping.get(channels, f"{channels}ch")


def format_track_name(lang_code: str | None, title: str | None, fallback_num: int) -> str:
    """Produce a readable language/title label, handling 'und' or missing tags."""
    if lang_code and lang_code.lower() != "und":
        low = lang_code.lower()
        base = low.split("-", 1)[0]
        name = LANG_NAMES.get(low) or LANG_NAMES.get(base) or low.upper()
        if "-" in low and low not in LANG_NAMES:
            name = f"{name} ({low})"
        if title and title.strip() and title.strip().lower() not in (name.lower(), low, base, "/us"):
            return f"{name} ({title.strip()})"
        return name
    if title and title.strip() and title.strip() != "/us":
        return title.strip()
    return f"Track {fallback_num}"


def languages_match(lang_a: str | None, lang_b: str | None) -> bool:
    """Compare two language codes or names loosely (e.g. 'eng' == 'en' == 'English')."""
    if not lang_a or not lang_b:
        return False
    a = lang_a.strip().lower().split("-", 1)[0]
    b = lang_b.strip().lower().split("-", 1)[0]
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


def get_content_type(file_path: Path, format_name: str | None = None) -> str:
    """Return a Cast-friendly MIME Content-Type using extension and optional ffprobe format fallback."""
    ext = file_path.suffix.lower()
    if ext in CONTENT_TYPE_MAP:
        return CONTENT_TYPE_MAP[ext]
    if format_name:
        fmt_low = format_name.lower()
        if "matroska" in fmt_low:
            return "video/x-matroska"
        if "webm" in fmt_low:
            return "video/webm"
        if "mp4" in fmt_low or "mov" in fmt_low or "m4a" in fmt_low:
            return "video/mp4"
        if "mpegts" in fmt_low:
            return "video/mp2t"
        if "hls" in fmt_low or "applehttp" in fmt_low:
            return "application/x-mpegURL"
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or "application/octet-stream"


def normalize_source_input(raw: str) -> tuple[str, bool]:
    """Normalize a file path or URL (strips quotes, converts file:/// URLs to local paths)."""
    text = raw.strip()
    if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")):
        text = text[1:-1].strip()
    if not text:
        return "", False
    parsed = urlparse(text)
    scheme = parsed.scheme.lower()
    if scheme == "file":
        local = url2pathname(unquote(parsed.path))
        if parsed.netloc:
            local = f"\\\\{parsed.netloc}{local}"
        return local, False
    if scheme in ("http", "https", "rtsp", "rtmp"):
        return text, True
    return text, False


def print_ffmpeg_install_instructions() -> None:
    """Print Windows installation instructions for FFmpeg/FFprobe."""
    print("\nffmpeg / ffprobe was not found on PATH.")
    print("To install FFmpeg on Windows, run one of the following in PowerShell:")
    print("  winget install Gyan.FFmpeg")
    print("  # or with Chocolatey: choco install ffmpeg")
    print("  # or download static builds from https://www.gyan.dev/ffmpeg/builds/ and add bin/ to PATH.")
    print("Restart your terminal after installing.")


_PID_MARKER_FILE = ".tvcast.pid"


def _is_pid_running(pid: int) -> bool:
    """Return True if a process with the given PID appears to be alive."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return k32.GetLastError() == 5  # ERROR_ACCESS_DENIED => process exists
            try:
                exit_code = ctypes.c_ulong(0)
                if k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return False
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def get_free_disk_bytes(path: Path) -> int:
    """Return free bytes available on the filesystem containing path (or its nearest existing parent)."""
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return 0


def _candidate_temp_roots(preferred_paths: tuple[Path, ...] = ()) -> list[Path]:
    """Return deduplicated candidate parent directories for session temp files."""
    candidates: list[Path] = [Path(tempfile.gettempdir())]
    for path in preferred_paths:
        if sys.platform == "win32" and path.drive:
            candidates.append(Path(f"{path.drive}\\") / ".tvcast_tmp")
        elif path.parent != path:
            candidates.append(path.parent / ".tvcast_tmp")

    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            for code in range(ord("C"), ord("Z") + 1):
                root_str = f"{chr(code)}:\\"
                if k32.GetDriveTypeW(root_str) == 3:  # DRIVE_FIXED
                    candidates.append(Path(root_str) / ".tvcast_tmp")
        except Exception:
            pass

    seen: set[str] = set()
    unique: list[Path] = []
    for cand in candidates:
        key = os.path.normcase(str(cand))
        if key not in seen:
            seen.add(key)
            unique.append(cand)
    return unique


def cleanup_stale_temp_dirs(
    roots: list[Path] | None = None,
    prefixes: tuple[str, ...] = ("cast_gui_", "cast_session_"),
    exclude: Path | None = None,
    min_age_sec: float = 120.0,
) -> int:
    """Remove leftover temp directories whose owning process is dead or absent past min_age_sec."""
    scan_roots = roots if roots is not None else _candidate_temp_roots()
    now = time.time()
    removed = 0
    excl_key = os.path.normcase(str(exclude.resolve())) if exclude is not None else None

    for root in scan_roots:
        if not root.is_dir():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            if not any(entry.name.startswith(pref) for pref in prefixes):
                continue
            try:
                if excl_key is not None and os.path.normcase(str(entry.resolve())) == excl_key:
                    continue
            except OSError:
                pass

            pid_file = entry / _PID_MARKER_FILE
            should_remove = False
            if pid_file.is_file():
                try:
                    pid = int(pid_file.read_text(encoding="utf-8", errors="replace").strip())
                    should_remove = (pid != os.getpid()) and (not _is_pid_running(pid))
                except (ValueError, OSError):
                    should_remove = True
            else:
                try:
                    should_remove = (now - entry.stat().st_mtime) >= min_age_sec
                except OSError:
                    should_remove = False

            if should_remove:
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    removed += 1
        if root.name == ".tvcast_tmp":
            try:
                if not any(root.iterdir()):
                    root.rmdir()
            except OSError:
                pass
    return removed


def create_work_temp_dir(
    prefix: str = "cast_gui_",
    preferred_paths: tuple[Path, ...] = (),
    min_free_bytes: int = 4 * 1024**3,
) -> Path:
    """Clean stale session dirs and create a temporary working directory on a drive with free space."""
    candidates = _candidate_temp_roots(preferred_paths)
    cleanup_stale_temp_dirs(roots=candidates)

    default_root = candidates[0]
    default_free = get_free_disk_bytes(default_root)
    if default_free >= min_free_bytes:
        ordered = [default_root] + [c for c in candidates[1:]]
    else:
        ranked = sorted(candidates, key=get_free_disk_bytes, reverse=True)
        ordered = ranked

    for root in ordered:
        try:
            root.mkdir(parents=True, exist_ok=True)
            work_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=str(root)))
            (work_dir / _PID_MARKER_FILE).write_text(str(os.getpid()), encoding="utf-8")
            return work_dir
        except OSError:
            continue

    work_dir = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        (work_dir / _PID_MARKER_FILE).write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    return work_dir


def remove_work_temp_dir(temp_dir: Path) -> None:
    """Remove a working temp directory and prune its parent .tvcast_tmp folder if now empty."""
    shutil.rmtree(temp_dir, ignore_errors=True)
    parent = temp_dir.parent
    if parent.name == ".tvcast_tmp":
        try:
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass
