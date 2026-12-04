"""Interactive terminal playback control loops (Windows msvcrt & fallback line input)."""

from __future__ import annotations

import shutil
import sys
import threading
import time

if sys.platform == "win32":
    import msvcrt

from tvcast.cast.session import PlaybackSession, get_position_and_duration
from tvcast.logging_utils import VerboseLogger, format_seconds, parse_seek_arg
from tvcast.media.probe import format_audio_entry, format_sub_entry


def execute_control_command(
    cmd: str,
    session: PlaybackSession,
    log: VerboseLogger,
) -> bool:
    """Execute a single terminal playback command. Returns False if user requested quit ('q')."""
    raw = cmd.strip()
    if not raw:
        return True

    if raw in ("[", "]"):
        action = raw
        arg = ""
    else:
        parts = raw.split(maxsplit=1)
        head = parts[0]
        arg = parts[1] if len(parts) > 1 else ""
        action = head if head in ("A", "T") else head.lower()

    mc = session.mc

    if action == "q":
        return False

    pos, _dur, state = session.get_position_duration_state()

    if action == "p":
        if state == "PAUSED":
            mc.play()
            log.info("\n[Control] Resumed playback.")
        elif state in ("PLAYING", "BUFFERING"):
            mc.pause()
            log.info("\n[Control] Paused playback.")
        else:
            mc.play()
            log.info("\n[Control] Sent play.")
        time.sleep(0.25)
        mc.update_status()
        return True

    if action == "f":
        session.seek_to_position(pos + 30.0)
        return True

    if action == "b":
        session.seek_to_position(pos - 30.0)
        return True

    if action == "s":
        if not arg:
            log.info("\n[Control] Usage: s <seconds> (example: s 120)")
            return True
        target = parse_seek_arg(arg)
        if target is None:
            log.info(f"\n[Control] Invalid seek time '{arg}'. Use seconds like 's 120'.")
            return True
        session.seek_to_position(target)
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
            print(f" {marker} {format_audio_entry(a)}")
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
            print(f" {marker} {format_sub_entry(s_trk)}")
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


def build_controls_help(session: PlaybackSession) -> tuple[str, str]:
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


def run_playback_controls(session: PlaybackSession, log: VerboseLogger) -> None:
    """Interactive terminal playback control loop with live position, audio, and subs."""
    help_text, short_cmds = build_controls_help(session)
    print("\nPlayback controls:")
    print(help_text + "\n")

    if sys.platform == "win32" and sys.stdin is not None and sys.stdin.isatty():
        _run_windows_interactive_loop(session, short_cmds, log)
    else:
        _run_line_input_loop(session, log)


def _write_padded_status(text: str, prev_len: int) -> int:
    cols = shutil.get_terminal_size((100, 24)).columns
    clipped = text[: max(20, cols - 1)]
    pad = " " * max(0, prev_len - len(clipped))
    sys.stdout.write("\r" + clipped + pad)
    sys.stdout.flush()
    return len(clipped)


def _run_windows_interactive_loop(
    session: PlaybackSession,
    short_cmds: str,
    log: VerboseLogger,
) -> None:
    """Non-blocking Windows console loop supporting single-key shortcuts and 's <sec>'."""
    cmd_buf = ""
    last_draw = 0.0
    last_status_poll = time.monotonic()
    last_remux_pct = -1
    was_busy = False
    last_line_len = 0
    instant_keys = {"p", "f", "b", "q", "a", "A", "t", "T", "[", "]"}

    try:
        while not session.tracker.ended_event.is_set() and not session.tracker.error_event.is_set():
            try:
                now = time.monotonic()

                session.poll_pending_audio_swap()
                session.check_subtitle_fetch_diagnostic()

                if now - last_status_poll >= 10.0:
                    try:
                        session.mc.update_status()
                    except Exception as err:
                        log.debug("POLL", f"update_status error: {err}")
                    last_status_poll = now

                is_busy = session.audio_manager.busy
                if is_busy:
                    pct = session.audio_manager.progress_pct
                    lbl = session.audio_manager.progress_label or "audio"
                    if not was_busy or pct != last_remux_pct:
                        last_line_len = _write_padded_status(
                            f"  Preparing {lbl} audio... {pct}%", last_line_len
                        )
                        last_remux_pct = pct
                    was_busy = True
                else:
                    if was_busy:
                        sys.stdout.write("\n")
                        sys.stdout.flush()
                        was_busy = False
                        last_remux_pct = -1
                        last_draw = 0.0
                        last_line_len = 0

                    if not cmd_buf and (now - last_draw >= 1.0):
                        pos, dur, state = session.get_position_duration_state()
                        line = (
                            f"  [{state:<9}] {format_seconds(pos)} / {format_seconds(dur)} "
                            f"| {session.status_summary()} | ({short_cmds}): "
                        )
                        last_line_len = _write_padded_status(line, last_line_len)
                        last_draw = now

                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):
                        _ = msvcrt.getwch()
                        continue
                    if ch == "\x03":
                        raise KeyboardInterrupt
                    if ch in ("\r", "\n"):
                        sys.stdout.write("\n")
                        sys.stdout.flush()
                        last_line_len = 0
                        if cmd_buf.strip():
                            keep_going = execute_control_command(cmd_buf, session, log)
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
                            last_line_len = 0
                            keep_going = execute_control_command(ch, session, log)
                            if not keep_going:
                                break
                            last_draw = 0.0
                        elif not cmd_buf and ch.lower() in ("p", "f", "b", "q"):
                            sys.stdout.write(ch + "\n")
                            sys.stdout.flush()
                            last_line_len = 0
                            keep_going = execute_control_command(ch.lower(), session, log)
                            if not keep_going:
                                break
                            last_draw = 0.0
                        else:
                            cmd_buf += ch
                            sys.stdout.write(ch)
                            sys.stdout.flush()
                else:
                    time.sleep(0.08)
            except KeyboardInterrupt:
                raise
            except Exception as err:
                log.info(f"\n[WARN] Control loop recovered from error: {err}")
                log.debug("LOOP-ERR", repr(err))
                cmd_buf = ""
                time.sleep(0.5)
    finally:
        sys.stdout.write("\n")
        sys.stdout.flush()


def _run_line_input_loop(session: PlaybackSession, log: VerboseLogger) -> None:
    """Fallback line-oriented input loop with session-locked background swap polling."""
    stop_poll = threading.Event()

    def bg_poller() -> None:
        while not stop_poll.is_set() and not session.tracker.ended_event.is_set() and not session.tracker.error_event.is_set():
            try:
                session.poll_pending_audio_swap()
                session.check_subtitle_fetch_diagnostic()
            except Exception as err:
                log.debug("LINE-POLL-ERR", repr(err))
            stop_poll.wait(0.3)

    threading.Thread(target=bg_poller, name="line-bg-poller", daemon=True).start()
    try:
        while not session.tracker.ended_event.is_set() and not session.tracker.error_event.is_set():
            try:
                pos, dur, state = session.get_position_duration_state()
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
                if not execute_control_command(cmd, session, log):
                    break
            except KeyboardInterrupt:
                raise
            except Exception as err:
                log.info(f"\n[WARN] Control command recovered from error: {err}")
                log.debug("LINE-ERR", repr(err))
    finally:
        stop_poll.set()
