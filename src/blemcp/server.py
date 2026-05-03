import base64
import os
from typing import Literal

from mcp.server.fastmcp import FastMCP, Image

from . import client


HOST = os.environ.get("BLEMCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("BLEMCP_PORT", "9876"))
TIMEOUT = float(os.environ.get("BLEMCP_TIMEOUT", "300"))

mcp = FastMCP("blemcp")


@mcp.tool()
def run_python(code: str) -> str:
    """Run arbitrary Python inside the running Blender session.

    `bpy` is preloaded. Variables persist between calls within the same Blender
    session. The final expression's value is NOT echoed — use `print(...)` to
    surface values. Tracebacks from exceptions are returned as text.
    """
    reply = client.send_request(
        {"action": "exec", "code": code},
        host=HOST,
        port=PORT,
        timeout=TIMEOUT,
    )
    parts: list[str] = []
    stdout = reply.get("stdout") or ""
    stderr = reply.get("stderr") or ""
    error = reply.get("error")
    if stdout:
        parts.append(stdout.rstrip("\n"))
    if stderr:
        parts.append("--- stderr ---\n" + stderr.rstrip("\n"))
    if error:
        parts.append("--- error ---\n" + error.rstrip("\n"))
    if not parts:
        return "(no output)" if reply.get("ok") else "(error with no message)"
    return "\n".join(parts)


@mcp.tool()
def get_screenshot(
    mode: Literal["viewport", "render"] = "viewport",
    width: int = 1024,
    height: int = 1024,
) -> Image:
    """Capture an image of the current Blender scene.

    `viewport` is fast and shows the active 3D view's perspective.
    `render` uses the scene's active camera and render engine and may take longer.
    """
    reply = client.send_request(
        {
            "action": "screenshot",
            "mode": mode,
            "width": width,
            "height": height,
        },
        host=HOST,
        port=PORT,
        timeout=TIMEOUT,
    )
    if not reply.get("ok"):
        raise RuntimeError(reply.get("error", "screenshot failed"))
    return Image(data=base64.b64decode(reply["image_b64"]), format="png")


def main():
    mcp.run()


if __name__ == "__main__":
    main()
