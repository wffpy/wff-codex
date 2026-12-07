"""Command queue, idempotency, runtime mapping, and reconciliation."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .app_server import AppServerError, Runtime
from .profiles import get_profile


class ConflictError(ValueError):
    pass


class Supervisor:
    def __init__(self, registry: Any, root: Path, codex_bin: str, max_turns: int = 4, broadcast: Callable[[dict[str, Any]], None] | None = None):
        self.registry = registry
        self.root = root
        self.codex_bin = codex_bin
        self.max_turns = max(1, max_turns)
        self.broadcast = broadcast or (lambda _: None)
        self.runtime: Runtime | None = None
        self.runtime_error: str | None = None
        self._thread_locks: dict[str, threading.Lock] = {}
        self._global = threading.RLock()
        self._slots = threading.BoundedSemaphore(self.max_turns)

    def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.runtime = Runtime(self.codex_bin, self.root / "codex" / "default", self.registry, self._on_event, self._on_request)
        try:
            self.runtime.start()
            self.runtime_error = None
        except Exception as exc:
            # The Gateway remains usable for registry/queue inspection when Codex
            # is not installed. Commands fail before any native RPC is sent and
            # are not retried automatically.
            self.runtime_error = (
                f"{exc} (codex_bin={self.codex_bin}, "
                f"codex_home={self.root / 'codex' / 'default'})"
            )
            self.runtime = None

    def stop(self) -> None:
        if self.runtime:
            self.runtime.stop()

    def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        command_id = payload.get("id")
        if command_id:
            existing = self.registry.find_command(command_id)
            if existing:
                fingerprint = self._fingerprint(payload)
                if existing["text"] != payload.get("text") or (payload.get("thread_id") is not None and existing["thread_id"] != payload.get("thread_id")) or existing["profile"] != payload.get("profile", "code") or existing["mode"] != payload.get("mode", "start"):
                    raise ConflictError("command id already exists with different frozen content")
                return existing
        text = str(payload.get("text", "")).strip()
        if not text:
            raise ValueError("text is required")
        profile = get_profile(payload.get("profile"))
        thread_id = payload.get("thread_id")
        if thread_id and not self.registry.get_thread(thread_id):
            raise ValueError("thread not found")
        if not thread_id:
            thread_id = str(uuid.uuid4())
            project_id = payload.get("project_id")
            if project_id and not self.registry.get_project(project_id):
                raise ValueError("project not found")
            title = text[:48].replace("\n", " ").strip() or "New chat"
            self.registry.create_thread(str(self.root / "workspaces" / thread_id), profile.name, thread_id=thread_id, title=title, project_id=project_id)
        else:
            existing_thread = self.registry.get_thread(thread_id)
            project_id = payload.get("project_id")
            if project_id and not self.registry.get_project(project_id):
                raise ValueError("project not found")
            if existing_thread and existing_thread["title"] == "New chat":
                self.registry.update_thread(thread_id, title=text[:48].replace("\n", " ").strip() or "New chat")
        command = self.registry.create_command({**payload, "profile": profile.name, "thread_id": thread_id})
        self._dispatch_async(command["id"])
        return self.registry.get_command(command["id"])  # type: ignore[return-value]

    def _dispatch_async(self, command_id: str) -> None:
        threading.Thread(target=self.dispatch, args=(command_id,), daemon=True).start()

    def dispatch(self, command_id: str) -> dict[str, Any] | None:
        command = self.registry.get_command(command_id)
        if not command or command["status"] not in {"queued", "reconcile"}:
            return command
        sent_to_native = False
        try:
            profile = get_profile(command["profile"])
            thread = self._ensure_thread(command, profile)
            lock = self._thread_locks.setdefault(thread["id"], threading.Lock())
            with lock, self._slots:
                self.registry.update_command(command_id, status="dispatching", thread_id=thread["id"], attempts=command["attempts"] + 1)
                if not self.runtime:
                    raise AppServerError("app-server runtime is unavailable")
                native_thread_id = thread.get("codex_thread_id")
                if not native_thread_id:
                    raise AppServerError("thread mapping is unavailable")
                self.registry.update_thread(thread["id"], status="running")
                if command["mode"] == "steer":
                    params = {"threadId": native_thread_id, "expectedTurnId": command["expected_turn_id"], "input": [{"type": "text", "text": command["text"]}], "clientUserMessageId": command["id"]}
                    sent_to_native = True
                    response = self.runtime.request("turn/steer", params)
                    native_turn_id = response.get("turnId")
                else:
                    params = profile.turn_params(native_thread_id, command["text"], thread["workspace"])
                    params["clientUserMessageId"] = command["id"]
                    sent_to_native = True
                    response = self.runtime.request("turn/start", params)
                    native_turn_id = response.get("turn", {}).get("id") or response.get("turnId")
                self.registry.update_command(command_id, status="submitted", native_turn_id=native_turn_id)
                self._emit(thread["id"], "command/submitted", {"command": self.registry.get_command(command_id), "native": response})
        except Exception as exc:
            # If an RPC may have reached Codex, the only safe business outcome is unknown.
            status = "unknown" if sent_to_native else "failed"
            self.registry.update_command(command_id, status=status, error=str(exc))
            if command and command.get("thread_id"):
                self._emit(command["thread_id"], "command/status", {"commandId": command_id, "status": status, "error": str(exc)})
        return self.registry.get_command(command_id)

    def _ensure_thread(self, command: dict[str, Any], profile: Any) -> dict[str, Any]:
        if command.get("thread_id"):
            thread = self.registry.get_thread(command["thread_id"])
            if thread:
                if not thread.get("codex_thread_id"):
                    self._start_native_thread(thread, profile)
                else:
                    self._resume_native_thread(thread, profile)
                return self.registry.get_thread(thread["id"])  # type: ignore[return-value]
        thread_id = command.get("thread_id") or self.registry.create_thread(str(self.root / "workspaces" / command["id"]), profile.name)["id"]
        thread = self.registry.get_thread(thread_id)
        if not thread:
            thread = self.registry.create_thread(str(self.root / "workspaces" / thread_id), profile.name, thread_id=thread_id)
        Path(thread["workspace"]).mkdir(parents=True, exist_ok=True)
        # Persist the business mapping before the native RPC.  If App Server is
        # unavailable or the RPC result is unknown, the command still points to
        # the allocated workspace for audit and disposition.
        self.registry.update_command(command["id"], thread_id=thread_id)
        self._start_native_thread(thread, profile)
        return self.registry.get_thread(thread_id)  # type: ignore[return-value]

    def _start_native_thread(self, thread: dict[str, Any], profile: Any) -> None:
        if not self.runtime:
            raise AppServerError("app-server runtime is unavailable")
        response = self.runtime.request("thread/start", profile.thread_params(thread["workspace"]))
        native_thread_id = response.get("thread", {}).get("id")
        if not native_thread_id:
            raise AppServerError("thread/start did not return a thread id")
        effective = {key: response.get(key) for key in ("cwd", "approvalPolicy", "approvalsReviewer", "sandbox", "activePermissionProfile")}
        if response.get("cwd") and Path(response["cwd"]).resolve() != Path(thread["workspace"]).resolve():
            raise AppServerError("app-server returned a different cwd")
        self.registry.update_thread(thread["id"], codex_thread_id=native_thread_id, status="idle")
        self.registry.audit("thread", thread["id"], "native_started", {"nativeThreadId": native_thread_id, "effective": effective})

    def _resume_native_thread(self, thread: dict[str, Any], profile: Any) -> None:
        if not self.runtime or not thread.get("codex_thread_id"):
            raise AppServerError("thread mapping is unavailable")
        response = self.runtime.request("thread/resume", {
            "threadId": thread["codex_thread_id"],
            "cwd": thread["workspace"],
            "excludeTurns": True,
            "sandbox": profile.sandbox,
            "approvalPolicy": profile.approval_policy,
            "approvalsReviewer": profile.approvals_reviewer,
        })
        returned_cwd = response.get("cwd")
        if returned_cwd and Path(returned_cwd).resolve() != Path(thread["workspace"]).resolve():
            raise AppServerError("thread/resume returned a different cwd")
        self.registry.update_thread(thread["id"], status="idle")
        self.registry.audit("thread", thread["id"], "native_resumed", {"nativeThreadId": thread["codex_thread_id"]})

    def reconcile(self, command_id: str) -> dict[str, Any] | None:
        command = self.registry.get_command(command_id)
        if not command or command["status"] != "unknown":
            return command
        thread = self.registry.get_thread(command.get("thread_id")) if command.get("thread_id") else None
        if not thread or not thread.get("codex_thread_id") or not self.runtime:
            return self.registry.update_command(command_id, status="unknown", error="reconciliation evidence unavailable")
        try:
            response = self.runtime.request("thread/read", {"threadId": thread["codex_thread_id"], "includeTurns": True})
            self.registry.audit("command", command_id, "reconciled", response)
            return self.registry.update_command(command_id, status="submitted", error=None)
        except Exception as exc:
            return self.registry.update_command(command_id, error=str(exc))

    def disposition(self, command_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        command = self.registry.get_command(command_id)
        if not command or command["status"] != "unknown":
            raise ValueError("only unknown commands accept disposition")
        action = payload.get("action")
        if action == "reconcile":
            return self.reconcile(command_id)
        if action == "abandon":
            self.registry.audit("command", command_id, "abandoned", payload)
            return self.registry.update_command(command_id, status="abandoned")
        if action == "link":
            linked = payload.get("linked_command_id")
            linked_command = self.registry.get_command(linked) if linked else None
            if not linked_command:
                raise ValueError("linked_command_id must identify an existing command")
            self.registry.update_command(linked, related_command_id=command_id)
            self.registry.audit("command", command_id, "linked", {"linkedCommandId": linked})
            return self.registry.get_command(command_id)
        raise ValueError("action must be reconcile, link, or abandon")

    def create_child(self, parent_thread_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        parent = self.registry.get_thread(parent_thread_id)
        if not parent:
            raise ValueError("parent thread not found")
        profile = get_profile(payload.get("profile") or parent["profile"])
        child_id = str(__import__("uuid").uuid4())
        child = self.registry.create_thread(str(self.root / "workspaces" / child_id), profile.name, runtime_group=parent["runtime_group"], parent_thread_id=parent_thread_id, thread_id=child_id)
        self.registry.link_child(parent_thread_id, child_id)
        if self.runtime and parent.get("codex_thread_id"):
            try:
                response = self.runtime.request("thread/fork", {"threadId": parent["codex_thread_id"], "cwd": child["workspace"], "ephemeral": False, "excludeTurns": True})
                native = response.get("thread", {}).get("id")
                if native:
                    self.registry.update_thread(child_id, codex_thread_id=native, status="idle")
            except Exception as exc:
                self.registry.update_thread(child_id, status="unknown")
                self.registry.audit("thread", child_id, "fork_unknown", {"error": str(exc)})
        if payload.get("text"):
            command = self.submit({"text": payload["text"], "thread_id": child_id, "profile": profile.name, "source": "subtask"})
        else:
            command = None
        return {"thread": self.registry.get_thread(child_id), "command": command}

    def cancel_parent(self, parent_thread_id: str, timeout: float = 10) -> dict[str, Any]:
        children = self.registry.children(parent_thread_id)
        unresolved = []
        for child in children:
            thread = self.registry.get_thread(child["child_thread_id"])
            if thread and thread.get("codex_thread_id") and self.runtime:
                try:
                    active = next((command for command in self.registry.commands_for_thread(thread["id"]) if command.get("native_turn_id") and command["status"] in {"submitted", "dispatching"}), None)
                    if active:
                        self.runtime.request("turn/interrupt", {"threadId": thread["codex_thread_id"], "turnId": active["native_turn_id"]}, timeout=timeout)
                    self.registry.update_child(thread["id"], "cancelled")
                except Exception:
                    self.registry.update_child(thread["id"], "cancel_unknown")
                    unresolved.append(thread["id"])
            else:
                self.registry.update_child(child["child_thread_id"], "cancel_unknown")
                unresolved.append(child["child_thread_id"])
        return {"parentThreadId": parent_thread_id, "children": self.registry.children(parent_thread_id), "unresolved": unresolved}

    def _emit(self, thread_id: str, kind: str, payload: Any) -> None:
        event = self.registry.append_event(thread_id, kind, payload)
        self.broadcast(event)

    def _on_event(self, message: dict[str, Any]) -> None:
        params = message.get("params") or {}
        native_thread_id = params.get("threadId") or params.get("thread", {}).get("id")
        thread_id = None
        if native_thread_id:
            for candidate in self.registry.list_threads()["data"]:
                if candidate.get("codex_thread_id") == native_thread_id:
                    thread_id = candidate["id"]
                    break
        method = message.get("method", "")
        if thread_id and method in {"turn/started", "turn/started"}:
            self.registry.update_thread(thread_id, status="running")
        elif thread_id and method in {"turn/completed", "turn/failed", "turn/aborted", "turn/interrupted"}:
            self.registry.update_thread(thread_id, status="idle")
        event = {"kind": "native", "payload": message}
        if thread_id:
            event = self.registry.append_event(thread_id, message.get("method", "native"), message)
        self.broadcast(event)

    def _on_request(self, runtime: Runtime, message: dict[str, Any]) -> None:
        params = message.get("params") or {}
        thread_id = params.get("threadId")
        pending = self.registry.create_pending(thread_id, runtime.runtime_id, str(message["id"]), message.get("method", ""), params)
        self.broadcast({"kind": "request", "payload": pending})

    @staticmethod
    def _fingerprint(payload: dict[str, Any]) -> str:
        frozen = {key: payload.get(key) for key in ("text", "thread_id", "profile", "mode", "expected_turn_id", "related_command_id", "related_voice_id")}
        return hashlib.sha256(json.dumps(frozen, sort_keys=True).encode()).hexdigest()
