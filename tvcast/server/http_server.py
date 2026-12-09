"""Flask/Werkzeug HTTP server with Byte-Range (206), CORS, WebVTT subtitles, and HLS segments."""

from __future__ import annotations

import logging
from pathlib import Path
import re
import socket
import sys
import threading
from typing import Any, Callable

from flask import Flask, Response, request
from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler

from tvcast.logging_utils import VerboseLogger, get_content_type
from tvcast.media.subtitles import SubtitleManager
from tvcast.server.remote import create_remote_blueprint


def parse_range_header(range_header: str, file_size: int) -> tuple[int, int] | None:
    """
    Parse an HTTP Range header ('bytes=start-end', 'bytes=start-', 'bytes=-suffix').
    Returns (start, end) inclusive, or None if invalid/unsatisfiable.
    """
    if file_size <= 0:
        return None
    match = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip(), re.IGNORECASE)
    if not match:
        return None
    start_str, end_str = match.groups()
    if not start_str and not end_str:
        return None

    if not start_str:
        suffix_len = int(end_str)
        if suffix_len <= 0:
            return None
        start = max(0, file_size - suffix_len)
        end = file_size - 1
        return (start, end)

    start = int(start_str)
    end = int(end_str) if end_str else file_size - 1
    if start >= file_size or start < 0:
        return None
    end = min(end, file_size - 1)
    if end < start:
        return None
    return (start, end)


class _KeepAliveWSGIRequestHandler(WSGIRequestHandler):
    """HTTP/1.1 persistent connection handler with TCP_NODELAY and socket timeout."""

    protocol_version = "HTTP/1.1"
    timeout = 30
    disable_nagle_algorithm = True


class _ExclusiveThreadedWSGIServer(ThreadedWSGIServer):
    """ThreadedWSGIServer that refuses silent Windows SO_REUSEADDR port hijacking."""

    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _find_free_port(preferred_port: int, log: VerboseLogger) -> int:
    """Return preferred_port if exclusively bindable, else next free port nearby."""
    for candidate in range(preferred_port, preferred_port + 25):
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("0.0.0.0", candidate))
            if candidate != preferred_port:
                log.info(
                    f"[WARN] Port {preferred_port} is already in use by another process. "
                    f"Using port {candidate} instead."
                )
            return candidate
        except OSError:
            continue
        finally:
            probe.close()
    raise RuntimeError(f"No free TCP ports found in range {preferred_port}..{preferred_port + 24}.")


class MediaServer:
    """Background HTTP server serving video variants (Range + CORS), WebVTT subtitles, and HLS segments."""

    def __init__(
        self,
        file_path: Path | None,
        port: int,
        log: VerboseLogger,
        subtitle_manager: SubtitleManager | None = None,
        hls_root: Path | None = None,
        bind_socket: bool = True,
        remote_get_state: Callable[[], dict[str, Any]] | None = None,
        remote_dispatch_command: Callable[[str, dict[str, Any]], None] | None = None,
        remote_token: str | None = None,
    ) -> None:
        self.file_path = file_path
        self.log = log
        self.subtitle_manager = subtitle_manager
        self.hls_root = hls_root
        self.content_type = get_content_type(file_path) if file_path is not None else "application/octet-stream"

        self._variants_lock = threading.Lock()
        self._video_variants: dict[str, Path] = {"default": file_path} if file_path is not None else {}

        self._remote_get_state = remote_get_state
        self._remote_dispatch_command = remote_dispatch_command
        self.remote_token: str | None = remote_token

        self.first_request_event = threading.Event()
        self.request_count = 0
        self.sub_request_count = 0
        self.first_sub_request_event = threading.Event()
        self.client_ips: set[str] = set()
        self._stats_lock = threading.Lock()

        self._app = self._build_app()
        self._started = False
        self._server: _ExclusiveThreadedWSGIServer | None = None
        self._thread: threading.Thread | None = None
        if bind_socket:
            self.port = _find_free_port(port, log)
            self._server = _ExclusiveThreadedWSGIServer(
                "0.0.0.0",
                self.port,
                self._app,
                handler=_KeepAliveWSGIRequestHandler,
            )
            self._thread = threading.Thread(
                target=self._server.serve_forever, name="media-http-server", daemon=True
            )
        else:
            self.port = port

    @property
    def app(self) -> Flask:
        return self._app

    def set_subtitle_manager(self, subtitle_manager: SubtitleManager | None) -> None:
        self.subtitle_manager = subtitle_manager

    def set_hls_root(self, hls_root: Path | None) -> None:
        self.hls_root = hls_root

    def reset_request_stats(self) -> None:
        with self._stats_lock:
            self.request_count = 0
            self.sub_request_count = 0
            self.first_request_event.clear()
            self.first_sub_request_event.clear()

    def register_video_variant(self, audio_key: str, path: Path) -> None:
        with self._variants_lock:
            self._video_variants[audio_key] = path
            self.file_path = path
            self.content_type = get_content_type(path)

    def _resolve_video_path(self, audio_key: str | None) -> tuple[Path | None, str]:
        with self._variants_lock:
            if audio_key and audio_key in self._video_variants:
                p = self._video_variants[audio_key]
                return p, get_content_type(p)
            return self.file_path, self.content_type

    def _build_app(self) -> Flask:
        app = Flask(__name__)
        logging.getLogger("werkzeug").setLevel(logging.ERROR)

        if self._remote_get_state is not None and self._remote_dispatch_command is not None:
            bp, tok = create_remote_blueprint(
                self._remote_get_state,
                self._remote_dispatch_command,
                token=self.remote_token,
                log=self.log,
            )
            self.remote_token = tok
            app.register_blueprint(bp)

        @app.after_request
        def add_cors_headers(resp: Response) -> Response:
            resp.headers["Access-Control-Allow-Origin"] = "*"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, HEAD, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Range, Content-Type, Origin, Accept, X-Remote-Token"
            resp.headers["Access-Control-Expose-Headers"] = "Content-Range, Content-Length, Accept-Ranges"
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            return resp

        @app.route("/video", methods=["GET", "HEAD", "OPTIONS"])
        def serve_video() -> Response:
            client_ip = request.remote_addr or "unknown"
            range_hdr = request.headers.get("Range")
            audio_key = request.args.get("a")
            target_path, target_ctype = self._resolve_video_path(audio_key)

            if request.method == "OPTIONS":
                self._record_request(client_ip, "OPTIONS", "/video", range_hdr, 204)
                return Response(status=204)

            if target_path is None or not target_path.exists():
                self._record_request(client_ip, request.method, "/video", range_hdr, 404)
                return Response("File not found", status=404)

            file_size = target_path.stat().st_size
            chunk_size = 256 * 1024

            if range_hdr:
                byte_range = parse_range_header(range_hdr, file_size)
                if byte_range is None:
                    resp = Response(status=416)
                    resp.headers["Content-Range"] = f"bytes */{file_size}"
                    resp.headers["Content-Length"] = "0"
                    resp.headers["Accept-Ranges"] = "bytes"
                    self._record_request(client_ip, request.method, "/video", range_hdr, 416)
                    return resp

                start, end = byte_range
                length = end - start + 1
                self._record_request(client_ip, request.method, "/video", range_hdr, 206)

                if request.method == "HEAD":
                    resp = Response(status=206, content_type=target_ctype)
                    resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
                    resp.headers["Content-Length"] = str(length)
                    resp.headers["Accept-Ranges"] = "bytes"
                    return resp

                def generate_range():
                    remaining = length
                    try:
                        with open(target_path, "rb") as f:
                            f.seek(start)
                            while remaining > 0:
                                data = f.read(min(chunk_size, remaining))
                                if not data:
                                    break
                                remaining -= len(data)
                                yield data
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return

                resp = Response(
                    generate_range(),
                    status=206,
                    content_type=target_ctype,
                    direct_passthrough=True,
                )
                resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
                resp.headers["Content-Length"] = str(length)
                resp.headers["Accept-Ranges"] = "bytes"
                return resp

            self._record_request(client_ip, request.method, "/video", None, 200)
            if request.method == "HEAD":
                resp = Response(status=200, content_type=target_ctype)
                resp.headers["Content-Length"] = str(file_size)
                resp.headers["Accept-Ranges"] = "bytes"
                return resp

            def generate_full():
                try:
                    with open(target_path, "rb") as f:
                        while True:
                            data = f.read(chunk_size)
                            if not data:
                                break
                            yield data
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            resp = Response(
                generate_full(),
                status=200,
                content_type=target_ctype,
                direct_passthrough=True,
            )
            resp.headers["Content-Length"] = str(file_size)
            resp.headers["Accept-Ranges"] = "bytes"
            return resp

        @app.route("/sub/<int:track_id>.vtt", methods=["GET", "HEAD", "OPTIONS"])
        def serve_subtitle(track_id: int) -> Response:
            client_ip = request.remote_addr or "unknown"
            path_label = f"/sub/{track_id}.vtt"

            if request.method == "OPTIONS":
                self._record_sub_request(client_ip, "OPTIONS", path_label, 204)
                return Response(status=204)

            if not self.subtitle_manager:
                self._record_sub_request(client_ip, request.method, path_label, 404)
                return Response("Subtitles unavailable", status=404)

            offset_ms = request.args.get("o", type=int)
            hls_offset_sec = (max(0.0, offset_ms / 1000.0) if offset_ms is not None else None)
            vtt_bytes = self.subtitle_manager.get_vtt_bytes(track_id, hls_offset_sec=hls_offset_sec)
            if vtt_bytes is None:
                self._record_sub_request(client_ip, request.method, path_label, 404, offset_ms=offset_ms)
                return Response("Subtitle track not found", status=404)

            self._record_sub_request(client_ip, request.method, path_label, 200, offset_ms=offset_ms)
            headers = {"Content-Length": str(len(vtt_bytes))}
            if request.method == "HEAD":
                return Response(status=200, content_type="text/vtt; charset=utf-8", headers=headers)
            return Response(vtt_bytes, status=200, content_type="text/vtt; charset=utf-8", headers=headers)

        @app.route("/hls/<stream_id>/<path:filename>", methods=["GET", "HEAD", "OPTIONS"])
        def serve_hls(stream_id: str, filename: str) -> Response:
            client_ip = request.remote_addr or "unknown"
            path_label = f"/hls/{stream_id}/{filename}"
            if request.method == "OPTIONS":
                self._record_request(client_ip, "OPTIONS", path_label, None, 204)
                return Response(status=204)
            if self.hls_root is None:
                self._record_request(client_ip, request.method, path_label, None, 404)
                return Response("HLS unavailable", status=404)

            root_resolved = self.hls_root.resolve()
            candidate = (root_resolved / stream_id / filename).resolve()
            if root_resolved not in candidate.parents or not candidate.is_file():
                self._record_request(client_ip, request.method, path_label, None, 404)
                return Response("HLS resource not found", status=404)

            ctype = (
                "application/x-mpegURL"
                if candidate.suffix.lower() == ".m3u8"
                else "video/mp2t"
            )
            data = candidate.read_bytes()
            self._record_request(client_ip, request.method, path_label, None, 200)
            headers = {"Content-Length": str(len(data))}
            if request.method == "HEAD":
                return Response(status=200, content_type=ctype, headers=headers)
            return Response(data, status=200, content_type=ctype, headers=headers)

        return app

    def _record_request(
        self, client_ip: str, method: str, path: str, range_hdr: str | None, status_code: int
    ) -> None:
        with self._stats_lock:
            self.request_count += 1
            self.client_ips.add(client_ip)
            self.first_request_event.set()
        self.log.debug(
            "HTTP",
            f"ip={client_ip} method={method} path={path} Range={range_hdr or '<none>'} status={status_code}",
        )

    def _record_sub_request(
        self,
        client_ip: str,
        method: str,
        path: str,
        status_code: int,
        *,
        offset_ms: int | None = None,
    ) -> None:
        with self._stats_lock:
            self.sub_request_count += 1
            self.client_ips.add(client_ip)
            self.first_sub_request_event.set()
        delay = self.subtitle_manager.get_delay() if self.subtitle_manager else 0.0
        off_str = f" offset={offset_ms / 1000.0:.1f}s" if offset_ms else ""
        self.log.debug(
            "HTTP-SUB",
            f"ip={client_ip} method={method} path={path} delay={delay:+.1f}s{off_str} status={status_code}",
        )

    def start(self) -> None:
        if self._thread is None or self._started:
            return
        self._started = True
        self._thread.start()
        self.log.debug("HTTP", f"Media server listening on 0.0.0.0:{self.port} ({self.content_type})")

    def stop(self) -> None:
        if self._server is None:
            return
        if self._started:
            try:
                self._server.shutdown()
            except Exception:
                pass
        try:
            self._server.server_close()
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3)
        self._started = False
        self.log.debug("HTTP", "Media server stopped.")
