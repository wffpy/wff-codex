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
from .preview import item_target
from .requests import can_accept
from .requests import response_for
from .requests import rejection_action
from .storage import Registry
from .supervisor import ConflictError, Supervisor
from .webhooks import MAX_BODY, WebhookVerifier
from .auth import new_token, public_user, token_hash, session_expiry, verify_password

MAX_JSON_BODY = 2 * 1024 * 1024
MAX_COMMAND_BODY = 48 * 1024 * 1024


class RequestBodyTooLarge(Exception):
    pass


class EventHub:
    def __init__(self):
        self._lock = threading.Lock()
        self._clients: dict[socket.socket, dict[str, Any]] = {}

    def add(self, sock: socket.socket) -> None:
        with self._lock:
            self._clients[sock] = {"thread_id": None, "seen": 0, "buffering": False, "buffer": [], "send_lock": threading.Lock()}

    def remove(self, sock: socket.socket) -> None:
        with self._lock:
            self._clients.pop(sock, None)

    def subscribe(self, sock: socket.socket, thread_id: str, after: int, registry: Registry) -> None:
        with self._lock:
            client = self._clients.get(sock)
            if client is None:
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
        with self._lock:
            clients = tuple(self._clients.items())
            for _, client in clients:
                if event.get("threadId") and event["threadId"] == client["thread_id"] and client["buffering"]:
                    client["buffer"].append(event)
        for sock, client in clients:
            if event.get("threadId") and client["thread_id"] != event["threadId"]:
                continue
            if event.get("threadId") and client["buffering"]:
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
        self.events = EventHub()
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
        session = self.registry.get_session(token_hash(token))
        if not session:
            return None
        user = self.registry.get_user(session["user_id"])
        return user if user and user.get("status") == "active" else None

    def preview_target(self, thread: dict[str, Any], item_id: str) -> tuple[str, str] | None:
        if not self.supervisor.runtime or not thread.get("codex_thread_id"):
            return None
        cursor = None
        for _ in range(5):
            params = {"threadId": thread["codex_thread_id"], "limit": 200, "sortDirection": "desc"}
            if cursor:
                params["cursor"] = cursor
            page = self.supervisor.runtime.request("thread/items/list", params)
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
                    self._json(200, {
                        "ok": True,
                        "version": __version__,
                        "runtime": gateway.supervisor.runtime is not None and gateway.supervisor.runtime.healthy(),
                        "runtimeError": gateway.supervisor.runtime_error or (gateway.supervisor.runtime._reader_error if gateway.supervisor.runtime else None),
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
                if path == "/api/v1/automations":
                    self._json(200, {"data": gateway.registry.list_automations(user["id"])})
                    return
                if path.startswith("/api/v1/automations/"):
                    parts = path.split("/")
                    automation = gateway.registry.get_automation(parts[4], user["id"])
                    if not automation:
                        self._json(404, {"error": "automation not found"})
                        return
                    self._json(200, {"automation": automation,
                                     "runs": gateway.registry.list_automation_runs(automation["id"])})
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
                    if len(parts) == 6 and parts[5] == "goal":
                        self._json(200, {"goal": gateway.supervisor.get_goal(thread_id)})
                        return
                    if len(parts) >= 7 and parts[5] == "assets":
                        workspace = Path(thread["workspace"]).resolve()
                        relative = unquote("/".join(parts[6:]))
                        target = (workspace / relative).resolve()
                        allowed_suffixes = {".html", ".htm", ".css", ".js", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".woff", ".woff2", ".ttf", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".txt", ".md", ".json", ".zip"}
                        if not target.is_relative_to(workspace) or not target.is_file() or target.suffix.lower() not in allowed_suffixes:
                            self._json(404, {"error": "asset unavailable"})
                            return
                        if target.stat().st_size > 10 * 1024 * 1024:
                            self._json(413, {"error": "asset is too large"})
                            return
                        content = target.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", mimetypes.guess_type(str(target))[0] or "application/octet-stream")
                        self.send_header("Content-Security-Policy", self._workspace_preview_csp())
                        self.send_header("X-Content-Type-Options", "nosniff")
                        if relative.startswith("attachments/") and target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(target.name)}")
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
                        if not gateway.supervisor.runtime or not thread.get("codex_thread_id"):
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
                            self._json(200, gateway.supervisor.runtime.request(f"thread/{kind}/list", params))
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
                               "vendor/katex/katex.min.css", "vendor/katex/katex.min.js", "vendor/katex/auto-render.min.js"}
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
                        account = gateway.registry.get_user_by_username(str(body.get("username", "")))
                        if not account or account.get("status") != "active" or not verify_password(str(body.get("password", "")), account["password_hash"]):
                            self._json(401, {"error": "invalid credentials"}, close=True)
                            return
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
                    user = self._user()
                    if user is None:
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
                    path = urlsplit(self.path).path
                    body = self._body(MAX_COMMAND_BODY if path in {"/api/v1/commands", "/commands"} else MAX_JSON_BODY)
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
                        if any(thread["status"] == "running" for thread in threads):
                            raise ConflictError("project contains a running chat")
                        if any(thread.get("automation_id") or thread.get("automation_run_id") for thread in threads):
                            raise ConflictError("project contains an Automation chat that cannot be archived here")
                        results = [gateway.supervisor.archive_thread(thread["id"], True) for thread in threads]
                        self._json(200, {"archived": len(results)})
                        return
                    if len(parts) == 6 and parts[:4] == ["", "api", "v1", "threads"] and parts[5] in {"archive", "unarchive"}:
                        result = gateway.supervisor.archive_thread(parts[4], parts[5] == "archive")
                        self._json(200, result)
                        return
                    if self.path == "/api/v1/automations":
                        if not gateway.automations:
                            self._json(503, {"error": "automation scheduler unavailable"})
                            return
                        self._json(201, gateway.automations.create({**body, "user_id": user["id"]}))
                        return
                    if self.path.startswith("/api/v1/automations/"):
                        if not gateway.automations:
                            self._json(503, {"error": "automation scheduler unavailable"})
                            return
                        parts = self.path.split("/")
                        if len(parts) == 6 and parts[5] == "run":
                            result = gateway.automations.run_now(parts[4])
                            self._json(202 if result["status"] == "accepted" else 409, result)
                            return
                        if len(parts) == 6 and parts[5] == "enabled":
                            self._json(200, gateway.automations.set_enabled(parts[4], body.get("enabled")))
                            return
                        if len(parts) == 6 and parts[5] == "archive":
                            self._json(200, gateway.automations.archive(parts[4]))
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
                    if self.path.startswith("/api/v1/threads/") and self.path.endswith("/interrupt"):
                        thread_id = self.path.split("/")[4]
                        self._json(202, gateway.supervisor.interrupt(thread_id, body))
                        return
                    if self.path.startswith("/api/v1/requests/") and self.path.endswith(("/resolve", "/response")):
                        pending_id = self.path.split("/")[4]
                        pending = gateway.registry.pending(pending_id)
                        if not pending:
                            raise ValueError("request not found")
                        runtime = gateway.supervisor.runtime
                        if not runtime or not runtime.healthy() or runtime.runtime_id != pending["runtime_id"]:
                            gateway.registry.finish_pending(pending_id, "expired")
                            self._json(409, {"error": "the original runtime request is no longer available"})
                            return
                        result = response_for(pending, gateway.registry.get_thread(pending["thread_id"]) if pending["thread_id"] else None, body.get("action", ""), body.get("content"))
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
                if len(parts) == 5 and parts[:4] == ["", "api", "v1", "projects"]:
                    if not gateway.registry.get_project(parts[4], user["id"]): self._json(404, {"error": "project not found"}); return
                    permanent = parse_qs(parsed.query).get("permanent", ["0"])[0] == "1"
                    project = gateway.supervisor.delete_project(parts[4]) if permanent else gateway.registry.remove_project(parts[4])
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
                gateway.events.add(sock)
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
