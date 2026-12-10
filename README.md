# TV-CAST — Laptop-to-TV Cast Controller

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows-0078D6.svg)](#prerequisites-windows)
[![Cast: Google TV / Chromecast](https://img.shields.io/badge/Cast-Android%20TV%20%2F%20Chromecast-34A853.svg)](#supported-devices)

Cast local video files (`.mkv`, `.mp4`, HEVC/10-bit, multi-audio) or video URLs from a Windows laptop to **any Android TV / Google TV or Chromecast built-in device** — with **nothing to install on your TV**, **no HDMI cable/hub**, and **no screen mirroring** (keep working on your laptop while the movie plays on the TV). Works over home Wi-Fi or an **offline Windows Mobile Hotspot**, with live audio-language switching, real-time subtitle delay tuning, Windows sleep protection, and an **offline Phone Remote** via QR code.

---

## Screenshots

### Desktop Controller (Tkinter Dark UI)
<p align="center">
  <img src="docs/screenshots/desktop_gui.png" alt="TV-CAST Desktop Controller GUI" width="760">
</p>

### Phone-as-a-Remote (Scan QR & Control Offline)
<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/screenshots/qr_popup.png" alt="Phone Remote QR Code Popup" width="320"><br>
      <sub><b>QR Code Popup (Zero-Pillow <code>segno</code> + <code>tk.PhotoImage</code>)</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/screenshots/mobile_remote.png" alt="Mobile Web Remote UI on Android" width="260"><br>
      <sub><b>Offline Mobile Web UI (Zero-CDN HTML/JS on Port 8765)</b></sub>
    </td>
  </tr>
</table>

---

## Why I Built This

I had movies stored on my Windows laptop, **no HDMI port or USB-C hub** to wire into the TV, and **Windows screen casting (`Win + K` / Miracast) wouldn't connect or extend displays** properly. Every workaround I looked up either mirrored my desktop (stopping me from working on my laptop while someone watches) or required installing third-party server/receiver apps on **both** Windows and the Smart TV.

I wanted everything to run **100% locally on my laptop** with **zero apps installed on the TV**:

- **Keep using your laptop freely:** The video streams directly from a local Flask server to your TV's built-in Google Cast receiver in the background — no screen mirroring, no local media window hogging your workspace.
- **No Smart TV app required:** Works out of the box with any Android TV / Google TV or Chromecast dongle.
- **Built for real `.mkv` movie files:** Handles HEVC 10-bit, EAC3/DTS 5.1, multiple audio languages, and embedded/external subtitles via GPU-accelerated Live HLS transcoding (starts in seconds instead of forcing a 20-minute upfront convert), live audio/subtitle delay switching, Windows idle-sleep protection, and a zero-CDN Phone Remote UI.

---

## Key Features

- **Live HLS Transcoding & Smart Compatibility Checks:** Uses `ffprobe` to detect risky codecs/containers (HEVC/10-bit, AC3/EAC3/DTS) and automatically transcodes live to 8-bit **H.264 + AAC** using GPU acceleration when available (`h264_nvenc`, `h264_qsv`, `h264_amf`) with selectable quality presets (`Balanced 4M`, `Hotspot 2.5M`, `High 6M`).
- **Multi-Track Audio Switching:** Switch audio languages mid-movie with cancel-and-replace preparation (never blocks UI or leaks zombie `ffmpeg` processes).
- **WebVTT Subtitles + Real-Time Delay Shift:** Extracts embedded subtitles and discovers external `.srt`/`.vtt`/`.ass`/`.ssa` files, applies `-0.5s` / `+0.5s` delay offsets live without restarting playback, and offers burn-in fallback for image-based PGS/VobSub tracks.
- **Offline Phone Remote + QR Code (`/remote`):** Token-authenticated (`X-Remote-Token` / `?token=`) single-file dark mobile web UI hosted right on the existing Flask server (`0.0.0.0:8765`), serialized through the same command queue as the desktop UI. Works with **zero internet access** on a Windows Mobile Hotspot.
- **Prevent Windows Idle Sleep (`tvcast/power.py`):** Holds Win32 `ES_SYSTEM_REQUIRED` on a single thread-safe worker daemon while preparing, buffering, or playing (letting your laptop screen dim/turn off normally), auto-releases 10 minutes after pausing or immediately on Stop/Idle/Exit, and logs any manual-sleep/suspend gaps.
- **Resilient Local Streaming & Reconnects:** HTTP/1.1 persistent keep-alive Flask server with Byte-Range (`206`) seeking, direct host-based Chromecast reconnects resilient to mid-playback re-discovery, and Windows Firewall / network profile diagnostics saved to `logs/`.

---

## Supported Devices

- **Works with:** Any **Android TV / Google TV** with Chromecast built-in (Sony, TCL, Hisense, Xiaomi, OnePlus, etc.) and standalone **Chromecast / Google TV Streamer** devices (uses standard Google Cast mDNS `_googlecast._tcp.local.` on TCP port `8009`).
- **Not supported natively:** TVs without Google Cast (Samsung Tizen, LG webOS, Roku TV, Fire TV) unless connected through a Chromecast / Google TV dongle.

---

## Quick Start

### Prerequisites (Windows)

1. **Python 3.10+**
2. **FFmpeg & FFprobe** (codec inspection, WebVTT extraction, and live HLS/audio transcoding):
   ```powershell
   winget install Gyan.FFmpeg
   ```
   Restart your terminal after installing so `ffmpeg` and `ffprobe` are on `PATH`.

### Installation

```powershell
git clone https://github.com/PraneethKulukuri26/TV-CAST.git
cd TV-CAST
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Run Desktop GUI

```powershell
.\.venv\Scripts\python.exe cast_gui.py
```

1. Select a local video file (or paste a URL) and click **Detect Format & Tracks** (or **Cast to TV** directly).
2. Pick your TV, **Stream Mode** (`hls` recommended for HEVC/multi-audio MKVs; `file` for direct H.264+AAC MP4/MKV), and **Quality** preset.
3. Click **Phone Remote (QR)** anytime to open the QR popup and control playback from your phone.

### Run CLI

```powershell
.\.venv\Scripts\python.exe cast.py "C:\path\to\movie.mkv" --stream-mode hls
```

When playback starts, the terminal prints both status controls and the authenticated `Phone Remote URL`.

---

## CLI Options & Playback Controls

### CLI Flags

- `--list-tracks`: List all embedded audio/subtitle tracks and matching external subtitle files (`.srt`, `.vtt`, `.ass`, `.ssa`), then exit.
- `--audio <index|lang>`: Select initial audio track by 1-based index or language (e.g. `--audio 2` or `--audio eng`).
- `--sub <index|lang|off>`: Select initial subtitle track by 1-based index, language, or `off`. Defaults to `off` unless a forced track matches the chosen audio language.
- `--sub-mode {auto,sideload,burn}`: Subtitle delivery mode (`auto` = WebVTT with burn-in fallback; `sideload` = WebVTT only; `burn` = burn subtitles into video).
- `--container {auto,mp4,mkv}`: Normalized single-audio variant container (`auto`, `mp4`, or `mkv`).
- `--stream-mode {file,hls}`: Streaming delivery mode (`file` = Byte-Range MP4/MKV, `hls` = live H.264+AAC HLS segments).
- `--direct-stream`: Skip upfront single-audio remux when playing the default audio track with TV-safe codecs.
- `--selftest`: Run Phase 0 self-test with generated 60s 3-tone + 2-SRT MKV/MP4 clips on your TV.
- `--tv-ip 192.168.x.x`: Manual TV IP fallback if mDNS discovery finds no devices.
- `--port 8765`: Change the HTTP media & remote server port (default `8765`).
- `--verbose` / `-v`: Stream verbose diagnostics (`ffprobe`, `ffmpeg`, `LOAD`, Cast `MediaStatus`, and HTTP requests) to the console in addition to `logs/`.

### Terminal Controls

- `p` — Pause / resume
- `f` / `b` — Seek forward / backward 30s
- `s <seconds>` — Jump to timestamp (e.g., `s 120`)
- `a` / `A` — Cycle / pick audio track live
- `t` / `T` — Cycle / pick subtitle track live
- `[` / `]` — Shift subtitle delay `-0.5s` / `+0.5s`
- `q` — Stop playback, restore Windows sleep, and clean up temp files

---

## Architecture

The codebase is organized as an acyclic layered package under `tvcast/` with thin `cast.py` and `cast_gui.py` entrypoints:

```text
tvcast/
├── config.py              # Codec/container tables, bitrate quality presets, ISO-639 mappings
├── models.py              # MediaInfo, AudioTrack, SubtitleTrack, CompatibilityReport, SessionState
├── concurrency.py         # CancellationToken, ProcessRegistry (Popen tracking), SingleWriterExecutor
├── power.py               # SleepInhibitor (single-thread Win32 SetThreadExecutionState + suspend detector)
├── network.py             # Windows Firewall/profile checks & active LAN IP detection
├── logging_utils.py       # Thread-safe console/UI/file logger (logs/tvcast_*.log)
├── media/
│   ├── probe.py           # ffprobe inspection & external subtitle discovery
│   ├── ffmpeg.py          # Hardware H.264 encoder probing & transcode/burn-in runner
│   ├── subtitles.py       # WebVTT extraction, cleaning & live timestamp delay shifting
│   ├── audio.py           # Cancel-and-replace single-audio track builder & cache
│   └── hls.py             # On-demand segmented HLS live transcoder
├── server/
│   ├── http_server.py     # HTTP/1.1 keep-alive Flask server (Range 206, CORS, /sub, /hls)
│   └── remote.py          # Token-protected /remote & /api/remote/* mobile control Blueprint
├── cast/
│   ├── discovery.py       # mDNS discovery & host-based Chromecast reconnect factory
│   ├── tracker.py         # Thread-safe CastEventTracker (drop detection + sleep inhibitor hooks)
│   └── session.py         # PlaybackSession lifecycle (seek jumps, subtitle/audio switching)
├── cli/                   # CLI parser, non-blocking msvcrt controls & self-test runner
└── gui/                   # CastController orchestrator + CastRemoteGUI & QR popup
```

---

## Running Automated Tests

All 40 headless unit tests run without needing a physical TV:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## Windows Networking, Firewall & Power Notes

- **Network Profile:** Make sure your Wi-Fi / Hotspot network profile is set to **Private** (a **Public** profile often blocks mDNS discovery and inbound connections).
- **Windows Firewall:** On startup, `cast.py` and `cast_gui.py` check whether Windows Firewall blocks inbound TCP port `8765`. If `[FAIL]` is reported, allow the port from an Administrator PowerShell:
  ```powershell
  New-NetFirewallRule -DisplayName "Laptop-to-TV Cast (HTTP 8765)" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow -Profile Private,Public
  ```
- **Hotspots:** Some phone hotspots enable AP/client isolation (blocking device-to-device traffic). Using your Windows laptop's built-in **Mobile Hotspot** works directly with zero internet required.
- **Windows Power & Sleep:** Active casting holds `ES_SYSTEM_REQUIRED` so idle timeouts won't stop playback while allowing the laptop screen to dim/turn off. Note that manual sleep or closing the laptop lid will still suspend Windows if Power Options set *"When I close the lid"* to **Sleep**.

---

## License

Licensed under the [MIT License](LICENSE).
