"""HTTP/WebSocket Gateway and the browser chat surface."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .profiles import get_profile
from .remote import RemoteManager
from .storage import Registry
from .supervisor import ConflictError, Supervisor


class EventHub:
    def __init__(self):
        self._lock = threading.Lock()
        self._clients: set[socket.socket] = set()

    def add(self, sock: socket.socket) -> None:
        with self._lock:
            self._clients.add(sock)

    def remove(self, sock: socket.socket) -> None:
        with self._lock:
            self._clients.discard(sock)

    def broadcast(self, event: dict[str, Any]) -> None:
        data = json.dumps(event, ensure_ascii=True).encode()
        frame = self._frame(data)
        with self._lock:
            clients = tuple(self._clients)
        dead = []
        for sock in clients:
            try:
                previous_timeout = sock.gettimeout()
                sock.settimeout(0.25)
                sock.sendall(frame)
                sock.settimeout(previous_timeout)
            except OSError:
                dead.append(sock)
        if dead:
            with self._lock:
                for sock in dead:
                    self._clients.discard(sock)

    @staticmethod
    def _frame(data: bytes) -> bytes:
        length = len(data)
        if length < 126:
            return bytes([0x81, length]) + data
        if length < 65536:
            return bytes([0x81, 126]) + length.to_bytes(2, "big") + data
        return bytes([0x81, 127]) + length.to_bytes(8, "big") + data


class Gateway:
    def __init__(self, root: Path, registry: Registry, supervisor: Supervisor, remote: RemoteManager, static_dir: Path):
        self.root = root
        self.registry = registry
        self.supervisor = supervisor
        self.remote = remote
        self.static_dir = static_dir
        self.events = EventHub()
        self.supervisor.broadcast = self.events.broadcast

    def serve(self, host: str = "127.0.0.1", port: int = 8787) -> ThreadingHTTPServer:
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "AICenter/" + __version__

            def log_message(self, fmt: str, *args: Any) -> None:
                print("gateway:", fmt % args)

            def _json(self, status: int, data: Any) -> None:
                encoded = json.dumps(data, ensure_ascii=True).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def _body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0"))
                return json.loads(self.rfile.read(length) or b"{}")

            def do_GET(self) -> None:
                if self.headers.get("Upgrade", "").lower() == "websocket" and self.path == "/api/v1/events/ws":
                    self._websocket()
                    return
                if self.path == "/healthz":
                    from .protocol import PROTOCOL
                    self._json(200, {
                        "ok": True,
                        "version": __version__,
                        "runtime": gateway.supervisor.runtime is not None and gateway.supervisor.runtime.healthy(),
                        "runtimeError": gateway.supervisor.runtime_error or (gateway.supervisor.runtime._reader_error if gateway.supervisor.runtime else None),
                        "codexBin": gateway.supervisor.codex_bin,
                        "protocol": PROTOCOL,
                    })
                    return
                if self.path == "/api/v1/threads" or self.path.startswith("/threads"):
                    self._json(200, gateway.registry.list_threads())
                    return
                if self.path == "/api/v1/projects":
                    self._json(200, {"data": gateway.registry.list_projects()})
                    return
                if self.path.startswith("/api/v1/threads/"):
                    thread_id = self.path.split("/")[4]
                    thread = gateway.registry.get_thread(thread_id)
                    if not thread:
                        self._json(404, {"error": "thread not found"})
                        return
                    result = {"thread": thread, "events": gateway.registry.events(thread_id), "commands": gateway.registry.history_for_thread(thread_id), "project": gateway.registry.get_project(thread.get("project_id")) if thread.get("project_id") else None}
                    if gateway.supervisor.runtime and thread.get("codex_thread_id"):
                        try:
                            result["native"] = gateway.supervisor.runtime.request("thread/read", {"threadId": thread["codex_thread_id"], "includeTurns": True})
                        except Exception as exc:
                            result["nativeError"] = str(exc)
                    self._json(200, result)
                    return
                if self.path == "/api/v1/requests":
                    self._json(200, {"data": gateway.registry.pending_list()})
                    return
                if self.path.startswith("/api/v1/operations/"):
                    operation_id = self.path.rsplit("/", 1)[-1]
                    operation = gateway.registry.operation(operation_id)
                    self._json(200 if operation else 404, operation or {"error": "not found"})
                    return
                if self.path == "/api/v1/events":
                    self._json(200, {"data": []})
                    return
                if self.path == "/" or self.path == "/index.html":
                    content = (gateway.static_dir / "index.html").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                    return
                self._json(404, {"error": "not found"})

            def do_POST(self) -> None:
                try:
                    body = self._body()
                    if self.path in ("/api/v1/commands", "/commands"):
                        result = gateway.supervisor.submit(body)
                        self._json(202, result)
                        return
                    if self.path == "/api/v1/projects":
                        title = str(body.get("title", "")).strip()
                        if not title:
                            raise ValueError("title is required")
                        self._json(201, gateway.registry.create_project(title))
                        return
                    if self.path.startswith("/api/v1/commands/") and self.path.endswith("/disposition"):
                        command_id = self.path.split("/")[4]
                        self._json(200, gateway.supervisor.disposition(command_id, body))
                        return
                    if self.path.startswith("/api/v1/threads/") and self.path.endswith("/children"):
                        thread_id = self.path.split("/")[4]
                        self._json(202, gateway.supervisor.create_child(thread_id, body))
                        return
                    if self.path.startswith("/api/v1/threads/") and self.path.endswith("/cancel"):
                        thread_id = self.path.split("/")[4]
                        self._json(200, gateway.supervisor.cancel_parent(thread_id))
                        return
                    if self.path.startswith("/api/v1/requests/") and self.path.endswith("/resolve"):
                        pending_id = self.path.split("/")[4]
                        pending = gateway.registry.pending(pending_id)
                        if not pending:
                            raise ValueError("request not found")
                        decision = body.get("decision")
                        gateway.registry.resolve_pending(pending_id, decision)
                        if gateway.supervisor.runtime:
                            gateway.supervisor.runtime.resolve_server_request(pending["native_id"], decision)
                        self._json(200, gateway.registry.pending(pending_id))
                        return
                    if self.path == "/api/v1/remote/operations":
                        self._json(202, gateway.remote.create(body["host"], body["operation"], body.get("parameters", {}), body.get("threadId")))
                        return
                    if self.path.startswith("/api/v1/remote/operations/") and self.path.endswith("/approve"):
                        operation_id = self.path.split("/")[5]
                        self._json(200, gateway.remote.approve(operation_id, bool(body.get("accepted"))))
                        return
                    if self.path == "/api/v1/voice/transcribe":
                        # Transcription is a separate phase.  Retries retain voice_id
                        # and never create a command on their own.
                        voice_id = body.get("voiceId") or os.urandom(8).hex()
                        if not gateway.registry.voice(voice_id):
                            gateway.registry.create_voice(voice_id, body.get("actor", "single-user"), body.get("relatedVoiceId"))
                        text = str(body.get("text", "")).strip()
                        gateway.registry.update_voice(voice_id, transcript=text or None, status="transcribed" if text else "empty")
                        self._json(200, {"voiceId": voice_id, "text": text, "submitted": False, "status": "transcribed" if text else "empty"})
                        return
                    if self.path == "/api/v1/voice/commands":
                        voice_id = str(body.get("voiceId", ""))
                        voice = gateway.registry.voice(voice_id)
                        text = str(body.get("text", "")).strip() or (voice or {}).get("transcript", "")
                        if not voice or not text:
                            self._json(400, {"error": "a non-empty transcription is required before submitting a voice command"})
                            return
                        payload = {**body, "text": text, "source": "voice", "related_voice_id": voice_id}
                        result = gateway.supervisor.submit(payload)
                        gateway.registry.update_voice(voice_id, transcript=text, status="submitted", command_id=result["id"])
                        self._json(202, result)
                        return
                    self._json(404, {"error": "not found"})
                except ConflictError as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, KeyError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
                self.end_headers()

            def do_CONNECT(self) -> None:
                self._json(405, {"error": "unsupported"})

            def _websocket(self) -> None:
                key = self.headers.get("Sec-WebSocket-Key")
                if not key:
                    return
                accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                self.send_response(101, "Switching Protocols")
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()
                sock = self.connection
                gateway.events.add(sock)
                try:
                    while True:
                        header = sock.recv(2)
                        if not header:
                            break
                        length = header[1] & 0x7f
                        if length == 126:
                            length = int.from_bytes(sock.recv(2), "big")
                        elif length == 127:
                            length = int.from_bytes(sock.recv(8), "big")
                        if header[1] & 0x80:
                            mask = sock.recv(4)
                            payload = sock.recv(length)
                            payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
                        else:
                            payload = sock.recv(length)
                        if header[0] & 0x0f == 8:
                            break
                finally:
                    gateway.events.remove(sock)

        server = ThreadingHTTPServer((host, port), Handler)
        return server
