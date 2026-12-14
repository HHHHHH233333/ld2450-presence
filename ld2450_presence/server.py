"""HTTP + SSE dashboard server for HLK-LD2450 presence monitoring."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import queue
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse

from .serial_worker import PresenceMonitorService, list_available_ports

STATIC_DIR = Path(__file__).resolve().parent / "static"


class PresenceHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        service: PresenceMonitorService,
    ) -> None:
        self.service = service
        super().__init__(server_address, PresenceRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class PresenceRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, rel_path: str) -> None:
        safe_name = rel_path.lstrip("/") or "index.html"
        target = (STATIC_DIR / safe_name).resolve()
        if STATIC_DIR.resolve() not in target.parents or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _handle_sse(self) -> None:
        service: PresenceMonitorService = self.server.service  # type: ignore[attr-defined]
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sub_q = service.subscribe()
        try:
            initial = json.dumps(service.get_state_snapshot(), ensure_ascii=False)
            self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
            self.wfile.flush()

            idle_ticks = 0
            while not service.is_stopping:
                try:
                    msg = sub_q.get(timeout=1.0)
                    if msg == "" or service.is_stopping:
                        break
                    chunk = f"data: {msg}\n\n".encode("utf-8")
                    idle_ticks = 0
                except queue.Empty:
                    idle_ticks += 1
                    if idle_ticks < 5:
                        continue
                    chunk = b": keepalive\n\n"
                    idle_ticks = 0
                self.wfile.write(chunk)
                self.wfile.flush()

            if service.is_stopping:
                self.wfile.write(b'event: shutdown\ndata: {"stopped": true}\n\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            service.unsubscribe(sub_q)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        service: PresenceMonitorService = self.server.service  # type: ignore[attr-defined]

        if path == "/api/state":
            self._send_json(service.get_state_snapshot())
        elif path == "/api/events":
            self._send_json({"events": service.get_events()})
        elif path == "/api/ports":
            self._send_json({"ports": list_available_ports()})
        elif path == "/api/stream":
            self._handle_sse()
        elif path in ("/", "/index.html", "/app.js", "/style.css"):
            self._serve_static(path)
        else:
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        service: PresenceMonitorService = self.server.service  # type: ignore[attr-defined]

        if path == "/api/radar_init":
            service.request_radar_reinit()
            self._send_json({"ok": True, "message": "已下发多目标全区域重设指令"})
            return

        if path == "/api/clutter_calibrate":
            status = service.start_clutter_calibration(duration_sec=6.0)
            self._send_json({"ok": True, "precision": status, "message": "已启动 6 秒空房底噪学习，请保持房间无人"})
            return

        if path == "/api/clutter_clear":
            status = service.clear_clutter_points()
            self._send_json({"ok": True, "precision": status, "message": "已清除静态干扰屏蔽点"})
            return

        if path == "/api/doorway_apply":
            res = service.apply_learned_doorway()
            self._send_json(res)
            return

        if path == "/api/doorway_reset":
            res = service.reset_learned_doorway()
            self._send_json(res)
            return

        if path == "/api/reset_anchors":
            res = service.reset_hold_anchors()
            self._send_json(res)
            return

        if path == "/api/remove_anchor":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                anchor_id = int(payload.get("anchor_id", -1))
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            self._send_json(service.remove_hold_anchor(anchor_id))
            return

        if path == "/api/shutdown":
            self._send_json({"ok": True, "message": "服务正在停止，串口已释放"})
            srv = self.server

            def _shutdown_async() -> None:
                time.sleep(0.1)
                service.notify_shutdown()
                time.sleep(0.15)
                service.stop()
                srv.shutdown()

            threading.Thread(target=_shutdown_async, daemon=True).start()
            return

        if path != "/api/config":
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object")
        except Exception as exc:
            self._send_json({"error": f"Invalid JSON payload: {exc}"}, status=400)
            return

        updated = service.apply_config(payload)
        self._send_json(updated)
