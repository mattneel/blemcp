import json
import socket
import struct
from typing import Any


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("connection closed mid-message")
        buf.extend(chunk)
    return bytes(buf)


def send_request(
    payload: dict[str, Any],
    host: str = "127.0.0.1",
    port: int = 9876,
    timeout: float = 300.0,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(struct.pack(">I", len(data)) + data)
            (resp_len,) = struct.unpack(">I", _recv_exact(sock, 4))
            resp = _recv_exact(sock, resp_len)
    except ConnectionRefusedError as e:
        raise ConnectionError(
            f"could not connect to BLEMCP at {host}:{port} — is the Blender add-on running and started?"
        ) from e
    return json.loads(resp.decode("utf-8"))
