# Laptop-to-TV Cast

Cast a local video file from a Windows laptop to a TCL Google TV (or any Chromecast built-in device) over the local network, with multi-track audio switching and live WebVTT subtitles.

## Prerequisites (Windows)

1. **Python 3.10+**
2. **FFmpeg & FFprobe** (used to inspect tracks/codecs, extract/convert subtitles to WebVTT, and remux/transcode when requested):
   ```powershell
   winget install Gyan.FFmpeg
   ```
   Restart your terminal after installing so `ffmpeg` and `ffprobe` are on `PATH`.

## Setup

Create a virtual environment inside this folder and install the dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Run

### Option A: Desktop GUI Remote Controller
```powershell
.\.venv\Scripts\python.exe cast_gui.py
```
Load a local video file or paste a video URL to inspect its video format, audio language count/tracks, and subtitles, then cast and control playback (Play/Pause, `-30s`/`-5s`/`+5s`/`+30s`, seek bar, audio switching, live subtitle switching, subtitle delay, volume) without playing video locally.

### Option B: CLI
```powershell
python cast.py "C:\path\to\video.mp4"
```

### CLI Options

- `--list-tracks`: List all embedded audio/subtitle tracks and matching external subtitle files (`.srt`, `.vtt`, `.ass`, `.ssa`), then exit.
- `--audio <index|lang>`: Select initial audio track by 1-based index or language (e.g. `--audio 2` or `--audio eng`). Defaults to the file's default audio track.
- `--sub <index|lang|off>`: Select initial subtitle track by 1-based index, language, or `off`. Defaults to `off` unless a forced subtitle track matches the selected audio language.
- `--sub-mode {auto,sideload,burn}`: Subtitle delivery mode (`auto` = sideload WebVTT and offer burn-in on failure; `sideload` = WebVTT only; `burn` = burn subtitles into video; default `auto`).
- `--container {auto,mp4,mkv}`: Normalized single-audio variant container (`auto`, `mp4`, or `mkv`; default `auto`).
- `--selftest`: Run Phase 0 self-test with generated 60s 3-tone + 2-SRT MKV/MP4 clips on your TV.
- `--tv-ip 192.168.x.x`: Manual TV IP fallback if mDNS discovery finds no devices.
- `--port 8765`: Change the HTTP media server port (default `8765`).
- `--verbose` / `-v`: Log mDNS discovery details, `ffprobe` track lists, `ffmpeg` commands, `LOAD` payloads, every Cast `MediaStatus`, and every incoming `/video` and `/sub/*.vtt` HTTP request from the TV.

### Playback Controls

While playing (status bar shows position, duration, active audio, and active subtitle):
- `p` — Pause / resume
- `f` / `b` — Seek forward / backward 30s
- `s <seconds>` — Seek to a position in seconds (e.g., `s 120`) and press Enter
- `a` / `A` — Cycle to next audio track / pick audio track by number *(reloads at the current timestamp after background remux; cached once prepared)*
- `t` / `T` — Cycle to next subtitle (including Off) / pick subtitle by number *(live switch without interrupting playback for WebVTT text tracks)*
- `[` / `]` — Shift subtitle delay `-0.5s` / `+0.5s`
- `q` — Stop playback and quit cleanly (cleans up all temp files)

*(Audio controls are hidden when the file has only 1 audio track; subtitle controls are hidden when no subtitles are found.)*

## Windows Networking & Firewall Notes

- **Network Profile**: Make sure your Wi-Fi / Hotspot network profile is set to **Private** (a **Public** profile can block mDNS discovery and inbound connections).
- **Windows Firewall**: On startup, `cast.py` checks whether Windows Firewall is likely to block inbound TCP port `8765` (or `--port`). If it prints `[FAIL]`, allow that port from an **Administrator PowerShell**:
  ```powershell
  New-NetFirewallRule -DisplayName "Laptop-to-TV Cast (HTTP 8765)" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow -Profile Private,Public
  ```
- **Hotspots**: Phone hotspots sometimes enable AP/client isolation (devices cannot talk to each other). If your TV isn't discovered on a phone hotspot, try home Wi-Fi or Windows Mobile Hotspot, or pass `--tv-ip`.
