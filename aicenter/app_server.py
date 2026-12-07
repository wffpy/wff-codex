"""Runtime adapter for one Codex App Server process."""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .ws import WebSocket, WebSocketError


class AppServerError(RuntimeError):
    pass


class Runtime:
    def __init__(self, codex_bin: str, codex_home: Path, registry: Any, on_event: Callable[[dict[str, Any]], None], on_request: Callable[["Runtime", dict[str, Any]], None], runtime_id: str = "default"):
        self.codex_bin = codex_bin
        self.codex_home = codex_home
        self.registry = registry
        self.on_event = on_event
        self.on_request = on_request
        self.runtime_id = runtime_id
        self.process: subprocess.Popen[str] | None = None
        self.ws: WebSocket | None = None
        self._next_id = 1
        self._pending: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._lock = threading.RLock()
        self._reader: threading.Thread | None = None
        self._started = False

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self.codex_home.mkdir(parents=True, exist_ok=True)
            # Bind to loopback only.  The Gateway is the only externally exposed service.
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            env = os.environ.copy()
            env["CODEX_HOME"] = str(self.codex_home)
            self.process = subprocess.Popen(
                [self.codex_bin, "app-server", "--listen", f"ws://127.0.0.1:{port}"],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                text=True,
            )
            last_error: Exception | None = None
            for _ in range(100):
                try:
                    self.ws = WebSocket.connect("127.0.0.1", port, "/")
                    break
                except (OSError, WebSocketError) as exc:
                    last_error = exc
                    time.sleep(0.1)
            if self.ws is None:
                self.stop()
                raise AppServerError(f"could not connect to app-server: {last_error}")
            self._started = True
            self._reader = threading.Thread(target=self._read_loop, name=f"aicenter-runtime-{self.runtime_id}", daemon=True)
            self._reader.start()
            self.request("initialize", {
                "clientInfo": {"name": "aicenter", "title": "AICenter Gateway", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True, "mcpServerOpenaiFormElicitation": True, "requiredHumanApproval": True},
            })
            self.notify("initialized", {})

    def stop(self) -> None:
        with self._lock:
            self._started = False
            if self.ws:
                self.ws.close()
            self.ws = None
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
            self.process = None

    def _read_loop(self) -> None:
        while self.ws is not None and self._started:
            try:
                opcode, payload = self.ws.recv()
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    continue
                if opcode != 0x1:
                    continue
                message = json.loads(payload.decode("utf-8"))
                if "id" in message and ("result" in message or "error" in message):
                    request_id = str(message["id"])
                    waiter = self._pending.get(request_id)
                    if waiter:
                        waiter.put(message)
                elif "method" in message and "id" in message:
                    self.on_request(self, message)
                else:
                    self.on_event(message)
            except (OSError, WebSocketError, json.JSONDecodeError) as exc:
                self.on_event({"method": "aicenter/runtimeError", "params": {"error": str(exc), "runtimeId": self.runtime_id}})
                break

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 120) -> dict[str, Any]:
        with self._lock:
            if not self.ws or not self._started:
                raise AppServerError("runtime is not started")
            request_id = str(self._next_id)
            self._next_id += 1
            waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[request_id] = waiter
            self.ws.send_text(json.dumps({"jsonrpc": "2.0", "id": int(request_id), "method": method, "params": params or {}}))
        try:
            response = waiter.get(timeout=timeout)
        except queue.Empty as exc:
            raise AppServerError(f"timed out waiting for {method}") from exc
        finally:
            self._pending.pop(request_id, None)
        if "error" in response:
            raise AppServerError(json.dumps(response["error"]))
        return response.get("result", {})

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self.ws and self._started:
                self.ws.send_text(json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}))

    def resolve_server_request(self, native_id: str, result: Any) -> None:
        with self._lock:
            if self.ws and self._started:
                self.ws.send_text(json.dumps({"jsonrpc": "2.0", "id": int(native_id) if native_id.isdigit() else native_id, "result": result}))

