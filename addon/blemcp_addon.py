bl_info = {
    "name": "BLEMCP",
    "author": "blemcp",
    "version": (0, 1, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar > BLEMCP",
    "description": "Bridge for AI-driven Python execution via MCP",
    "category": "Development",
}

import base64
import contextlib
import io
import json
import os
import queue
import socket
import struct
import tempfile
import threading
import traceback

import bpy
from bpy.props import BoolProperty, IntProperty, StringProperty
from bpy.types import AddonPreferences, Operator, Panel


_server_thread: "threading.Thread | None" = None
_listen_sock: "socket.socket | None" = None
_stop = threading.Event()
_request_queue: "queue.Queue" = queue.Queue()
_globals: dict = {}
_pending: list = []
_pending_lock = threading.Lock()
_running = False


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _send_json(sock, obj):
    data = json.dumps(obj).encode("utf-8")
    sock.sendall(struct.pack(">I", len(data)) + data)


def _exec_and_capture(code: str) -> dict:
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            exec(code, _globals)
        return {
            "ok": True,
            "stdout": out.getvalue(),
            "stderr": err.getvalue(),
            "error": None,
        }
    except Exception:
        return {
            "ok": False,
            "stdout": out.getvalue(),
            "stderr": err.getvalue(),
            "error": traceback.format_exc(),
        }


def _capture_image(mode: str, width: int, height: int) -> dict:
    scene = bpy.context.scene
    if scene is None:
        return {"ok": False, "error": "no active scene"}
    render = scene.render
    saved = {
        "filepath": render.filepath,
        "file_format": render.image_settings.file_format,
        "x": render.resolution_x,
        "y": render.resolution_y,
        "pct": render.resolution_percentage,
    }
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp.close()
    try:
        render.image_settings.file_format = "PNG"
        render.resolution_x = int(width)
        render.resolution_y = int(height)
        render.resolution_percentage = 100
        render.filepath = tmp.name

        if mode == "viewport":
            screen = bpy.context.screen
            window = bpy.context.window
            if screen is None or window is None:
                return {
                    "ok": False,
                    "error": "no screen/window context (Blender running headless?)",
                }
            area = next((a for a in screen.areas if a.type == "VIEW_3D"), None)
            if area is None:
                return {"ok": False, "error": "no VIEW_3D area found"}
            region = next(
                (r for r in area.regions if r.type == "WINDOW"), None
            )
            if region is None:
                return {"ok": False, "error": "no WINDOW region in VIEW_3D area"}
            with bpy.context.temp_override(window=window, area=area, region=region):
                bpy.ops.render.opengl(write_still=True)
        elif mode == "render":
            bpy.ops.render.render(write_still=True)
        else:
            return {"ok": False, "error": f"unknown mode: {mode}"}

        with open(tmp.name, "rb") as f:
            data = f.read()
        return {
            "ok": True,
            "image_b64": base64.b64encode(data).decode("ascii"),
            "mime": "image/png",
            "width": int(width),
            "height": int(height),
        }
    except Exception:
        return {"ok": False, "error": traceback.format_exc()}
    finally:
        render.filepath = saved["filepath"]
        render.image_settings.file_format = saved["file_format"]
        render.resolution_x = saved["x"]
        render.resolution_y = saved["y"]
        render.resolution_percentage = saved["pct"]
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


def _drain_queue():
    if not _running:
        return None
    while True:
        try:
            job, event, holder = _request_queue.get_nowait()
        except queue.Empty:
            break
        try:
            kind = job.get("kind")
            if kind == "exec":
                holder["result"] = _exec_and_capture(job["code"])
            elif kind == "screenshot":
                holder["result"] = _capture_image(
                    job.get("mode", "viewport"),
                    job.get("width", 1024),
                    job.get("height", 1024),
                )
            else:
                holder["result"] = {"ok": False, "error": f"unknown kind: {kind}"}
        except Exception:
            holder["result"] = {"ok": False, "error": traceback.format_exc()}
        finally:
            event.set()
    return 0.05


def _handle_client(conn):
    try:
        length_buf = _recv_exact(conn, 4)
        if length_buf is None:
            return
        (length,) = struct.unpack(">I", length_buf)
        body = _recv_exact(conn, length)
        if body is None:
            return
        try:
            req = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as e:
            _send_json(conn, {"ok": False, "error": f"json decode error: {e}"})
            return

        action = req.get("action")
        if action == "ping":
            _send_json(conn, {"ok": True, "pong": True})
            return

        if action == "exec":
            job = {"kind": "exec", "code": req.get("code", "")}
        elif action == "screenshot":
            job = {
                "kind": "screenshot",
                "mode": req.get("mode", "viewport"),
                "width": req.get("width", 1024),
                "height": req.get("height", 1024),
            }
        else:
            _send_json(conn, {"ok": False, "error": f"unknown action: {action}"})
            return

        event = threading.Event()
        holder: dict = {}
        with _pending_lock:
            _pending.append((event, holder))
        try:
            _request_queue.put((job, event, holder))
            if not event.wait(timeout=300):
                _send_json(
                    conn,
                    {"ok": False, "error": "timeout waiting for main thread"},
                )
                return
            _send_json(
                conn,
                holder.get("result", {"ok": False, "error": "no result"}),
            )
        finally:
            with _pending_lock:
                try:
                    _pending.remove((event, holder))
                except ValueError:
                    pass
    except Exception:
        try:
            _send_json(conn, {"ok": False, "error": traceback.format_exc()})
        except OSError:
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _server_loop(host: str, port: int):
    global _listen_sock
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        sock.listen(8)
        sock.settimeout(0.5)
    except OSError as e:
        print(f"[BLEMCP] failed to bind {host}:{port}: {e}")
        sock.close()
        return
    _listen_sock = sock
    print(f"[BLEMCP] listening on {host}:{port}")
    while not _stop.is_set():
        try:
            conn, _addr = sock.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        t = threading.Thread(target=_handle_client, args=(conn,), daemon=True)
        t.start()
    try:
        sock.close()
    except OSError:
        pass
    _listen_sock = None
    print("[BLEMCP] server stopped")


def _start(host: str, port: int):
    global _server_thread, _running
    if _running:
        return
    _stop.clear()
    _running = True
    _globals.setdefault("bpy", bpy)
    _globals.setdefault("__name__", "blemcp")
    _server_thread = threading.Thread(
        target=_server_loop, args=(host, port), daemon=True
    )
    _server_thread.start()
    if not bpy.app.timers.is_registered(_drain_queue):
        bpy.app.timers.register(_drain_queue, persistent=False)


def _stop_server():
    global _server_thread, _running
    if not _running:
        return
    _stop.set()
    with _pending_lock:
        for event, holder in _pending:
            holder.setdefault(
                "result", {"ok": False, "error": "server stopping"}
            )
            event.set()
        _pending.clear()
    if _server_thread is not None:
        _server_thread.join(timeout=2.0)
    _server_thread = None
    _running = False
    if bpy.app.timers.is_registered(_drain_queue):
        try:
            bpy.app.timers.unregister(_drain_queue)
        except ValueError:
            pass


class BLEMCP_OT_start(Operator):
    bl_idname = "blemcp.start"
    bl_label = "Start BLEMCP server"

    def execute(self, context):
        prefs = context.preferences.addons[__name__].preferences
        _start(prefs.host, prefs.port)
        return {"FINISHED"}


class BLEMCP_OT_stop(Operator):
    bl_idname = "blemcp.stop"
    bl_label = "Stop BLEMCP server"

    def execute(self, context):
        _stop_server()
        return {"FINISHED"}


class BLEMCPAddonPreferences(AddonPreferences):
    bl_idname = __name__
    host: StringProperty(name="Host", default="127.0.0.1")  # type: ignore[valid-type]
    port: IntProperty(name="Port", default=9876, min=1, max=65535)  # type: ignore[valid-type]
    auto_start: BoolProperty(name="Auto-start on enable", default=False)  # type: ignore[valid-type]

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "host")
        layout.prop(self, "port")
        layout.prop(self, "auto_start")


class BLEMCP_PT_panel(Panel):
    bl_label = "BLEMCP"
    bl_idname = "BLEMCP_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "BLEMCP"

    def draw(self, context):
        layout = self.layout
        prefs = context.preferences.addons[__name__].preferences
        layout.label(text=f"{prefs.host}:{prefs.port}")
        layout.label(text="Running" if _running else "Stopped")
        row = layout.row(align=True)
        row.operator("blemcp.start", text="Start")
        row.operator("blemcp.stop", text="Stop")


classes = (
    BLEMCP_OT_start,
    BLEMCP_OT_stop,
    BLEMCPAddonPreferences,
    BLEMCP_PT_panel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    prefs = bpy.context.preferences.addons[__name__].preferences
    if prefs.auto_start:
        _start(prefs.host, prefs.port)


def unregister():
    _stop_server()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
