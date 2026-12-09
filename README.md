# Laptop-to-TV Cast

Cast a local video file (or video URL) from a Windows laptop to **any Android TV / Google TV or Chromecast built-in device** over your local network or Windows Mobile Hotspot, with multi-track audio switching, hardware-accelerated live HLS transcoding, and live WebVTT subtitles.

## Supported Devices

- **Works with:** Any **Android TV / Google TV** with Chromecast built-in (Sony, TCL, Hisense, Xiaomi, OnePlus, etc.) and standalone **Chromecast / Google TV Streamer** devices (uses Google Cast mDNS `_googlecast._tcp.local.` on TCP port `8009`).
- **Not supported natively:** TVs without Google Cast (e.g., Samsung Tizen, LG webOS, Roku TV, Fire TV) unless connected through a Chromecast / Google TV device.
- **Codec compatibility:** TV hardware decoders vary for HEVC/x265, 10-bit, and AC3/EAC3/DTS audio. Using **HLS** stream mode transcodes on the fly to standard 8-bit **H.264 + AAC** for reliable playback across all Android TV and Chromecast devices.

## Architecture

The codebase is organized as a layered package (`tvcast/`) with backwards-compatible CLI and GUI entrypoints:

- `cast.py` / `cast_gui.py`: Thin entrypoints for CLI and desktop GUI.
- `tvcast/config.py`, `models.py`, `logging_utils.py`, `concurrency.py`: Domain models, cooperative `CancellationToken` + `ProcessRegistry`, and `SingleWriterExecutor` serialized Cast command queue.
- `tvcast/network.py`: Windows network profile / firewall checks and active LAN IP detection.
- `tvcast/media/`: `ffprobe` inspection (`probe.py`), hardware-accelerated FFmpeg transcode/burn-in (`ffmpeg.py`), WebVTT cleaning/delay (`subtitles.py`), cancel-and-replace single-audio builder (`audio.py`), and optional HLS streaming (`hls.py`).
- `tvcast/server/http_server.py`: Threaded HTTP/1.1 keep-alive Flask media server supporting Byte-Range (`206`), CORS, `/sub/*.vtt`, `/hls/*`, and optional `/remote` mobile control endpoints (`remote.py`).
- `tvcast/cast/`: Cast mDNS discovery & host-based device factory (`discovery.py`), thread-safe `CastEventTracker` (`tracker.py`), and `PlaybackSession` (`session.py`).
- `tvcast/cli/` & `tvcast/gui/`: Terminal controls / self-test suite and Tkinter desktop remote controller (`CastController` + `CastRemoteGUI`).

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
Load a local video file or paste a video URL to inspect its video format, audio language count/tracks, and subtitles, then cast and control playback (Play/Pause, `-30s`/`-5s`/`+5s`/`+30s`, seek bar, audio switching, live subtitle switching, subtitle delay, volume) without playing video locally. Click **Phone Remote (QR)** to scan a QR code and control playback from your phone offline over the same Wi-Fi or Windows Hotspot. Includes Container (`auto`/`mp4`/`mkv`), Stream Mode (`file`/`hls`), Quality (`Balanced (4M)` / `Hotspot (2.5M)` / `High (6M)`), and Fast Start pass-through controls. Session diagnostics are automatically written to `logs/tvcast_gui_*.log`.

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
- `--stream-mode {file,hls}`: Streaming delivery mode (`file` = Byte-Range MP4/MKV, `hls` = on-demand HLS segments for faster MKV startup/switching; default `file`).
- `--direct-stream`: Skip upfront single-audio remux when playing the default audio track with safe codecs.
- `--selftest`: Run Phase 0 self-test with generated 60s 3-tone + 2-SRT MKV/MP4 clips on your TV.
- `--tv-ip 192.168.x.x`: Manual TV IP fallback if mDNS discovery finds no devices.
- `--port 8765`: Change the HTTP media server port (default `8765`).
- `--verbose` / `-v`: Log mDNS discovery details, `ffprobe` track lists, `ffmpeg` commands, `LOAD` payloads, every Cast `MediaStatus`, and every incoming HTTP request from the TV.

### Playback Controls

While playing (status bar shows position, duration, active audio, and active subtitle):
- `p` — Pause / resume
- `f` / `b` — Seek forward / backward 30s
- `s <seconds>` — Seek to a position in seconds (e.g., `s 120`) and press Enter
- `a` / `A` — Cycle to next audio track / pick audio track by number *(cancels any earlier in-flight prep and switches cleanly)*
- `t` / `T` — Cycle to next subtitle (including Off) / pick subtitle by number *(live switch without interrupting playback for WebVTT text tracks)*
- `[` / `]` — Shift subtitle delay `-0.5s` / `+0.5s`
- `q` — Stop playback and quit cleanly (cleans up all temp files)

## Running Automated Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Windows Networking & Firewall Notes

- **Network Profile**: Make sure your Wi-Fi / Hotspot network profile is set to **Private** (a **Public** profile can block mDNS discovery and inbound connections).
- **Windows Firewall**: On startup, `cast.py` and `cast_gui.py` check whether Windows Firewall is likely to block inbound TCP port `8765` (or `--port`). If it prints `[FAIL]`, allow that port from an **Administrator PowerShell**:
  ```powershell
  New-NetFirewallRule -DisplayName "Laptop-to-TV Cast (HTTP 8765)" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow -Profile Private,Public
  ```
- **Hotspots**: Phone hotspots sometimes enable AP/client isolation (devices cannot talk to each other). If your TV isn't discovered on a phone hotspot, try home Wi-Fi or Windows Mobile Hotspot, or pass `--tv-ip`.
- **Windows Power & Sleep**: While preparing, buffering, or playing media, `tvcast` holds Windows `ES_SYSTEM_REQUIRED` (via a dedicated daemon thread) to prevent idle sleep while still letting your laptop screen dim/turn off. It automatically releases 10 minutes after pausing or immediately on Stop/Idle/Exit. Note: `ES_SYSTEM_REQUIRED` prevents *idle* sleep, but closing the laptop lid will still trigger sleep if Windows Power Options set *"When I close the lid"* to **Sleep**.
