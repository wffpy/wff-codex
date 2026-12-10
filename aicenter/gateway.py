"""HTTP/WebSocket Gateway and the browser chat surface."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import socket
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from urllib.parse import quote
from urllib.parse import unquote
from urllib.parse import urlsplit

from . import __version__
from .profiles import get_profile
from .remote import RemoteManager
from .office_preview import render_office_html
from .preview import item_target
from .requests import can_accept
from .requests import response_for
from .requests import rejection_action
from .storage import Registry
from .supervisor import ConflictError, Supervisor
from .webhooks import MAX_BODY, WebhookVerifier
from .auth import IDLE_SECONDS, LOGIN_LIMIT, LOGIN_WINDOW_SECONDS, hash_password, needs_rehash, new_token, public_user, session_expiry, token_hash, verify_password
from .automation import validate_remote_host
from .models import delete_user_provider, list_remote_models, public_provider, save_selected_models, save_user_provider, save_user_tiers
from .os_sandbox import interactive_shell_argv
from .terminal import TerminalManager
from .workspace_files import FileChanged, save_text

MAX_JSON_BODY = 2 * 1024 * 1024
MAX_COMMAND_BODY = 48 * 1024 * 1024
MAX_ASSET_SAVE_BODY = 6 * 1024 * 1024


class RequestBodyTooLarge(Exception):
    pass


class EventHub:
    def __init__(self, registry: Registry | None = None):
        self._lock = threading.Lock()
        self._clients: dict[socket.socket, dict[str, Any]] = {}
        self.registry = registry

    def add(self, sock: socket.socket, user_id: str | None = None) -> None:
        with self._lock:
            self._clients[sock] = {"user_id": user_id, "thread_id": None, "seen": 0, "buffering": False, "buffer": [], "send_lock": threading.Lock()}

    def remove(self, sock: socket.socket) -> None:
        with self._lock:
            self._clients.pop(sock, None)

    def subscribe(self, sock: socket.socket, thread_id: str, after: int, registry: Registry) -> None:
        thread = registry.get_thread(thread_id)
        if not thread:
            return
        with self._lock:
            client = self._clients.get(sock)
            if client is None:
                return
            if client["user_id"] is not None and thread.get("user_id") != client["user_id"]:
                return
            client["thread_id"] = thread_id
            client["seen"] = after
            client["buffering"] = True
            client["buffer"] = []
        head = registry.event_head(thread_id)
        if after > head:
            self._send(sock, {"kind": "snapshotRequired", "threadId": thread_id, "streamEpoch": 1})
        else:
            for event in registry.events(thread_id, after):
                self._send(sock, event)
        while True:
            with self._lock:
                client = self._clients.get(sock)
                if client is None:
                    return
                buffered = sorted(client["buffer"], key=lambda event: event.get("eventSeq", 0))
                client["buffer"] = []
                if not buffered:
                    client["buffering"] = False
                    break
            for event in buffered:
                self._send(sock, event)

    def _send(self, sock: socket.socket, event: dict[str, Any]) -> None:
        with self._lock:
            client = self._clients.get(sock)
        if client is None:
            return
        thread_id = event.get("threadId")
        seq = event.get("eventSeq")
        with client["send_lock"]:
            if thread_id and (client["thread_id"] != thread_id or (seq is not None and seq <= client["seen"])):
                return
            frame = self._frame(json.dumps(event, ensure_ascii=True).encode())
            try:
                previous_timeout = sock.gettimeout()
                sock.settimeout(0.25)
                sock.sendall(frame)
                sock.settimeout(previous_timeout)
                if thread_id and seq is not None:
                    client["seen"] = seq
            except OSError:
                self.remove(sock)

    def broadcast(self, event: dict[str, Any]) -> None:
        owner_id = event.get("user_id")
        thread_id = event.get("threadId")
        if owner_id is None and thread_id and self.registry:
            thread = self.registry.get_thread(thread_id)
            owner_id = thread.get("user_id") if thread else None
        with self._lock:
            clients = tuple(self._clients.items())
            for _, client in clients:
                if client["user_id"] is not None and owner_id is None:
                    continue
                if client["user_id"] is not None and owner_id != client["user_id"]:
                    continue
                if thread_id and thread_id == client["thread_id"] and client["buffering"]:
                    client["buffer"].append(event)
        for sock, client in clients:
            if client["user_id"] is not None and owner_id != client["user_id"]:
                continue
            if thread_id and client["thread_id"] != thread_id:
                continue
            if thread_id and client["buffering"]:
                continue
            self._send(sock, event)

    @staticmethod
    def _frame(data: bytes) -> bytes:
        length = len(data)
        if length < 126:
            return bytes([0x81, length]) + data
        if length < 65536:
            return bytes([0x81, 126]) + length.to_bytes(2, "big") + data
        return bytes([0x81, 127]) + length.to_bytes(8, "big") + data


def request_view(item: dict[str, Any], thread: dict[str, Any] | None) -> dict[str, Any]:
    decision = json.loads(item["decision"]) if item.get("decision") else {}
    action = decision.get("decision") or decision.get("action") or ("answer" if "answers" in decision else None)
    return {**{key: value for key, value in item.items() if key != "decision"},
            "decisionAction": action,
            "rejectionAction": rejection_action(item),
            "canAccept": item["status"] == "pending" and can_accept(item, thread)}


def same_origin(origin: str | None, host: str, scheme: str) -> bool:
    if origin is None:
        return True
    parsed = urlsplit(origin)
    return (parsed.scheme == scheme and parsed.netloc.lower() == host.lower()
            and not parsed.username and not parsed.password and not parsed.path
            and not parsed.query and not parsed.fragment)


class Gateway:
    def __init__(self, root: Path, registry: Registry, supervisor: Supervisor, remote: RemoteManager, static_dir: Path, automations: Any = None):
        self.root = root
        self.registry = registry
        self.supervisor = supervisor
        self.remote = remote
        self.static_dir = static_dir
        self.automations = automations
        self.webhooks = WebhookVerifier(root / "automation-webhooks.json")
        self.events = EventHub(registry)
        self.terminals = TerminalManager(interactive_shell_argv)
        self.secrets = None
        self.supervisor.broadcast = self.events.broadcast

    def authenticate(self, handler: BaseHTTPRequestHandler) -> dict[str, Any] | None:
        header = handler.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            cookie = handler.headers.get("Cookie", "")
            for part in cookie.split(";"):
                key, _, value = part.strip().partition("=")
                if key == "aicenter_session":
                    token = value
                    break
        if not token:
            if not self.registry.list_users():
                return {"id": None, "status": "active", "role": "legacy"}
            return None
        session = self.registry.get_session(token_hash(token), IDLE_SECONDS)
        if not session:
            return None
        user = self.registry.get_user(session["user_id"])
        return user if user and user.get("status") == "active" else None

    def preview_target(self, thread: dict[str, Any], item_id: str) -> tuple[str, str] | None:
        if thread.get("user_id"):
            runtime = self.supervisor.runtimes.get(thread["user_id"])
        else:
            runtime = self.supervisor.runtime
        if not runtime or not runtime.healthy() or not thread.get("codex_thread_id"):
            return None
        cursor = None
        for _ in range(5):
            params = {"threadId": thread["codex_thread_id"], "limit": 200, "sortDirection": "desc"}
            if cursor:
                params["cursor"] = cursor
            page = runtime.request("thread/items/list", params)
            for entry in page.get("data", []):
                item = entry.get("item", {})
                if item.get("id") == item_id:
                    return item_target(item, thread["workspace"])
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return None

    def serve(self, host: str = "127.0.0.1", port: int = 8787) -> ThreadingHTTPServer:
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "AICenter/" + __version__
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                print("gateway:", fmt % args)

            def _json(self, status: int, data: Any, close: bool = False) -> None:
                encoded = json.dumps(data, ensure_ascii=True).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                if close:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(encoded)

            def _body(self, max_bytes: int = MAX_JSON_BODY) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0 or length > max_bytes:
                    raise RequestBodyTooLarge
                return json.loads(self.rfile.read(length) or b"{}")

            def _workspace_preview_csp(self) -> str:
                host, port = self.server.server_address[:2]
                if host == "0.0.0.0":
                    host = "127.0.0.1"
                elif host == "::":
                    host = "::1"
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                origin = f"http://{host}:{port}"
                return ("sandbox allow-scripts; default-src 'none'; "
                        f"script-src 'unsafe-inline' {origin}; "
                        f"style-src 'unsafe-inline' {origin}; "
                        f"img-src {origin} data: blob:; font-src {origin} data:; "
                        f"media-src {origin} data:; connect-src 'none'; "
                        "form-action 'none'; base-uri 'none'; object-src 'none'")

            def _same_origin(self) -> bool:
                scheme = self.headers.get("X-Forwarded-Proto", "http").split(",", 1)[0].strip()
                return same_origin(self.headers.get("Origin"), self.headers.get("Host", ""), scheme)

            def _user(self, required: bool = True) -> dict[str, Any] | None:
                user = gateway.authenticate(self)
                if required and user is None:
                    self._json(401, {"error": "authentication required"}, close=True)
                return user

            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                query = parse_qs(urlsplit(self.path).query)
                if self.headers.get("Upgrade", "").lower() == "websocket" and path == "/api/v1/events/ws":
                    self._websocket()
                    return
                if path == "/healthz":
                    from .protocol import PROTOCOL
                    runtimes = [item for item in (gateway.supervisor.runtime, *gateway.supervisor.runtimes.values()) if item]
                    unhealthy = [item for item in runtimes if not item.healthy()]
                    runtime_error = gateway.supervisor.runtime_error or next((item._reader_error for item in unhealthy if item._reader_error), None)
                    self._json(200, {
                        "ok": True,
                        "version": __version__,
                        "runtime": runtime_error is None and not unhealthy,
                        "runtimeError": runtime_error,
                        "automationError": gateway.automations.last_error if gateway.automations else None,
                        "codexBin": gateway.supervisor.codex_bin,
                        "protocol": PROTOCOL,
                    })
                    return
                if path == "/api/v1/auth/me":
                    user = self._user()
                    if user: self._json(200, {"user": public_user(user)})
                    return
                public_path = path in {"/", "/index.html"} or path.startswith("/static/")
                user = self._user(required=not public_path)
                if user is None and not public_path:
                    return
                if path == "/api/v1/threads" or path == "/threads":
                    include_archived = query.get("includeArchived", ["0"])[0] == "1"
                    self._json(200, gateway.registry.list_threads(include_archived=include_archived, user_id=user.get("id")))
                    return
                if path == "/api/v1/projects":
                    self._json(200, {"data": gateway.registry.list_projects(user.get("id"))})
                    return
                if path.startswith("/api/v1/projects/") and path.endswith("/delete-preview"):
                    project_id = path.split("/")[4]
                    try:
                        self._json(200, gateway.supervisor.delete_preview("project", project_id, user.get("id")))
                    except ValueError:
                        self._json(404, {"error": "project not found"})
                    return
                if path.startswith("/api/v1/projects/") and path.endswith("/dir-candidates"):
                    project_id = path.split("/")[4]
                    if not user.get("id") or not gateway.registry.get_project(project_id, user["id"]):
                        self._json(404, {"error": "project not found"})
                        return
                    self._json(200, {"data": gateway.registry.list_attachable_dirs(user["id"], project_id)})
                    return
                if path.startswith("/api/v1/projects/") and path.endswith("/dirs"):
                    project_id = path.split("/")[4]
                    if not user.get("id") or not gateway.registry.get_project(project_id, user["id"]):
                        self._json(404, {"error": "project not found"})
                        return
                    self._json(200, {"data": gateway.registry.list_project_dirs(user["id"], project_id)})
                    return
                if path.startswith("/api/v1/projects/") and path.endswith("/tree"):
                    project_id = path.split("/")[4]
                    project = gateway.registry.get_project(project_id, user["id"]) if user.get("id") else None
                    if not project or not project.get("workspace"):
                        self._json(404, {"error": "project not found"})
                        return
                    root = Path(project["workspace"]).resolve()
                    rel = query.get("path", [""])[0].replace("\\", "/").strip("/")
                    try:
                        target = (root / rel).resolve() if rel else root
                    except OSError:
                        self._json(400, {"error": "invalid path"})
                        return
                    if not target.is_relative_to(root):
                        self._json(403, {"error": "path outside project workspace"})
                        return
                    if not target.is_dir():
                        self._json(404, {"error": "directory not found"})
                        return
                    entries = []
                    truncated = False
                    try:
                        children = sorted(
                            target.iterdir(),
                            key=lambda item: (not item.is_dir(), item.name.lower()),
                        )
                    except OSError:
                        self._json(500, {"error": "failed to list directory"})
                        return
                    for child in children:
                        if child.name == ".aicenter-tmp":
                            continue
                        try:
                            resolved = child.resolve()
                        except OSError:
                            continue
                        if not resolved.is_relative_to(root):
                            continue
                        if len(entries) >= 500:
                            truncated = True
                            break
                        entry_rel = resolved.relative_to(root).as_posix()
                        entries.append({
                            "name": child.name,
                            "path": entry_rel,
                            "type": "dir" if resolved.is_dir() else "file",
                        })
                    self._json(200, {"path": rel, "entries": entries, "truncated": truncated})
                    return
                if path.startswith("/api/v1/projects/") and "/assets/" in path:
                    parts = path.split("/")
                    if len(parts) >= 7 and parts[5] == "assets":
                        project_id = parts[4]
                        project = gateway.registry.get_project(project_id, user["id"]) if user.get("id") else None
                        if not project or not project.get("workspace"):
                            self._json(404, {"error": "project not found"})
                            return
                        workspace = Path(project["workspace"]).resolve()
                        relative = unquote("/".join(parts[6:]))
                        target = (workspace / relative).resolve()
                        if not target.is_relative_to(workspace) or not target.is_file():
                            self._json(404, {"error": "asset unavailable"})
                            return
                        if target.stat().st_size > 25 * 1024 * 1024:
                            self._json(413, {"error": "asset is too large"})
                            return
                        if query.get("view", [""])[0] == "page" and target.suffix.lower() in {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"}:
                            page = render_office_html(target)
                            if page is None:
                                self._json(415, {"error": "preview unavailable"})
                                return
                            content = f"<!doctype html><meta charset=\"utf-8\"><body>{page}</body>".encode()
                            media_type = "text/html; charset=utf-8"
                        else:
                            content = target.read_bytes()
                            media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                        self.send_response(200)
                        self.send_header("Content-Type", media_type)
                        self.send_header("Content-Security-Policy", self._workspace_preview_csp())
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("X-Asset-Mtime-Ns", str(target.stat().st_mtime_ns))
                        self.send_header("Content-Disposition", "inline")
                        self.send_header("Content-Length", str(len(content)))
                        self.end_headers()
                        self.wfile.write(content)
                        return
                if path.startswith("/api/v1/terminal/") and path.endswith("/output"):
                    session = gateway.terminals.get(user["id"], path.split("/")[4]) if user.get("id") else None
                    if session is None:
                        self._json(404, {"error": "terminal not found"})
                        return
                    try:
                        after = max(0, int(query.get("after", ["0"])[0]))
                    except ValueError:
                        after = 0
                    try:
                        wait = min(20.0, max(0.0, float(query.get("wait", ["0"])[0])))
                    except ValueError:
                        wait = 0.0
                    result = session.read_since(after, wait)
                    self._json(200, {
                        "data": base64.b64encode(result["data"]).decode("ascii"),
                        "offset": result["offset"],
                        "closed": result["closed"],
                        "exitCode": result["exitCode"],
                        "dropped": result["dropped"],
                    })
                    return
                if path == "/api/v1/automations":
                    self._json(200, {"data": gateway.registry.list_automations(user["id"])})
                    return
                if path.startswith("/api/v1/automations/"):
                    parts = path.split("/")
                    automation = gateway.registry.get_automation(parts[4], user["id"])
                    if not automation:
                        self._json(404, {"error": "automation not found"})
                        return
                    owner_id = automation.get("user_id") or user.get("id")
                    access = gateway.registry.automation_access(automation["id"], owner_id) if owner_id else {"directories": [], "hosts": []}
                    self._json(200, {"automation": automation,
                                     "runs": gateway.registry.list_automation_runs(automation["id"]),
                                     "access": access})
                    return
                if path == "/api/v1/skills":
                    if not user.get("id"):
                        self._json(404, {"error": "not found"})
                        return
                    self._json(200, {"data": gateway.registry.list_user_skills(user["id"])})
                    return
                if path == "/api/v1/model-config":
                    if not user.get("id"):
                        self._json(404, {"error": "not found"})
                        return
                    providers = [public_provider(row) for row in gateway.registry.list_model_providers(user["id"])]
                    self._json(200, {"providers": providers, "tiers": gateway.registry.user_tiers(user["id"])})
                    return
                if path == "/api/v1/remote-hosts":
                    if not user.get("id"):
                        self._json(404, {"error": "not found"})
                        return
                    self._json(200, {"data": gateway.registry.list_remote_hosts(user["id"])})
                    return
                if path.startswith("/api/v1/automation-runs/"):
                    run = gateway.registry.get_automation_run(path.rsplit("/", 1)[-1])
                    if run and (gateway.registry.get_automation(run["automation_id"], user["id"]) is None): run = None
                    self._json(200 if run else 404, run or {"error": "run not found"})
                    return
                if path.startswith("/api/v1/threads/"):
                    parts = path.split("/")
                    thread_id = parts[4]
                    thread = gateway.registry.get_thread(thread_id)
                    if not thread or (user.get("id") is not None and thread.get("user_id") != user["id"]):
                        self._json(404, {"error": "thread not found"})
                        return
                    if len(parts) == 6 and parts[5] == "delete-preview":
                        try:
                            self._json(200, gateway.supervisor.delete_preview("thread", thread_id, user.get("id")))
                        except ValueError:
                            self._json(404, {"error": "thread not found"})
                        return
                    if len(parts) == 6 and parts[5] == "goal":
                        self._json(200, {"goal": gateway.supervisor.get_goal(thread_id)})
                        return
                    if len(parts) >= 7 and parts[5] == "assets":
                        workspace = Path(thread["workspace"]).resolve()
                        relative = unquote("/".join(parts[6:]))
                        target = (workspace / relative).resolve()
                        if not target.is_relative_to(workspace) or not target.is_file():
                            self._json(404, {"error": "asset unavailable"})
                            return
                        if target.stat().st_size > 25 * 1024 * 1024:
                            self._json(413, {"error": "asset is too large"})
                            return
                        if query.get("view", [""])[0] == "page" and target.suffix.lower() in {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"}:
                            page = render_office_html(target)
                            if page is None:
                                self._json(415, {"error": "preview unavailable"})
                                return
                            content = f"<!doctype html><meta charset=\"utf-8\"><body>{page}</body>".encode()
                            media_type = "text/html; charset=utf-8"
                        else:
                            content = target.read_bytes()
                            media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                        self.send_response(200)
                        self.send_header("Content-Type", media_type)
                        self.send_header("Content-Security-Policy", self._workspace_preview_csp())
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("X-Asset-Mtime-Ns", str(target.stat().st_mtime_ns))
                        self.send_header("Content-Disposition", "inline")
                        self.send_header("Content-Length", str(len(content)))
                        self.end_headers()
                        self.wfile.write(content)
                        return
                    if len(parts) >= 6 and parts[5] == "preview":
                        item_id = query.get("itemId", [""])[0]
                        if not item_id:
                            self._json(400, {"error": "itemId is required"})
                            return
                        try:
                            target = gateway.preview_target(thread, item_id)
                        except Exception as exc:
                            self._json(502, {"error": str(exc)})
                            return
                        if target is None:
                            self._json(404, {"error": "preview target unavailable"})
                            return
                        kind, value = target
                        if len(parts) == 7 and parts[6] == "content" and kind == "file":
                            if Path(value).stat().st_size > 10 * 1024 * 1024:
                                self._json(413, {"error": "preview is too large"})
                                return
                            content = Path(value).read_bytes()
                            self.send_response(200)
                            self.send_header("Content-Type", mimetypes.guess_type(value)[0] or "application/octet-stream")
                            self.send_header("Content-Security-Policy", self._workspace_preview_csp())
                            self.send_header("X-Content-Type-Options", "nosniff")
                            self.send_header("Content-Length", str(len(content)))
                            self.end_headers()
                            self.wfile.write(content)
                        elif len(parts) == 6:
                            media_type = None
                            if kind == "file":
                                relative = Path(value).resolve().relative_to(Path(thread["workspace"]).resolve()).as_posix()
                                url = f"/api/v1/threads/{thread_id}/assets/{quote(relative, safe='/')}"
                                media_type = mimetypes.guess_type(value)[0]
                            else:
                                url = value
                            self._json(200, {"url": url, "kind": kind, "mediaType": media_type})
                        else:
                            self._json(404, {"error": "not found"})
                        return
                    if len(parts) == 6 and parts[5] == "events":
                        try:
                            after = max(0, int(query.get("after", ["0"])[0]))
                            epoch = int(query.get("epoch", ["1"])[0])
                        except ValueError:
                            self._json(400, {"error": "invalid event cursor"})
                            return
                        head = gateway.registry.event_head(thread_id)
                        self._json(200, {"data": gateway.registry.events(thread_id, after, epoch), "streamEpoch": 1, "head": head, "requiresSnapshot": epoch != 1 or after > head})
                        return
                    if len(parts) == 6 and parts[5] == "history":
                        try:
                            runtime = gateway.supervisor._runtime_for_thread(thread) if thread.get("user_id") else gateway.supervisor.runtime
                        except Exception:
                            self._json(503, {"error": "native history unavailable"})
                            return
                        if not runtime or not runtime.healthy() or not thread.get("codex_thread_id"):
                            self._json(503, {"error": "native history unavailable"})
                            return
                        kind = query.get("kind", ["items"])[0]
                        if kind not in {"items", "turns"}:
                            self._json(400, {"error": "kind must be items or turns"})
                            return
                        try:
                            limit = min(200, max(1, int(query.get("limit", ["100"])[0])))
                        except ValueError:
                            self._json(400, {"error": "invalid history limit"})
                            return
                        params = {"threadId": thread["codex_thread_id"], "limit": limit, "sortDirection": "desc"}
                        if query.get("cursor"):
                            params["cursor"] = query["cursor"][0]
                        if kind == "turns":
                            params["itemsView"] = "summary"
                        try:
                            self._json(200, runtime.request(f"thread/{kind}/list", params))
                        except Exception as exc:
                            self._json(502, {"error": str(exc)})
                        return
                    include_events = query.get("includeEvents", ["1"])[0] != "0"
                    result = {"thread": thread, "events": gateway.registry.events(thread_id) if include_events else [],
                              "eventHead": gateway.registry.event_head(thread_id), "streamEpoch": 1,
                              "commands": gateway.registry.history_for_thread(thread_id),
                              "project": gateway.registry.get_project(thread.get("project_id")) if thread.get("project_id") else None}
                    runtime = gateway.supervisor._runtime_for_thread(thread) if thread.get("codex_thread_id") else None
                    if runtime and thread.get("codex_thread_id"):
                        try:
                            result["native"] = runtime.request("thread/read", {"threadId": thread["codex_thread_id"], "includeTurns": False})
                            if result["native"].get("thread", {}).get("status", {}).get("type") == "active":
                                turn = gateway.supervisor.active_turn(thread)
                                result["activeTurnId"] = turn["id"] if turn else None
                        except Exception as exc:
                            result["nativeError"] = str(exc)
                    self._json(200, result)
                    return
                if path == "/api/v1/requests":
                    requests = [item for item in gateway.registry.request_list() if not item.get("thread_id") or (gateway.registry.get_thread(item["thread_id"]) or {}).get("user_id") == user["id"]]
                    data = [request_view(item, gateway.registry.get_thread(item["thread_id"])) for item in requests]
                    self._json(200, {"data": data})
                    return
                if path.startswith("/api/v1/operations/"):
                    operation_id = path.rsplit("/", 1)[-1]
                    operation = gateway.registry.operation(operation_id)
                    if operation and operation.get("thread_id") and (gateway.registry.get_thread(operation["thread_id"]) or {}).get("user_id") != user["id"]:
                        operation = None
                    self._json(200 if operation else 404, operation or {"error": "not found"})
                    return
                if path == "/api/v1/events":
                    self._json(200, {"data": []})
                    return
                if path.startswith("/static/"):
                    asset = path[len("/static/"):]
                    allowed = {"app.css", "app.js", "vendor/marked.min.js", "vendor/purify.min.js", "vendor/lucide.min.js",
                               "vendor/katex/katex.min.css", "vendor/katex/katex.min.js", "vendor/katex/auto-render.min.js",
                               "vendor/xterm/xterm.js", "vendor/xterm/xterm.css", "vendor/xterm/addon-fit.js"}
                    font_asset = asset.startswith("vendor/katex/fonts/") and Path(asset).suffix.lower() in {".woff", ".woff2", ".ttf"}
                    target = (gateway.static_dir / asset).resolve()
                    if (asset not in allowed and not font_asset) or not target.is_relative_to(gateway.static_dir.resolve()) or not target.is_file():
                        self._json(404, {"error": "not found"})
                        return
                    content = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", mimetypes.guess_type(asset)[0] or "application/octet-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                    return
                if path == "/" or path == "/index.html":
                    content = (gateway.static_dir / "index.html").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                    return
                self._json(404, {"error": "not found"})

            def do_POST(self) -> None:
                if not self.path.startswith("/api/v1/webhooks/") and not self._same_origin():
                    self._json(403, {"error": "cross-origin request denied"}, close=True)
                    return
                try:
                    if self.path == "/api/v1/auth/login":
                        body = self._body()
                        username = str(body.get("username", ""))[:64]
                        source = self.client_address[0]
                        if gateway.registry.login_limited(username, source, LOGIN_LIMIT, LOGIN_WINDOW_SECONDS):
                            self._json(429, {"error": "invalid credentials"}, close=True)
                            return
                        account = gateway.registry.get_user_by_username(username)
                        password = str(body.get("password", ""))
                        accepted = bool(account and account.get("status") == "active" and verify_password(password, account["password_hash"]))
                        gateway.registry.record_login_attempt(username, source, accepted)
                        if not accepted:
                            self._json(401, {"error": "invalid credentials"}, close=True)
                            return
                        if needs_rehash(account["password_hash"]):
                            gateway.registry.set_password_hash(account["id"], hash_password(password))
                            account = gateway.registry.get_user(account["id"]) or account
                        token = new_token()
                        gateway.registry.create_session(str(uuid.uuid4()), token_hash(token), account["id"], session_expiry())
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Set-Cookie", f"aicenter_session={token}; Path=/; HttpOnly; SameSite=Lax")
                        payload = json.dumps({"user": public_user(account), "token": token}, ensure_ascii=True).encode()
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers(); self.wfile.write(payload)
                        return
                    if self.path == "/api/v1/auth/logout":
                        token = self.headers.get("Authorization", "")[7:].strip() if self.headers.get("Authorization", "").lower().startswith("bearer ") else ""
                        if not token:
                            for part in self.headers.get("Cookie", "").split(";"):
                                key, _, value = part.strip().partition("=")
                                if key == "aicenter_session": token = value
                        if token: gateway.registry.revoke_session(token_hash(token))
                        self.send_response(204); self.send_header("Set-Cookie", "aicenter_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"); self.end_headers()
                        return
                    if self.path.startswith("/api/v1/webhooks/"):
                        if not gateway.automations:
                            self._json(503, {"error": "automation scheduler unavailable"})
                            return
                        source = self.path[len("/api/v1/webhooks/"):]
                        length = int(self.headers.get("Content-Length", "0"))
                        if length <= 0 or length > MAX_BODY:
                            self._json(413, {"error": "webhook body is empty or too large"})
                            return
                        raw = self.rfile.read(length)
                        external_id, event_key, payload, digest = gateway.webhooks.verify(source, self.headers, raw)
                        runs = gateway.automations.receive_event(source, external_id, event_key, payload, digest)
                        self._json(202, {"source": source, "externalId": external_id,
                                         "runs": [{"id": run["id"], "status": run["status"]} for run in runs]})
                        return
                    user = self._user()
                    if user is None:
                        return
                    path = urlsplit(self.path).path
                    body = self._body(MAX_COMMAND_BODY if path in {"/api/v1/commands", "/commands"} else MAX_ASSET_SAVE_BODY if path.endswith("/asset-save") else MAX_JSON_BODY)
                    if path in ("/api/v1/commands", "/commands"):
                        body.pop("user_id", None)
                        result = gateway.supervisor.submit({**body, "user_id": user["id"]})
                        self._json(202, result)
                        return
                    parts = path.split("/")
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "threads"] and parts[5] == "goal":
                        thread = gateway.registry.get_thread(parts[4])
                        if not thread or thread.get("user_id") != user["id"]: self._json(404, {"error": "thread not found"}); return
                        result = gateway.supervisor.set_goal(parts[4], str(body.get("objective", "")))
                        self._json(200, {"goal": result})
                        return
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "threads"] and parts[5] == "plan-mode":
                        thread = gateway.registry.get_thread(parts[4])
                        if not thread or thread.get("user_id") != user["id"]: self._json(404, {"error": "thread not found"}); return
                        enabled = body.get("enabled")
                        if not isinstance(enabled, bool):
                            raise ValueError("enabled must be a boolean")
                        self._json(200, gateway.supervisor.set_plan_mode(parts[4], enabled))
                        return
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "threads"] and parts[5] == "skills":
                        thread = gateway.registry.get_thread(parts[4])
                        if not thread or thread.get("user_id") != user["id"]: self._json(404, {"error": "thread not found"}); return
                        result = gateway.supervisor.record_skill(
                            parts[4], str(body.get("name", "")), str(body.get("description", "")),
                            str(body.get("instructions", "")),
                        )
                        self._json(201, result)
                        return
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "threads"] and parts[5] == "asset-save":
                        thread = gateway.registry.get_thread(parts[4])
                        if not thread or thread.get("user_id") != user["id"]: self._json(404, {"error": "thread not found"}); return
                        try:
                            result = save_text(Path(thread["workspace"]), str(body.get("path", "")), body.get("content"), body.get("baseMtimeNs"))
                        except FileNotFoundError:
                            self._json(404, {"error": "file not found"})
                            return
                        except FileChanged as exc:
                            self._json(409, {"error": "file changed on disk", "mtimeNs": exc.current_mtime_ns})
                            return
                        except ValueError as exc:
                            self._json(400, {"error": str(exc)})
                            return
                        self._json(200, result)
                        return
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "projects"] and parts[5] == "asset-save":
                        project = gateway.registry.get_project(parts[4], user["id"]) if user.get("id") else None
                        if not project or not project.get("workspace"): self._json(404, {"error": "project not found"}); return
                        try:
                            result = save_text(Path(project["workspace"]), str(body.get("path", "")), body.get("content"), body.get("baseMtimeNs"))
                        except FileNotFoundError:
                            self._json(404, {"error": "file not found"})
                            return
                        except FileChanged as exc:
                            self._json(409, {"error": "file changed on disk", "mtimeNs": exc.current_mtime_ns})
                            return
                        except ValueError as exc:
                            self._json(400, {"error": str(exc)})
                            return
                        self._json(200, result)
                        return
                    if self.path.startswith("/api/v1/threads/") and self.path.endswith("/approval-mode"):
                        thread_id = self.path.split("/")[4]
                        thread = gateway.registry.get_thread(thread_id)
                        if not thread or thread.get("user_id") != user["id"]: self._json(404, {"error": "thread not found"}); return
                        result = gateway.supervisor.set_approval_mode(thread_id, body.get("approval_mode", ""))
                        self._json(200, result)
                        return
                    if self.path == "/api/v1/projects":
                        title = str(body.get("title", "")).strip()
                        if not title:
                            raise ValueError("title is required")
                        project = gateway.registry.create_project(title, user_id=user["id"])
                        gateway.events.broadcast({"kind": "registry/changed"})
                        self._json(201, project)
                        return
                    parts = urlsplit(self.path).path.split("/")
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "projects"] and parts[5] == "archive-chats":
                        project_id = parts[4]
                        if not gateway.registry.get_project(project_id, user["id"]):
                            raise ValueError("project not found")
                        threads = [thread for thread in gateway.registry.list_threads(include_archived=True, user_id=user["id"])["data"] if thread.get("project_id") == project_id and not thread.get("archived")]
                        blocked = next((gateway.supervisor._blocking_status(thread, include_unknown=False) for thread in threads if gateway.supervisor._blocking_status(thread, include_unknown=False)), None)
                        if blocked:
                            raise ConflictError(f"project contains a {blocked} chat")
                        if any(thread.get("automation_id") or thread.get("automation_run_id") for thread in threads):
                            raise ConflictError("project contains an Automation chat that cannot be archived here")
                        results = [gateway.supervisor.archive_thread(thread["id"], True) for thread in threads]
                        self._json(200, {"archived": len(results)})
                        return
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "projects"] and parts[5] == "dirs":
                        if not user.get("id") or not gateway.registry.get_project(parts[4], user["id"]):
                            self._json(404, {"error": "project not found"})
                            return
                        if str(body.get("path", "")).strip():
                            created = gateway.registry.register_existing_directory(user["id"], parts[4], str(body.get("label", "")), str(body.get("path", "")), str(body.get("mode", "rw")))
                        else:
                            created = gateway.registry.create_project_dir(user["id"], parts[4], str(body.get("label", "")), str(body.get("mode", "rw")))
                        self._json(201, created)
                        return
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "projects"] and parts[5] == "terminal":
                        project = gateway.registry.get_project(parts[4], user["id"]) if user.get("id") else None
                        if not project or not project.get("workspace"):
                            self._json(404, {"error": "project not found"})
                            return
                        session = gateway.terminals.open(user["id"], project["id"], Path(project["workspace"]), body.get("cols"), body.get("rows"))
                        self._json(201, {"id": session.id, "projectId": project["id"], "cwd": "/workspace"})
                        return
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "terminal"] and parts[5] in {"input", "resize", "close"}:
                        session = gateway.terminals.get(user["id"], parts[4]) if user.get("id") else None
                        if session is None:
                            self._json(404, {"error": "terminal not found"})
                            return
                        if parts[5] == "input":
                            session.write(str(body.get("data", "")).encode("utf-8"))
                            self._json(200, {"ok": True})
                        elif parts[5] == "resize":
                            session.resize(body.get("cols"), body.get("rows"))
                            self._json(200, {"ok": True})
                        else:
                            gateway.terminals.end(user["id"], parts[4])
                            self._json(200, {"closed": True})
                        return
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "threads"] and parts[5] in {"archive", "unarchive"}:
                        thread = gateway.registry.get_thread(parts[4], user.get("id")) if user.get("id") else gateway.registry.get_thread(parts[4])
                        if not thread:
                            self._json(404, {"error": "thread not found"})
                            return
                        result = gateway.supervisor.archive_thread(parts[4], parts[5] == "archive")
                        self._json(200, result)
                        return
                    if path == "/api/v1/skills":
                        if not user.get("id"):
                            raise ValueError("user skills require an account")
                        self._json(201, gateway.registry.create_user_skill(user["id"], str(body.get("name", "")), str(body.get("description", "")), str(body.get("instructions", "")), gateway.root))
                        return
                    if path == "/api/v1/model-providers/discover":
                        if not user.get("id") or gateway.secrets is None:
                            raise ValueError("model configuration is unavailable")
                        self._json(200, list_remote_models(str(body.get("base_url", "")), body.get("secret")))
                        return
                    if path == "/api/v1/model-providers":
                        if not user.get("id") or gateway.secrets is None:
                            raise ValueError("model configuration is unavailable")
                        self._json(201, save_user_provider(gateway.registry, gateway.secrets, user["id"], body))
                        return
                    if path == "/api/v1/model-providers/batch":
                        if not user.get("id") or gateway.secrets is None:
                            raise ValueError("model configuration is unavailable")
                        self._json(201, save_selected_models(gateway.registry, gateway.secrets, user["id"], body))
                        return
                    if len(parts) == 5 and parts[:4] == ["", "api", "v1", "model-providers"]:
                        if not user.get("id") or gateway.secrets is None:
                            raise ValueError("model configuration is unavailable")
                        self._json(200, save_user_provider(gateway.registry, gateway.secrets, user["id"], body, parts[4]))
                        return
                    if path == "/api/v1/model-tiers":
                        if not user.get("id"):
                            raise ValueError("model configuration is unavailable")
                        self._json(200, {"tiers": save_user_tiers(gateway.registry, user["id"], body)})
                        return
                    if path == "/api/v1/remote-hosts":
                        if not user.get("id"):
                            raise ValueError("remote hosts require an account")
                        self._json(201, gateway.registry.create_remote_host(user["id"], **validate_remote_host(body)))
                        return
                    if self.path == "/api/v1/automations":
                        if not gateway.automations:
                            self._json(503, {"error": "automation scheduler unavailable"})
                            return
                        body.pop("user_id", None)
                        self._json(201, gateway.automations.create({**body, "user_id": user["id"]}))
                        return
                    if self.path.startswith("/api/v1/automations/"):
                        if not gateway.automations:
                            self._json(503, {"error": "automation scheduler unavailable"})
                            return
                        parts = self.path.split("/")
                        owner_id = user.get("id")
                        if owner_id and not gateway.registry.get_automation(parts[4], owner_id):
                            self._json(404, {"error": "automation not found"})
                            return
                        if len(parts) == 6 and parts[5] == "run":
                            result = gateway.automations.run_now(parts[4], user_id=owner_id)
                            self._json(202 if result["status"] == "accepted" else 409, result)
                            return
                        if len(parts) == 6 and parts[5] == "enabled":
                            self._json(200, gateway.automations.set_enabled(parts[4], body.get("enabled"), user_id=owner_id))
                            return
                        if len(parts) == 6 and parts[5] == "archive":
                            self._json(200, gateway.automations.archive(parts[4], user_id=owner_id))
                            return
                        if len(parts) == 6 and parts[5] == "access":
                            if not owner_id:
                                raise ValueError("directory and host allowlists require an account")
                            updated = gateway.automations.bind_access(parts[4], owner_id, body.get("directories") or [], body.get("hosts") or [])
                            self._json(200, {"automation": updated, "access": gateway.registry.automation_access(updated["id"], owner_id)})
                            return
                    if self.path.startswith("/api/v1/commands/") and self.path.endswith("/disposition"):
                        command_id = self.path.split("/")[4]
                        command = gateway.registry.get_command(command_id)
                        if user.get("id"):
                            thread = gateway.registry.get_thread(command["thread_id"], user["id"]) if command and command.get("thread_id") else None
                            if not thread:
                                self._json(404, {"error": "not found"})
                                return
                        self._json(200, gateway.supervisor.disposition(command_id, body))
                        return
                    if self.path.startswith("/api/v1/threads/") and self.path.endswith("/children"):
                        thread_id = self.path.split("/")[4]
                        if user.get("id") and not gateway.registry.get_thread(thread_id, user["id"]):
                            self._json(404, {"error": "thread not found"})
                            return
                        self._json(202, gateway.supervisor.create_child(thread_id, body))
                        return
                    if self.path.startswith("/api/v1/threads/") and self.path.endswith("/cancel"):
                        thread_id = self.path.split("/")[4]
                        if user.get("id") and not gateway.registry.get_thread(thread_id, user["id"]):
                            self._json(404, {"error": "thread not found"})
                            return
                        self._json(200, gateway.supervisor.cancel_parent(thread_id))
                        return
                    if self.path.startswith("/api/v1/threads/") and self.path.endswith("/interrupt"):
                        thread_id = self.path.split("/")[4]
                        if user.get("id") and not gateway.registry.get_thread(thread_id, user["id"]):
                            self._json(404, {"error": "thread not found"})
                            return
                        self._json(202, gateway.supervisor.interrupt(thread_id, body))
                        return
                    if self.path.startswith("/api/v1/requests/") and self.path.endswith(("/resolve", "/response")):
                        pending_id = self.path.split("/")[4]
                        pending = gateway.registry.pending(pending_id)
                        pending_thread = gateway.registry.get_thread(pending["thread_id"]) if pending and pending.get("thread_id") else None
                        if not pending or (user.get("id") and (not pending_thread or pending_thread.get("user_id") != user["id"])):
                            raise ValueError("request not found")
                        if pending_thread and pending_thread.get("user_id"):
                            runtime = gateway.supervisor.runtimes.get(pending_thread["user_id"])
                        else:
                            runtime = gateway.supervisor.runtime
                        if not runtime or not runtime.healthy() or runtime.runtime_id != pending["runtime_id"]:
                            gateway.registry.finish_pending(pending_id, "expired")
                            self._json(409, {"error": "the original runtime request is no longer available"})
                            return
                        result = response_for(pending, pending_thread, body.get("action", ""), body.get("content"))
                        claimed = gateway.registry.claim_pending(pending_id, result, runtime.runtime_id)
                        if not claimed:
                            self._json(409, {"error": "request was already answered"})
                            return
                        gateway.events.broadcast({"kind": "request/changed", "request": claimed})
                        try:
                            runtime.resolve_server_request(pending["native_id"], result)
                        except Exception:
                            gateway.registry.finish_pending(pending_id, "delivery_failed")
                            raise
                        self._json(200, claimed)
                        return
                    if self.path == "/api/v1/remote/operations":
                        if user.get("id"):
                            host = gateway.registry.get_remote_host_by_label(user["id"], str(body.get("host", "")))
                            if not host or host.get("status") != "active":
                                raise ValueError("host is not registered")
                            if body.get("operation") not in host["allowed_operations"]:
                                raise PermissionError("operation is outside the registered host allowlist")
                            if body.get("threadId") and not gateway.registry.get_thread(body["threadId"], user["id"]):
                                self._json(404, {"error": "thread not found"})
                                return
                            if str(body.get("host")) not in gateway.remote.allowed_hosts:
                                raise PermissionError("host connector is not available on this server")
                        self._json(202, gateway.remote.create(body["host"], body["operation"], body.get("parameters", {}), body.get("threadId")))
                        return
                    if self.path.startswith("/api/v1/remote/operations/") and self.path.endswith("/approve"):
                        operation_id = self.path.split("/")[5]
                        operation = gateway.registry.operation(operation_id)
                        if user.get("id"):
                            thread = gateway.registry.get_thread(operation["thread_id"], user["id"]) if operation and operation.get("thread_id") else None
                            if not thread:
                                self._json(404, {"error": "not found"})
                                return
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
                        payload = {key: value for key, value in body.items() if key != "user_id"}
                        payload.update({"text": text, "source": "voice", "related_voice_id": voice_id, "user_id": user.get("id")})
                        result = gateway.supervisor.submit(payload)
                        gateway.registry.update_voice(voice_id, transcript=text, status="submitted", command_id=result["id"])
                        self._json(202, result)
                        return
                    self._json(404, {"error": "not found"})
                except RequestBodyTooLarge:
                    self._json(413, {"error": "request body is too large"}, close=True)
                except ConflictError as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, KeyError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except PermissionError as exc:
                    self._json(403, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})

            def do_PATCH(self) -> None:
                if not self._same_origin():
                    self._json(403, {"error": "cross-origin request denied"}, close=True)
                    return
                user = self._user()
                if user is None:
                    return
                try:
                    body = self._body()
                    path = urlsplit(self.path).path
                    parts = path.split("/")
                    if len(parts) == 5 and parts[:4] == ["", "api", "v1", "projects"]:
                        project_id = parts[4]
                        if not gateway.registry.get_project(project_id, user["id"]):
                            self._json(404, {"error": "project not found"}); return
                        project = gateway.registry.update_project(project_id, str(body.get("title", "")))
                        if not project:
                            self._json(404, {"error": "project not found"})
                            return
                        gateway.events.broadcast({"kind": "registry/changed"})
                        self._json(200, project)
                        return
                    if len(parts) == 5 and parts[:4] == ["", "api", "v1", "threads"]:
                        thread_id = parts[4]
                        thread = gateway.registry.get_thread(thread_id)
                        if not thread or thread.get("user_id") != user["id"]:
                            self._json(404, {"error": "thread not found"})
                            return
                        if "title" in body:
                            thread = gateway.supervisor.rename_thread(thread_id, str(body["title"]))
                        if "project_id" in body:
                            thread = gateway.supervisor.move_thread(thread_id, body.get("project_id"))
                        if "plan_mode" in body:
                            if not isinstance(body["plan_mode"], bool):
                                raise ValueError("plan_mode must be a boolean")
                            thread = gateway.supervisor.set_plan_mode(thread_id, body["plan_mode"])
                        self._json(200, thread)
                        return
                    self._json(404, {"error": "not found"})
                except RequestBodyTooLarge:
                    self._json(413, {"error": "request body is too large"}, close=True)
                except ConflictError as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, KeyError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})

            def do_DELETE(self) -> None:
                if not self._same_origin():
                    self._json(403, {"error": "cross-origin request denied"}, close=True)
                    return
                user = self._user()
                if user is None:
                    return
                parsed = urlsplit(self.path)
                parts = parsed.path.split("/")
                if len(parts) == 5 and parts[:4] == ["", "api", "v1", "model-providers"]:
                    if not user.get("id") or gateway.secrets is None:
                        self._json(404, {"error": "not found"})
                        return
                    try:
                        deleted = delete_user_provider(gateway.registry, gateway.secrets, user["id"], parts[4])
                    except ValueError as exc:
                        status = 409 if "某一档" in str(exc) else 404 if "not found" in str(exc) else 400
                        self._json(status, {"error": str(exc)})
                        return
                    self._json(200, deleted)
                    return
                if len(parts) == 5 and parts[:4] == ["", "api", "v1", "skills"]:
                    if not user.get("id"):
                        self._json(404, {"error": "not found"})
                        return
                    deleted_skill = gateway.registry.delete_user_skill(user["id"], unquote(parts[4]), gateway.root)
                    if not deleted_skill:
                        self._json(404, {"error": "not found"})
                        return
                    self._json(200, deleted_skill)
                    return
                if len(parts) == 5 and parts[:4] == ["", "api", "v1", "projects"]:
                    if not gateway.registry.get_project(parts[4], user["id"]): self._json(404, {"error": "project not found"}); return
                    if gateway.registry.project_delete_blocked(parts[4]):
                        self._json(409, {"error": "project is referenced by an active or unknown Automation"})
                        return
                    permanent = parse_qs(parsed.query).get("permanent", ["0"])[0] == "1"
                    try:
                        project = gateway.supervisor.delete_project(parts[4]) if permanent else gateway.registry.remove_project(parts[4])
                    except ValueError as exc:
                        status = 409 if "active or unknown" in str(exc) else 400
                        self._json(status, {"error": str(exc)})
                        return
                    if not project:
                        self._json(404, {"error": "project not found"})
                        return
                    gateway.events.broadcast({"kind": "registry/changed"})
                    self._json(200, {"removed": not permanent, "deleted": permanent, "projectId": parts[4]})
                    return
                if len(parts) == 6 and parts[:4] == ["", "api", "v1", "threads"] and parts[5] == "goal":
                    if not gateway.registry.get_thread(parts[4]) or gateway.registry.get_thread(parts[4]).get("user_id") != user["id"]: self._json(404, {"error": "thread not found"}); return
                    try:
                        self._json(200, gateway.supervisor.clear_goal(parts[4]))
                    except ValueError as exc:
                        self._json(404, {"error": str(exc)})
                    return
                if len(parts) == 5 and parts[:4] == ["", "api", "v1", "threads"]:
                    if not gateway.registry.get_thread(parts[4]) or gateway.registry.get_thread(parts[4]).get("user_id") != user["id"]: self._json(404, {"error": "thread not found"}); return
                    try:
                        deleted = gateway.supervisor.delete_thread(parts[4])
                        self._json(200, {"deleted": True, "threadId": deleted["id"]})
                    except ConflictError as exc:
                        self._json(409, {"error": str(exc)})
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                    except Exception as exc:
                        self._json(500, {"error": str(exc)})
                    return
                self._json(404, {"error": "not found"})

            def do_OPTIONS(self) -> None:
                if not self._same_origin():
                    self._json(403, {"error": "cross-origin request denied"})
                    return
                self.send_response(204)
                self.end_headers()

            def do_CONNECT(self) -> None:
                self._json(405, {"error": "unsupported"})

            def _websocket(self) -> None:
                if not self._same_origin():
                    self._json(403, {"error": "cross-origin request denied"})
                    return
                user = self._user()
                if user is None:
                    return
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
                gateway.events.add(sock, user.get("id"))
                def read_exact(size: int) -> bytes:
                    data = b""
                    while len(data) < size:
                        chunk = sock.recv(size - len(data))
                        if not chunk:
                            raise ConnectionError("websocket closed")
                        data += chunk
                    return data
                try:
                    while True:
                        try:
                            header = read_exact(2)
                        except socket.timeout:
                            continue
                        length = header[1] & 0x7f
                        if length == 126:
                            length = int.from_bytes(read_exact(2), "big")
                        elif length == 127:
                            length = int.from_bytes(read_exact(8), "big")
                        if length > 65536:
                            break
                        if header[1] & 0x80:
                            mask = read_exact(4)
                            payload = read_exact(length)
                            payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
                        else:
                            payload = read_exact(length)
                        opcode = header[0] & 0x0f
                        if opcode == 8:
                            break
                        if opcode != 1:
                            continue
                        try:
                            action = json.loads(payload)
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if action.get("type") == "subscribe":
                            thread_id = action.get("threadId")
                            if isinstance(thread_id, str) and gateway.registry.get_thread(thread_id):
                                gateway.events.subscribe(sock, thread_id, max(0, int(action.get("after", 0))), gateway.registry)
                        elif action.get("type") == "unsubscribe":
                            with gateway.events._lock:
                                client = gateway.events._clients.get(sock)
                                if client:
                                    client["thread_id"] = None
                except (ConnectionError, OSError, ValueError):
                    pass
                finally:
                    gateway.events.remove(sock)

        server = ThreadingHTTPServer((host, port), Handler)
        return server
