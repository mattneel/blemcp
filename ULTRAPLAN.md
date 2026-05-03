# BLEMCP — Blender MCP bridge

## Context

The repo is empty (only an initial commit). The goal is to build a small system that lets an AI client (Claude Desktop, Claude Code, etc.) drive Blender by executing arbitrary Python in a running Blender session via the Model Context Protocol, and read back image output so the AI can see the scene it produced.

Two components are needed because Blender embeds its own Python interpreter and `bpy` calls must run on Blender's main thread, while MCP runs as a separate process speaking stdio JSON-RPC to the AI client. We bridge them with a localhost TCP socket.

## Architecture

```mermaid
flowchart LR
  AI["AI client (Claude)"] -->|MCP stdio JSON-RPC| MS["blemcp MCP server\n(separate Python process)"]
  MS -->|TCP 127.0.0.1:9876\nlength-prefixed JSON| AS["Add-on socket thread\n(inside Blender)"]
  AS -->|put on queue| Q[(request queue)]
  T["bpy.app.timers callback\n(main thread)"] -->|drain| Q
  T -->|exec code, capture stdout/err| R[result dict]
  R --> AS
  AS -->|JSON reply| MS
  MS -->|tool result| AI
```

The MCP server is stateless and reconnects per request. The add-on owns the socket listener and the per-session globals dict so that variables persist across `run_python` calls within one Blender session.

## Files to create

```
blemcp/
├── pyproject.toml
├── README.md
├── src/blemcp/
│   ├── __init__.py
│   ├── __main__.py
│   ├── server.py        # FastMCP server, exposes run_python tool
│   └── client.py        # TCP client: send_request(code, host, port, timeout)
└── addon/
    └── blemcp_addon.py  # single-file Blender add-on
```

## Implementation

### `addon/blemcp_addon.py` (single-file Blender add-on)

- Top-level `bl_info` dict (name "BLEMCP", category "Development", blender `(4, 0, 0)`).
- Module globals:
  - `_server_thread: threading.Thread | None`
  - `_listen_sock: socket.socket | None`
  - `_stop = threading.Event()`
  - `_request_queue: queue.Queue` — items are `(job: dict, response_event, response_holder)` where `job["kind"]` is `"exec"` or `"screenshot"`.
  - `_globals: dict` — persistent exec namespace, seeded with `{"bpy": bpy, "__name__": "blemcp"}`.
- `_server_loop(host, port)`:
  - Creates socket with `SO_REUSEADDR`, binds, listens. Sets `settimeout(0.5)` so the loop can poll `_stop`.
  - On `accept()`, spawns daemon thread `_handle_client(conn)`.
  - On exit, closes the listen socket.
- `_handle_client(conn)`:
  - Reads a 4-byte big-endian length, then that many bytes of UTF-8 JSON.
  - Supported actions:
    - `{"action": "ping"}` — responds immediately with `{"ok": true, "pong": true}` (no main-thread hop).
    - `{"action": "exec", "code": "..."}` — runs Python in the persistent globals.
    - `{"action": "screenshot", "mode": "viewport"|"render", "width": int, "height": int}` — captures an image.
  - For `exec` and `screenshot`: creates a `threading.Event` and holder dict, enqueues `(job, event, holder)`, waits `event.wait(timeout=300)`.
  - Writes the holder dict back as length-prefixed JSON. Closes connection.
- `_drain_queue()` — registered via `bpy.app.timers.register(_drain_queue, persistent=True)`:
  - Pops items non-blocking; dispatches on `job["kind"]` to `_exec_and_capture` or `_capture_image`, stores result in holder, sets event.
  - Returns `0.05` to re-fire every 50 ms while the server is running; returns `None` to stop.
- `_exec_and_capture(code)`:
  - Builds two `io.StringIO` and uses `contextlib.redirect_stdout/redirect_stderr`.
  - `compile(code, "<blemcp>", "exec")` then `exec(compiled, _globals)`.
  - On exception, captures `traceback.format_exc()`.
  - Returns `{"ok": bool, "stdout": str, "stderr": str, "error": str | None}`.
- `_capture_image(mode, width, height)`:
  - Writes to a `tempfile.NamedTemporaryFile(suffix=".png", delete=False)`; always `os.unlink` in `finally`.
  - Saves and restores `scene.render.filepath`, `image_settings.file_format`, `resolution_x/y`, `resolution_percentage`.
  - Sets format to PNG, resolution to requested width/height (defaults 1024x1024), percentage 100.
  - `mode="viewport"`: finds the first `area.type == 'VIEW_3D'` in `bpy.context.screen.areas`. Returns an error result if none. Calls `bpy.ops.render.opengl(write_still=True)` inside `bpy.context.temp_override(area=area)` (Blender 3.2+) so OpenGL render uses that viewport's camera.
  - `mode="render"`: calls `bpy.ops.render.render(write_still=True)` (uses scene's active camera and engine).
  - Reads the PNG bytes, base64-encodes, returns `{"ok": True, "image_b64": str, "mime": "image/png", "width": w, "height": h}`. On exception, returns `{"ok": False, "error": traceback.format_exc()}`.
- Operators:
  - `BLEMCP_OT_start` — starts thread + registers timer if not running. Reads host/port from add-on preferences.
  - `BLEMCP_OT_stop` — sets `_stop`, joins thread, unregisters timer.
- `BLEMCPAddonPreferences(AddonPreferences)` with `host: StringProperty(default="127.0.0.1")`, `port: IntProperty(default=9876)`, and `auto_start: BoolProperty(default=False)`.
- `BLEMCP_PT_panel` in the 3D View N-panel ("BLEMCP" tab) showing running state, Start/Stop buttons, host:port label.
- `register()` / `unregister()` register classes; if `auto_start` is true, start the server. `unregister()` always stops it.

Threading note: the timer callback runs on the main thread, which is why `_drain_queue` is the only place `exec` runs. The socket thread never touches `bpy`.

### `src/blemcp/client.py`

- `send_request(payload: dict, host="127.0.0.1", port=9876, timeout=300.0) -> dict`:
  - Opens TCP socket, writes 4-byte length + UTF-8 JSON, reads 4-byte length + JSON, returns parsed dict.
  - Raises `ConnectionError` with a helpful message ("Is the BLEMCP add-on running?") on `ConnectionRefusedError`.
- Helper `_recv_exact(sock, n)` to handle short reads.

### `src/blemcp/server.py`

- Uses `mcp.server.fastmcp.FastMCP` (the official `mcp` SDK).
- Reads `BLEMCP_HOST` (default `127.0.0.1`) and `BLEMCP_PORT` (default `9876`) from env.
- `mcp = FastMCP("blemcp")`.
- Tool `run_python(code: str) -> str`:
  - Calls `client.send_request({"action": "exec", "code": code})`.
  - Formats reply as a single string: `stdout`, then `--- stderr ---\n{stderr}` if present, then `--- error ---\n{error}` if present. If everything is empty and `ok`, return `"(no output)"`.
  - Docstring describes that `bpy` is preloaded, that variables persist between calls within the same Blender session, and that `print(...)` is the way to surface values.
- Tool `get_screenshot(mode: Literal["viewport", "render"] = "viewport", width: int = 1024, height: int = 1024) -> Image`:
  - Returns `mcp.server.fastmcp.Image(data=png_bytes, format="png")`, which FastMCP serializes to an `ImageContent` block the model can see.
  - Decodes the base64 from the add-on, raises a clear `RuntimeError` if `ok` is false (so the model sees the error message).
  - Docstring: viewport is fast and shows the active 3D view's perspective; render uses the scene's active camera and engine and may take longer.
- `main()` calls `mcp.run()` (stdio transport).

### `src/blemcp/__main__.py`

- `from .server import main` then `main()`.

### `src/blemcp/__init__.py`

- `__version__ = "0.1.0"`.

### `pyproject.toml`

- Build backend: `hatchling`.
- `name = "blemcp"`, Python `>=3.10`.
- `dependencies = ["mcp>=1.0"]`.
- `[project.scripts] blemcp = "blemcp.server:main"`.
- `[tool.hatch.build.targets.wheel] packages = ["src/blemcp"]`.

### `README.md`

- Install MCP server: `uvx blemcp` or `pip install -e .`.
- Install add-on: in Blender, Edit ▸ Preferences ▸ Add-ons ▸ Install, pick `addon/blemcp_addon.py`, enable, then in the 3D View N-panel ("BLEMCP" tab) click Start.
- MCP client config snippet for Claude Desktop / Claude Code:
  ```json
  {"mcpServers": {"blender": {"command": "uvx", "args": ["blemcp"]}}}
  ```
- Brief usage example: ask the AI to run `bpy.ops.mesh.primitive_cube_add()`.
- Security note: the tool runs arbitrary Python with full `bpy` access. The socket binds to loopback only; do not change to `0.0.0.0`.

## Edit order

1. `pyproject.toml`, `src/blemcp/__init__.py`, `src/blemcp/__main__.py` — package skeleton.
2. `src/blemcp/client.py` — pure-Python, easy to test standalone.
3. `addon/blemcp_addon.py` — the bulk of the logic.
4. `src/blemcp/server.py` — wires client into FastMCP.
5. `README.md`.

## Verification

1. Smoke test the wire format without Blender: in one terminal run a tiny Python REPL that mimics the add-on (bind 9876, accept one length-prefixed JSON, echo `{"ok": true, "stdout": "hi"}`); in another run `python -c "from blemcp.client import send_request; print(send_request({'action':'exec','code':'print(1)'}))"`. Confirms framing.
2. Install the add-on in Blender, enable it, click Start. Tail Blender's system console for any tracebacks from the server thread.
3. From a shell with the package installed: `python -c "from blemcp.client import send_request; print(send_request({'action':'ping'}))"` — expect `{"ok": true, "pong": true}`.
4. Then `send_request({"action":"exec","code":"import bpy; bpy.ops.mesh.primitive_cube_add(); print(len(bpy.data.objects))"})` and confirm the cube appears in the viewport and the printed count comes back in `stdout`.
5. Persistence check: send `code="x = 42"`, then `code="print(x)"` — second call should print `42`, proving the globals dict is reused.
6. Screenshot check: `send_request({"action":"screenshot","mode":"viewport","width":512,"height":512})`, base64-decode `image_b64`, write to `/tmp/shot.png`, open and confirm it shows the current viewport. Repeat with `"mode":"render"` to confirm the camera render path.
7. Configure an MCP client (Claude Desktop or `claude mcp add blender uvx blemcp`) and ask it to add a red cube and then take a screenshot; verify both tool calls land, the cube appears, and the model receives the image.
8. Disable the add-on and confirm the listening socket is released (`ss -tlnp | grep 9876` empty).
