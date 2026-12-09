"""Offline mobile web remote Flask Blueprint protected by a per-session secret token."""

from __future__ import annotations

import secrets
from typing import Any, Callable

from flask import Blueprint, Response, jsonify, request

from tvcast.logging_utils import VerboseLogger
from tvcast.media.probe import format_audio_entry, format_sub_entry

ALLOWED_REMOTE_ACTIONS = frozenset(
    {"toggle", "seek", "volume", "mute", "audio", "subtitle", "subtitle-delay", "stop"}
)

REMOTE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>TV Cast Remote</title>
<style>
  :root { color-scheme: dark; --bg:#0d0d0f; --card:#18181c; --fg:#f4f4f6; --muted:#9a9aa6; --accent:#ffffff; --border:#2a2a32; }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  body { margin:0; padding:16px; background:var(--bg); color:var(--fg); font-family:system-ui,-apple-system,sans-serif; max-width:460px; margin-inline:auto; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:14px; margin-bottom:12px; }
  .title { font-size:15px; font-weight:600; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .meta { font-size:12px; color:var(--muted); margin-top:4px; display:flex; justify-content:space-between; }
  .row { display:flex; gap:8px; align-items:center; justify-content:space-between; margin-top:10px; }
  button { flex:1; background:#23232a; color:var(--fg); border:1px solid var(--border); border-radius:10px; padding:13px 8px; font-size:14px; font-weight:600; cursor:pointer; }
  button.primary { background:var(--accent); color:#000; border-color:var(--accent); }
  button.danger { color:#ff6b6b; border-color:#442228; }
  button:active { opacity:0.75; }
  button:disabled, select:disabled, input:disabled { opacity:0.45; cursor:not-allowed; }
  input[type=range] { width:100%; accent-color:#ffffff; margin:10px 0 4px; }
  select { width:100%; background:#23232a; color:var(--fg); border:1px solid var(--border); border-radius:8px; padding:10px; font-size:14px; margin-top:6px; }
  label { font-size:12px; color:var(--muted); display:block; margin-top:10px; }
</style>
</head>
<body>
  <div class="card">
    <div class="title" id="title">Connecting...</div>
    <div class="meta"><span id="state">IDLE</span><span id="time">0:00 / 0:00</span></div>
    <input type="range" id="seek" min="0" max="100" value="0" step="1">
    <div class="row">
      <button onclick="cmd('seek',{delta:-30})">-30s</button>
      <button onclick="cmd('seek',{delta:-10})">-10s</button>
      <button class="primary" id="playBtn" onclick="cmd('toggle',{})">Play</button>
      <button onclick="cmd('seek',{delta:10})">+10s</button>
      <button onclick="cmd('seek',{delta:30})">+30s</button>
    </div>
  </div>

  <div class="card">
    <label>Volume (<span id="volVal">0%</span>)</label>
    <div class="row">
      <button style="flex:0 0 72px" id="muteBtn" onclick="cmd('mute',{})">Mute</button>
      <input type="range" id="vol" min="0" max="100" value="50">
    </div>

    <label for="audioSel">Audio Track</label>
    <select id="audioSel" onchange="cmd('audio',{track_id:Number(this.value)})"></select>

    <label for="subSel">Subtitles</label>
    <select id="subSel" onchange="cmd('subtitle',{track_id:this.value==='off'?null:Number(this.value)})"></select>

    <label>Subtitle Delay (<span id="delayVal">0.0s</span>)</label>
    <div class="row">
      <button onclick="cmd('subtitle-delay',{delta:-0.5})">-0.5s</button>
      <button onclick="cmd('subtitle-delay',{reset:true})">Reset</button>
      <button onclick="cmd('subtitle-delay',{delta:0.5})">+0.5s</button>
    </div>
  </div>

  <div class="row">
    <button class="danger" onclick="cmd('stop',{})">Stop Casting</button>
  </div>

<script>
const token = new URLSearchParams(location.search).get('token') || '';
let draggingSeek = false;
let draggingVol = false;

const seekEl = document.getElementById('seek');
const volEl = document.getElementById('vol');
const timeEl = document.getElementById('time');
const volValEl = document.getElementById('volVal');

seekEl.addEventListener('pointerdown', () => { draggingSeek = true; });
seekEl.addEventListener('pointercancel', () => { draggingSeek = false; });
seekEl.addEventListener('input', () => {
  if (draggingSeek) {
    const dur = Number(seekEl.max) || 0;
    timeEl.textContent = `${fmt(Number(seekEl.value))} / ${fmt(dur)}`;
  }
});
seekEl.addEventListener('change', () => {
  draggingSeek = false;
  cmd('seek', {position: Number(seekEl.value)});
});

volEl.addEventListener('pointerdown', () => { draggingVol = true; });
volEl.addEventListener('pointercancel', () => { draggingVol = false; });
volEl.addEventListener('input', () => {
  if (draggingVol) volValEl.textContent = `${Math.round(Number(volEl.value))}%`;
});
volEl.addEventListener('change', () => {
  draggingVol = false;
  cmd('volume', {level: Number(volEl.value) / 100});
});

function fmt(sec) {
  if (!isFinite(sec) || sec < 0) return '0:00';
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = Math.floor(sec % 60);
  return h > 0 ? `${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}` : `${m}:${String(s).padStart(2,'0')}`;
}

function syncSelect(el, items, activeId, includeOff) {
  const sig = JSON.stringify(items) + ':' + String(includeOff);
  if (el.dataset.sig !== sig) {
    el.dataset.sig = sig;
    el.innerHTML = '';
    if (includeOff) {
      const o = document.createElement('option');
      o.value = 'off';
      o.textContent = 'Off';
      el.appendChild(o);
    }
    for (const it of items) {
      const o = document.createElement('option');
      o.value = String(it.id);
      o.textContent = it.label;
      el.appendChild(o);
    }
  }
  el.disabled = !includeOff && items.length === 0;
  el.value = activeId == null ? 'off' : String(activeId);
}

function render(s) {
  document.getElementById('title').textContent = s.title || 'Nothing Playing';
  const st = s.state || 'IDLE';
  document.getElementById('state').textContent = s.tier ? `${st} · ${s.tier}` : st;
  if (!draggingSeek) {
    timeEl.textContent = `${fmt(s.position)} / ${fmt(s.duration)}`;
  }
  document.getElementById('playBtn').textContent = st === 'PLAYING' ? 'Pause' : 'Play';
  document.getElementById('muteBtn').textContent = s.muted ? 'Unmute' : 'Mute';
  const delay = Number(s.subtitle_delay || 0);
  document.getElementById('delayVal').textContent = `${delay >= 0 ? '+' : ''}${delay.toFixed(1)}s`;
  if (!draggingSeek) {
    if (s.duration > 0) {
      seekEl.disabled = false;
      seekEl.max = Math.floor(s.duration);
      seekEl.value = Math.floor(s.position || 0);
    } else {
      seekEl.disabled = true;
      seekEl.value = 0;
    }
  }
  if (!draggingVol && typeof s.volume === 'number') {
    const pct = Math.round(s.volume * 100);
    volEl.value = pct;
    volValEl.textContent = `${pct}%`;
  }
  syncSelect(document.getElementById('audioSel'), s.audio_tracks || [], s.active_audio_id, false);
  syncSelect(document.getElementById('subSel'), s.subtitle_tracks || [], s.active_subtitle_id, true);
}

async function poll() {
  try {
    const r = await fetch('/api/remote/state', { headers: { 'X-Remote-Token': token } });
    if (r.ok) render(await r.json());
    else if (r.status === 401) document.getElementById('state').textContent = 'UNAUTHORIZED';
  } catch (_) {}
}

async function cmd(action, payload) {
  try {
    const r = await fetch(`/api/remote/${action}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Remote-Token': token },
      body: JSON.stringify(payload || {})
    });
    if (r.ok) render(await r.json());
  } catch (_) {}
}

poll();
setInterval(poll, 1500);
</script>
</body>
</html>
"""


def create_remote_blueprint(
    get_state: Callable[[], dict[str, Any]],
    dispatch_command: Callable[[str, dict[str, Any]], None],
    token: str | None = None,
    log: VerboseLogger | None = None,
) -> tuple[Blueprint, str]:
    """Create a Flask Blueprint serving the offline mobile remote UI and JSON control API."""
    auth_token = token or secrets.token_urlsafe(6)
    bp = Blueprint("remote", __name__)
    seen_clients: set[str] = set()

    def _authorized() -> bool:
        provided = request.headers.get("X-Remote-Token") or request.args.get("token")
        ok = bool(provided and secrets.compare_digest(provided, auth_token))
        if not ok and log is not None:
            reason = "missing token" if not provided else "invalid token"
            log.debug(
                "REMOTE",
                f"ip={request.remote_addr or 'unknown'} {request.method} {request.path} -> 401 ({reason})",
            )
        return ok

    @bp.get("/remote")
    def remote_page() -> Response:
        if not _authorized():
            return Response("Unauthorized", status=401, content_type="text/plain; charset=utf-8")
        client_ip = request.remote_addr or "unknown"
        if log is not None:
            if client_ip not in seen_clients:
                seen_clients.add(client_ip)
                log.info(f"Phone Remote opened from {client_ip}.")
            log.debug("REMOTE", f"ip={client_ip} GET /remote -> 200")
        return Response(REMOTE_HTML, status=200, content_type="text/html; charset=utf-8")

    @bp.get("/api/remote/state")
    def remote_state() -> tuple[Response, int] | Response:
        if not _authorized():
            return jsonify({"error": "unauthorized"}), 401
        return jsonify(get_state())

    @bp.post("/api/remote/<action>")
    def remote_action(action: str) -> tuple[Response, int] | Response:
        if not _authorized():
            return jsonify({"error": "unauthorized"}), 401
        client_ip = request.remote_addr or "unknown"
        if action not in ALLOWED_REMOTE_ACTIONS:
            if log is not None:
                log.debug("REMOTE", f"ip={client_ip} POST /api/remote/{action} -> 400 (unknown action)")
            return jsonify({"error": "unknown action"}), 400
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            if log is not None:
                log.debug("REMOTE", f"ip={client_ip} POST /api/remote/{action} -> 400 (invalid payload)")
            return jsonify({"error": "invalid payload"}), 400
        if log is not None:
            log.debug("REMOTE", f"ip={client_ip} POST /api/remote/{action} payload={payload}")
        try:
            dispatch_command(action, payload)
        except ValueError as err:
            if log is not None:
                log.debug("REMOTE", f"ip={client_ip} POST /api/remote/{action} -> 400 ({err})")
            return jsonify({"error": str(err)}), 400
        except Exception as err:
            if log is not None:
                log.info(f"[Remote Error] {action}: {err}")
                log.debug("REMOTE-ERR", f"ip={client_ip} {action}: {err!r}")
            return jsonify({"error": "internal remote error"}), 500
        return jsonify(get_state())

    return bp, auth_token


def build_remote_state_from_session(
    *,
    session: Any,
    media_info: Any,
    cast_obj: Any,
    fallback_state: str,
    pending_seek_target: float | None = None,
    last_known_pos: float = 0.0,
    cached_volume: float = 0.5,
    cached_muted: bool = False,
) -> tuple[dict[str, Any], float, bool]:
    """Build JSON state payload for /api/remote/state cleanly for both GUI and CLI."""
    if session is not None:
        raw_pos, dur, raw_state = session.get_position_duration_state()
        if pending_seek_target is not None:
            pos = float(pending_seek_target)
            state_str = "SEEKING"
        else:
            pos = float(raw_pos)
            state_str = raw_state
        title = session.video_title or "Stream"
        tier = session.stream_mode.upper()
        active_audio_id = session.active_audio.audio_ordinal if session.active_audio else None
        active_sub_id = (
            None
            if session.burned_subs
            else (session.active_sub.track_id if session.active_sub else session.confirmed_sub_id)
        )
        sub_delay = session.sub_manager.get_delay() if session.sub_manager else 0.0
    else:
        pos = float(last_known_pos) if fallback_state == "DROPPED" else 0.0
        dur = media_info.duration if media_info is not None else None
        state_str = fallback_state
        title = (media_info.source_url or media_info.path.stem) if media_info is not None else "Nothing Playing"
        tier = ""
        active_audio_id = None
        active_sub_id = None
        sub_delay = 0.0

    audio_tracks = (
        [{"id": a.audio_ordinal, "label": format_audio_entry(a)} for a in media_info.audio_tracks]
        if media_info is not None
        else []
    )
    subtitle_tracks = (
        [
            {"id": s.track_id, "label": format_sub_entry(s)}
            for s in media_info.subtitle_tracks
            if s.is_convertible
        ]
        if (media_info is not None and not media_info.is_remote)
        else []
    )

    cast_status = getattr(cast_obj, "status", None) if cast_obj is not None else None
    raw_vol = getattr(cast_status, "volume_level", None)
    raw_muted = getattr(cast_status, "volume_muted", None)
    vol = max(0.0, min(1.0, float(raw_vol))) if raw_vol is not None else cached_volume
    muted = bool(raw_muted) if raw_muted is not None else cached_muted

    payload = {
        "title": title,
        "state": state_str,
        "tier": tier,
        "position": pos,
        "duration": float(dur) if (dur is not None and dur > 0) else 0.0,
        "volume": vol,
        "muted": muted,
        "subtitle_delay": float(sub_delay),
        "audio_tracks": audio_tracks,
        "active_audio_id": active_audio_id,
        "subtitle_tracks": subtitle_tracks,
        "active_subtitle_id": active_sub_id,
    }
    return payload, vol, muted
