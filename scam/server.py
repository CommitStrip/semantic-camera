"""server.py —— 工作台 HTTP 服务：处理器、静态资源、SSE 与服务生命周期。"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sys
import time
import uuid
from urllib.parse import parse_qs

from .server_routes import handle_get, handle_post
from .server_state import (
    CAMERA_ID_RE,
    CAPABILITY_STATES,
    ISSUE_ACTIONS,
    RUNTIME_STATES,
    CameraRuntimeRegistry,
    WorkbenchDbUnavailable,
    WorkbenchState,
    _decode_notify_cursor,
    _encode_notify_cursor,
    _public_health_payload,
    _recording_ref_view,
    issue,
)

__all__ = [
    "CAMERA_ID_RE",
    "CAPABILITY_STATES",
    "ISSUE_ACTIONS",
    "RUNTIME_STATES",
    "CameraRuntimeRegistry",
    "WorkbenchDbUnavailable",
    "WorkbenchHandler",
    "WorkbenchServer",
    "WorkbenchState",
    "_decode_notify_cursor",
    "_encode_notify_cursor",
    "_public_health_payload",
    "_recording_ref_view",
    "issue",
]

_INDEX_HTML_FALLBACK = r'''<!DOCTYPE html><html lang="zh-CN"><head>
<meta charset="utf-8"><title>语义摄像头 · 工作台</title></head>
<body><p>界面文件缺失，请重新安装。</p></body></html>'''


def _load_index_html():
    try:
        from . import ui_assets
        return ui_assets.index_html()
    except Exception:  # noqa: BLE001
        return None


class WorkbenchHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _session(self):
        from .access import resolve
        cfg = getattr(self.server.state, "access", None) or {}
        return resolve(cfg, self.headers)

    def _audit(self, session, action, target, result, detail=None):
        try:
            from .audit import record_path
            db = getattr(self.server.state, "convergence_db", None)
            record_path(
                db, actor=(session.get("actor") or "anonymous"),
                role=(session.get("role") or "none"),
                action=action, target=target, result=result, detail=detail)
        except Exception:  # noqa: BLE001
            pass

    def _authorize(self, capability, action, target=None):
        from .access import allowed
        session = self._session()
        ok = allowed(session, capability)
        self._audit(session, action, target, "ok" if ok else "denied",
                    detail=session.get("reason"))
        if not ok:
            self._json({"error": "forbidden", "capability": capability,
                        "reason": session.get("reason")}, 403)
        return session, ok

    def _serve_index(self):
        loaded = _load_index_html()
        body = (loaded or _INDEX_HTML_FALLBACK).encode("utf-8")
        self.send_response(200 if loaded else 500)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, relative):
        from . import ui_assets
        content, full = ui_assets.read_bytes(relative)
        if content is None:
            self._json({"error": "asset not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ui_assets.mime_for(full))
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def _serve_ui_static_or_index(self, path):
        from . import ui_assets
        relative = ui_assets.static_path(path)
        if not relative:
            self._json({"error": "asset not found"}, 404)
            return
        if relative in ("", "index.html", "/"):
            self._serve_index()
            return
        self._serve_static(relative)

    def _send_bytes(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _jpeg(self, body):
        self._send_bytes(body, "image/jpeg")

    def _video(self, body):
        self._send_bytes(body, "video/mp4")

    def _png(self, body):
        self._send_bytes(body, "image/png")

    def _video_file(self, full_path, chunk=1 << 16):
        try:
            handle = open(full_path, "rb")
        except OSError:
            self._json({"error": "recording unavailable"}, 404)
            return
        with handle:
            size = os.fstat(handle.fileno()).st_size
            start, end, status = 0, size - 1, 200
            header = self.headers.get("Range") if self.headers else None
            if header:
                match = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
                if match is None or (not match.group(1) and not match.group(2)):
                    return self._range_unsatisfiable(size)
                if match.group(1):
                    start = int(match.group(1))
                    if match.group(2):
                        end = min(int(match.group(2)), size - 1)
                else:
                    start = max(0, size - int(match.group(2)))
                if start >= size or start > end:
                    return self._range_unsatisfiable(size)
                status = 206
            length = end - start + 1 if size else 0
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            handle.seek(start)
            remaining = length
            try:
                while remaining > 0:
                    block = handle.read(min(chunk, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _range_unsatisfiable(self, size):
        self.send_response(416)
        self.send_header("Content-Range", f"bytes */{size}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _stream_last_id(self):
        header = None
        try:
            header = self.headers.get("Last-Event-ID") if self.headers else None
        except Exception:  # noqa: BLE001
            header = None
        if not header:
            query = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            header = (query.get("last_event_id") or [None])[0]
        return header

    def _serve_stream(self):
        bus = getattr(self.server, "bus", None)
        if bus is None:
            self._json({"error": "stream unavailable"}, 503)
            return
        last_id = self._stream_last_id()
        subscriber = bus.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(b"retry: 5000\n")
            self._write_stream({"type": "hello", "t": time.time(),
                                "last_id": bus.last_seq(),
                                "boot_id": getattr(self.server, "boot_id", None)})
            for missed in bus.replay_since(last_id) if last_id else []:
                if not self._write_stream(missed):
                    return
            last_beat = time.time()
            while True:
                try:
                    payload = subscriber.get(timeout=1.0)
                except Exception:  # noqa: BLE001
                    payload = None
                if payload is not None:
                    if not self._write_stream(payload):
                        break
                    last_beat = time.time()
                elif not self._stream_alive():
                    break
                elif time.time() - last_beat >= 15.0:
                    if not self._write_stream({"type": "ping", "t": time.time()}):
                        break
                    last_beat = time.time()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            bus.unsubscribe(subscriber)

    def _serve_video_stream(self, camera_id, *, width=640, fps=10,
                            max_frames=None, framed=False):
        """MJPEG 实时视频流：直接复用 WorkbenchState JPEG 缓存推帧。"""
        state = self.server.state
        st, first = state.read_frame(camera_id, max_width=width, quality=80)
        if st == "unknown":
            self._json({"error": "camera not found", "state": st}, 404)
            return
        if st in ("offline", "empty"):
            self._json({"error": "frame unavailable", "state": st}, 503)
            return
        if st == "encode_failed" or first is None:
            self._json({"error": "frame encode failed", "state": st}, 500)
            return

        # 帧率跟随视频源，**不设上限**：源是多少帧就推多少帧。
        # 上限只会让高帧率监控流被无谓地砍到某个数字，而真正的节流在
        # 源侧（_pace 按摄像头协商帧率走），这里再截一刀纯属自找麻烦。
        fps_target = max(1, int(fps or 30))
        interval = 1.0 / float(fps_target)
        runtime = getattr(state, "runtime", None)
        stop_evt = getattr(runtime, "stop_event", None)

        self.send_response(200)
        self.send_header("Content-Type",
                         "application/octet-stream" if framed else
                         "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        sent_count = 0
        content = first
        try:
            while True:
                # 按时间节拍推帧，**不因内容相同而跳过**。
                # 旧逻辑只在 JPEG 字节变化时写，源头帧率一低（检测抢 CPU）
                # 就长时间无输出；Chromium 会保留上一帧看着像"帧率低"，
                # WebView2 的 MJPEG 解码器则直接饿死、界面转圈。
                # 预览就该跟源同帧率，重复帧也要按时推。
                if content is not None:
                    if framed:
                        self.wfile.write(len(content).to_bytes(4, "big") + content)
                    else:
                        header = (
                            f"--frame\r\nContent-Type: image/jpeg\r\n"
                            f"Content-Length: {len(content)}\r\n\r\n"
                        ).encode("ascii")
                        self.wfile.write(header + content + b"\r\n")
                    self.wfile.flush()
                    sent_count += 1
                    if max_frames is not None and sent_count >= int(max_frames):
                        break
                if stop_evt is not None:
                    if stop_evt.wait(interval):
                        break
                else:
                    time.sleep(interval)
                if getattr(self.server, "_BaseServer__shutdown_request", False):
                    break
                st, content = state.read_frame(
                    camera_id, max_width=width, quality=80)
                if st != "available" or content is None:
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _stream_alive(self):
        try:
            import socket
            self.connection.setblocking(False)
            try:
                data = self.connection.recv(1, socket.MSG_PEEK)
            finally:
                self.connection.setblocking(True)
            return data != b""
        except (BlockingIOError, InterruptedError):
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _write_stream(self, payload, seq=None):
        try:
            seq_value = seq if seq is not None else (payload or {}).get("seq")
            prefix = f"id: {seq_value}\n" if isinstance(seq_value, int) and seq_value > 0 else ""
            data = json.dumps(payload, ensure_ascii=False)
            self.wfile.write((prefix + "data: " + data + "\n\n").encode("utf-8"))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _venue_for_models(self):
        path = getattr(self.server.state, "config_path", None)
        if not path or not os.path.isfile(str(path)):
            return {}
        try:
            with open(path, encoding="utf-8-sig") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return {}

    def _config_view(self):
        path = getattr(self.server.state, "config_path", None)
        if not path or not os.path.isfile(path):
            return self._json({"ok": False, "reason": "配置不可用"})
        try:
            with open(path, encoding="utf-8-sig") as handle:
                venue = json.load(handle)
        except (OSError, ValueError):
            return self._json({"ok": False, "reason": "配置读取失败"})
        from .l3_availability import local_understanding_availability
        from .win11_setup import l3_view
        available, reason = local_understanding_availability()
        self._json({"ok": True, "l3": l3_view(venue),
                    "local_understanding": {"available": available, "reason": reason}})

    def _save_config(self, body):
        path = getattr(self.server.state, "config_path", None)
        if not path or not os.path.isfile(path):
            return self._json({"ok": False, "reason": "配置不可用"}, 400)
        if not isinstance(body, dict):
            return self._json({"ok": False, "reason": "请求必须是对象"}, 400)
        patch = body.get("l3") if "l3" in body else body
        try:
            with open(path, encoding="utf-8-sig") as handle:
                venue = json.load(handle)
            cameras = [c for c in (venue.get("cameras") or []) if c.get("enabled", True)]
            camera_id = cameras[0].get("id") if cameras else None
            from .win11_setup import SetupRejected, apply_l3_update, write_config_atomic
            updated = apply_l3_update(venue, patch, camera_id=camera_id)
            write_config_atomic(path, updated, overwrite=True)
        except SetupRejected as exc:
            return self._json({"ok": False, "reason": str(exc)}, 400)
        except Exception:  # noqa: BLE001
            return self._json({"ok": False, "reason": "保存失败，请重试"}, 400)
        hot_keys = {"onset_frames", "policy"}
        runtime = getattr(self.server.state, "runtime", None)
        apply_fn = getattr(runtime, "apply_runtime_settings", None)
        is_hot = isinstance(patch, dict) and patch and (
            set(patch).issubset(hot_keys) or patch.get("enabled") is False
        )
        if is_hot and callable(apply_fn):
            try:
                l3_out = updated.get("l3") or {}
                apply_fn(
                    onset_frame_limit=(l3_out.get("onset_frames")
                                       if "onset_frames" in patch else None),
                    policy=(l3_out.get("policy") if "policy" in patch else None),
                    understanding_enabled=(
                        False if patch.get("enabled") is False else None))
                return self._json({"ok": True, "restart_required": False,
                                   "applied_live": True})
            except Exception:  # noqa: BLE001
                pass
        self._json({"ok": True, "restart_required": True})

    def do_GET(self):
        handle_get(self)

    def do_POST(self):
        handle_post(self)


class WorkbenchServer(ThreadingHTTPServer):
    """工作台 HTTP 服务（默认只绑定本机回环）。"""

    allow_reuse_address = False

    def server_bind(self):
        import socket
        import socketserver
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def __init__(self, state, host="127.0.0.1", port=8600,
                 habituation=None, bus=None):
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise OSError(f"工作台只允许绑定回环地址（收到 {host!r}）")
        self.state = state
        self.boot_id = uuid.uuid4().hex
        if bus is None:
            try:
                from .convergence_bus import ConvergenceBus
                bus = ConvergenceBus()
            except Exception:  # noqa: BLE001
                bus = None
        self.bus = bus
        if habituation is None:
            try:
                from .p4_habituation import HabituationCache
                habituation = HabituationCache()
            except Exception:  # noqa: BLE001
                habituation = None
        self.habituation = habituation
        super().__init__((host, port), WorkbenchHandler)
        self.daemon_threads = True
