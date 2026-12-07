"""Small dependency-free WebSocket implementation used by the adapter.

The App Server transport is a plain RFC 6455 text WebSocket.  Keeping this
adapter self-contained makes the control plane deployable on a clean Linux
host without a Python package install.
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import struct
from typing import BinaryIO


class WebSocketError(RuntimeError):
    pass


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise WebSocketError("websocket closed")
        data += chunk
    return data


class WebSocket:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.reader = sock.makefile("rb")
        self.writer = sock.makefile("wb")

    @classmethod
    def connect(cls, host: str, port: int, path: str = "/") -> "WebSocket":
        sock = socket.create_connection((host, port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        response = b""
        while b"\r\n\r\n" not in response:
            response += sock.recv(4096)
            if len(response) > 65536:
                raise WebSocketError("oversized handshake")
        header = response.split(b"\r\n\r\n", 1)[0].decode("latin1")
        if " 101 " not in header:
            raise WebSocketError(f"websocket handshake failed: {header.splitlines()[0]}")
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        if f"sec-websocket-accept: {expected}".lower() not in header.lower():
            raise WebSocketError("invalid websocket accept")
        # The connect timeout must not carry over to the long-lived frame
        # reader. Otherwise a healthy idle App Server disconnects after 10s.
        sock.settimeout(None)
        return cls(sock)

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        length = len(payload)
        if length < 126:
            header = bytes([0x81, 0x80 | length])
        elif length < 65536:
            header = bytes([0x81, 0x80 | 126]) + struct.pack("!H", length)
        else:
            header = bytes([0x81, 0x80 | 127]) + struct.pack("!Q", length)
        mask = os.urandom(4)
        self.writer.write(header + mask + bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload)))
        self.writer.flush()

    def recv(self) -> tuple[int, bytes]:
        first, second = _read_exact(self.reader, 2)
        opcode = first & 0x0F
        masked = second & 0x80
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", _read_exact(self.reader, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _read_exact(self.reader, 8))[0]
        mask = _read_exact(self.reader, 4) if masked else None
        payload = _read_exact(self.reader, length)
        if mask:
            payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        return opcode, payload

    def close(self) -> None:
        try:
            self.writer.write(b"\x88\x80" + os.urandom(4))
            self.writer.flush()
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
