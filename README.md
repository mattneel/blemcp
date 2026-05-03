# BLEMCP — Blender MCP bridge

Run arbitrary Python inside a live Blender session from any MCP-compatible AI client (Claude Desktop, Claude Code, etc.) and read back viewport/render images.

## How it works

Two components:

1. **MCP server** (`blemcp`) — separate Python process the AI client launches over stdio.
2. **Blender add-on** (`addon/blemcp_addon.py`) — listens on `127.0.0.1:9876`, dispatches each request onto Blender's main thread.

The MCP server forwards each tool call over a localhost TCP socket. The add-on's socket listener enqueues the job and a `bpy.app.timers` callback drains the queue on the main thread (because `bpy` is not thread-safe).

## Install

### MCP server

```sh
pip install -e .
# once published, also: uvx blemcp
```

### Blender add-on

1. Edit ▸ Preferences ▸ Add-ons ▸ Install...
2. Pick `addon/blemcp_addon.py`, enable it.
3. Open the 3D viewport ▸ N-panel ▸ "BLEMCP" tab ▸ click **Start**.

Tested with Blender 4.0+.

## Wire it into a client

Claude Desktop config snippet:

```json
{
  "mcpServers": {
    "blender": {
      "command": "uvx",
      "args": ["blemcp"]
    }
  }
}
```

Claude Code: `claude mcp add blender uvx blemcp`.

## Tools

- `run_python(code)` — runs `code` in Blender. `bpy` is preloaded; variables persist across calls within one Blender session. Use `print(...)` to return values — final expressions are *not* echoed.
- `get_screenshot(mode, width, height)` — `mode="viewport"` captures the active 3D view; `mode="render"` does a full camera render through the scene's active engine.

Try: "add a red cube and screenshot the viewport".

## Environment

- `BLEMCP_HOST` (default `127.0.0.1`)
- `BLEMCP_PORT` (default `9876`)
- `BLEMCP_TIMEOUT` (default `300`, seconds)

## Security

`run_python` runs arbitrary Python with full `bpy` access — and Python can reach the filesystem, network, and shell. The socket binds to **loopback only**; do not change to `0.0.0.0` unless you understand the implications. Anything that can connect to the loopback port can execute code in your Blender process.
