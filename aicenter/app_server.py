"""Runtime adapter for one Codex App Server process."""

from __future__ import annotations

import json
import fcntl
import os
import queue
import socket
import subprocess
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from .models import runtime_environment
from .ws import WebSocket, WebSocketError


class AppServerError(RuntimeError):
    pass


class AppServerTimeout(AppServerError):
    pass


class AppServerRpcError(AppServerError):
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
        self._callback_queue: queue.Queue[tuple[Callable[..., None], tuple[Any, ...]] | None] = queue.Queue()
        self._callback_worker: threading.Thread | None = None
        self._started = False
        self._reader_error: str | None = None
        self._home_lock: Any = None
        self.last_used_at = time.monotonic()

    def start(self, model_env: dict[str, str] | None = None) -> None:
        with self._lock:
            if self._started:
                return
            self.codex_home.mkdir(parents=True, exist_ok=True)
            self._home_lock = (self.codex_home / ".aicenter-app-server.lock").open("a+")
            try:
                fcntl.flock(self._home_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                self._home_lock.close(); self._home_lock = None
                raise AppServerError("previous app-server process for this CODEX_HOME is not confirmed stopped") from exc
            # Bind to loopback only.  The Gateway is the only externally exposed service.
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            env = runtime_environment(model_env)
            env["CODEX_HOME"] = str(self.codex_home)
            try:
                self.process = subprocess.Popen(
                    [self.codex_bin, "app-server", "--listen", f"ws://127.0.0.1:{port}"],
                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    text=True,
                )
            except OSError:
                self.stop()
                raise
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
            self._reader_error = None
            self._callback_queue = queue.Queue()
            self._callback_worker = threading.Thread(target=self._callback_loop, name=f"aicenter-runtime-events-{self.runtime_id}", daemon=True)
            self._callback_worker.start()
            self._reader = threading.Thread(target=self._read_loop, name=f"aicenter-runtime-{self.runtime_id}", daemon=True)
            self._reader.start()
            try:
                self.request("initialize", {
                    "clientInfo": {"name": "aicenter", "title": "AICenter Gateway", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True, "mcpServerOpenaiFormElicitation": True, "requiredHumanApproval": True},
                }, timeout=300)
            except Exception:
                self.stop()
                raise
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
            self._reader = None
            self._callback_queue.put(None)
            self._callback_worker = None
            if self._home_lock:
                fcntl.flock(self._home_lock.fileno(), fcntl.LOCK_UN)
                self._home_lock.close()
                self._home_lock = None

    def healthy(self) -> bool:
        return self._started and self.ws is not None and self._reader is not None and self._reader.is_alive() and self._reader_error is None

    def _read_loop(self) -> None:
        closed_reason = "app-server reader stopped"
        debug_path = self.codex_home / "aicenter-runtime-debug.log"
        def debug(line: str) -> None:
            try:
                with debug_path.open("a", encoding="utf-8") as handle:
                    handle.write(f"{time.time():.3f} {line}\n")
            except OSError:
                pass
        debug("reader-start")
        while self.ws is not None and self._started:
            try:
                opcode, payload = self.ws.recv()
                debug(f"frame opcode={opcode} bytes={len(payload)}")
                if opcode == 0x8:
                    closed_reason = "app-server websocket closed"
                    break
                if opcode == 0x9:
                    continue
                if opcode != 0x1:
                    continue
                message = json.loads(payload.decode("utf-8"))
                debug(f"message method={message.get('method')} id={message.get('id')} has_result={'result' in message} has_error={'error' in message}")
                if "id" in message and ("result" in message or "error" in message):
                    request_id = str(message["id"])
                    waiter = self._pending.get(request_id)
                    if waiter:
                        waiter.put(message)
                elif "method" in message and "id" in message:
                    self._spawn_callback(self.on_request, self, message)
                else:
                    self._spawn_callback(self.on_event, message)
            except (OSError, WebSocketError) as exc:
                closed_reason = str(exc)
                debug(f"reader-error {type(exc).__name__}: {exc}")
                self._spawn_callback(
                    self.on_event,
                    {"method": "aicenter/runtimeError", "params": {"error": str(exc), "runtimeId": self.runtime_id}},
                )
                break
            except Exception as exc:
                # A malformed notification or callback-side programming error
                # must not stop delivery of later JSON-RPC responses.
                self._reader_error = str(exc)
                debug(f"reader-unhandled {type(exc).__name__}: {exc}")
                self._spawn_callback(
                    self.on_event,
                    {"method": "aicenter/runtimeError", "params": {"error": str(exc), "runtimeId": self.runtime_id}},
                )
                continue
        if self._started:
            self._reader_error = closed_reason
            debug(f"reader-stop {closed_reason}")
            self._spawn_callback(
                self.on_event,
                {"method": "aicenter/runtimeError", "params": {"error": closed_reason, "runtimeId": self.runtime_id}},
            )

    def _spawn_callback(self, callback: Callable[..., None], *args: Any) -> None:
        if self._callback_worker is None or not self._callback_worker.is_alive():
            self._callback_worker = threading.Thread(target=self._callback_loop, name=f"aicenter-runtime-events-{self.runtime_id}", daemon=True)
            self._callback_worker.start()
        self._callback_queue.put((callback, args))

    def _callback_loop(self) -> None:
        while True:
            pending = self._callback_queue.get()
            if pending is None:
                return
            callback, args = pending
            try:
                callback(*args)
            except Exception:
                traceback.print_exc()

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 120) -> dict[str, Any]:
        with self._lock:
            if not self.ws or not self._started:
                raise AppServerError("runtime is not started")
            request_id = str(self._next_id)
            self._next_id += 1
            waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[request_id] = waiter
            self.ws.send_text(json.dumps({"jsonrpc": "2.0", "id": int(request_id), "method": method, "params": params or {}}))
            self.last_used_at = time.monotonic()
        try:
            response = waiter.get(timeout=timeout)
        except queue.Empty as exc:
            raise AppServerTimeout(f"timed out waiting for {method}") from exc
        finally:
            self._pending.pop(request_id, None)
        if "error" in response:
            raise AppServerRpcError(json.dumps(response["error"]))
        return response.get("result", {})

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self.ws and self._started:
                self.ws.send_text(json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}))

    def resolve_server_request(self, native_id: str, result: Any) -> None:
        with self._lock:
            if self.ws and self._started:
                self.ws.send_text(json.dumps({"jsonrpc": "2.0", "id": int(native_id) if native_id.isdigit() else native_id, "result": result}))

