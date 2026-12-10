"""Command queue, idempotency, runtime mapping, and reconciliation."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .app_server import AppServerError, Runtime
from .app_server import AppServerTimeout
from .app_server import AppServerRpcError
from .models import model_process_env
from .profiles import get_approval_mode, get_profile, runtime_codex_home
from .routing import provider_error_can_fallback, tier_for_turn

# "submitted" means the turn was accepted. It stays after the turn finishes,
# so it is not evidence that work is still running. A live turn keeps the
# thread status at "running"; an unconfirmed handoff stays "unknown".
BLOCKING_STATUSES = {"queued", "dispatching", "unknown", "reconcile", "waiting_approval", "running"}

MAX_INPUT_IMAGES = 4
MAX_INPUT_IMAGE_BYTES = 6 * 1024 * 1024
MAX_INPUT_IMAGES_BYTES = 16 * 1024 * 1024
MAX_INPUT_FILES = 20
MAX_INPUT_FILE_BYTES = 8 * 1024 * 1024
MAX_INPUT_FILES_BYTES = 16 * 1024 * 1024
IMAGE_FORMATS = {
    "image/png": (".png", b"\x89PNG\r\n\x1a\n"),
    "image/jpeg": (".jpg", b"\xff\xd8\xff"),
    "image/webp": (".webp", b"RIFF"),
}
TASK_MODES = {"documents", "pdf", "spreadsheets"}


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
        self.runtimes: dict[str, Runtime] = {}
        self.runtime_errors: dict[str, str] = {}
        self.runtime_error: str | None = None
        self._thread_locks: dict[str, threading.Lock] = {}
        self._global = threading.RLock()
        self._slots = threading.BoundedSemaphore(self.max_turns)
        self.secrets = None
        self._runtime_reaper = threading.Thread(target=self._reap_idle_runtimes, name="aicenter-runtime-reaper", daemon=True)
        self._runtime_reaper_started = False

    def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.runtime = None
        binary = Path(self.codex_bin)
        available = (binary.is_file() and os.access(binary, os.X_OK)) or shutil.which(self.codex_bin) is not None
        self.runtime_error = None if available else f"codex_bin={self.codex_bin} is not executable"
        if not self._runtime_reaper_started:
            self._runtime_reaper_started = True
            self._runtime_reaper.start()
        for command in self.registry.queue():
            self._dispatch_async(command["id"])

    def stop(self) -> None:
        for runtime in list(self.runtimes.values()):
            runtime.stop()
        self.runtimes.clear()
        self.runtime = None

    def _reap_idle_runtimes(self) -> None:
        while True:
            time.sleep(15)
            self._reap_once()

    def _reap_once(self) -> None:
        for user_id, runtime in list(self.runtimes.items()):
            account = self.registry.get_user(user_id) if user_id != "legacy" else {"status": "active"}
            disabled = not account or account.get("status") != "active"
            if runtime.healthy() and (disabled or time.monotonic() - runtime.last_used_at > 300):
                runtime.stop()
                self.runtimes.pop(user_id, None)

    def _runtime_for_user(self, user_id: str) -> Runtime:
        runtime = self.runtimes.get(user_id)
        if runtime and runtime.healthy():
            return runtime
        if runtime:
            runtime.stop()
        runtime_id = f"user-{user_id}"
        home = runtime_codex_home(self.root, user_id)
        model_env = model_process_env(self.registry, self.secrets, user_id) if self.secrets is not None and user_id != "legacy" else None
        runtime = Runtime(self.codex_bin, home, self.registry,
                          lambda message, uid=user_id: self._on_event_for(uid, message), self._on_request,
                          runtime_id=runtime_id)
        try:
            runtime.start(model_env)
        except Exception as exc:
            self.runtime_errors[user_id] = str(exc)
            raise
        self.runtimes[user_id] = runtime
        return runtime

    def _runtime_for_thread(self, thread: dict[str, Any]) -> Runtime:
        user_id = thread.get("user_id")
        if not user_id:
            # Legacy unowned rows are only usable through the initial/default runtime.
            if self.runtime is None:
                self.runtime = self._runtime_for_user("legacy")
            return self.runtime
        return self._runtime_for_user(user_id)

    def set_approval_mode(self, thread_id: str, mode: str) -> dict[str, Any]:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        if thread.get("automation_run_id"):
            raise ValueError("automation run approval mode is managed by its Automation")
        approval_mode = get_approval_mode(mode)
        updated = self.registry.update_thread(thread_id, approval_mode=approval_mode)
        self.registry.audit("thread", thread_id, "approval_mode_changed", {
            "approvalMode": approval_mode,
            "effective": "next_turn",
        })
        self.broadcast({"kind": "registry/changed"})
        return updated  # type: ignore[return-value]

    def set_plan_mode(self, thread_id: str, enabled: bool) -> dict[str, Any]:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        updated = self.registry.update_thread(thread_id, plan_mode=int(enabled))
        self.registry.audit("thread", thread_id, "plan_mode_changed", {"enabled": enabled})
        self.broadcast({"kind": "registry/changed"})
        return updated  # type: ignore[return-value]

    def get_goal(self, thread_id: str) -> dict[str, Any] | None:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        if not thread.get("codex_thread_id"):
            return None
        return self._runtime_for_thread(thread).request("thread/goal/get", {"threadId": thread["codex_thread_id"]}).get("goal")

    def set_goal(self, thread_id: str, objective: str) -> dict[str, Any]:
        thread = self.registry.get_thread(thread_id)
        objective = objective.strip()
        if not thread:
            raise ValueError("thread not found")
        if not objective or len(objective) > 1200:
            raise ValueError("goal must contain 1 to 1200 characters")
        if not thread.get("codex_thread_id"):
            raise ValueError("send a message in this chat before setting a goal")
        result = self._runtime_for_thread(thread).request("thread/goal/set", {
            "threadId": thread["codex_thread_id"], "origin": "user", "objective": objective,
        })
        self.registry.audit("thread", thread_id, "goal_set", {"objective": objective})
        return result.get("goal")

    def clear_goal(self, thread_id: str) -> dict[str, Any]:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        if not thread.get("codex_thread_id"):
            return {"cleared": False}
        result = self._runtime_for_thread(thread).request("thread/goal/clear", {
            "threadId": thread["codex_thread_id"], "origin": "user",
        })
        self.registry.audit("thread", thread_id, "goal_cleared", {})
        return result

    def record_skill(self, thread_id: str, name: str, description: str, instructions: str) -> dict[str, str]:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        name = name.strip()
        description = description.strip()
        instructions = instructions.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
            raise ValueError("skill name must use 1-64 letters, numbers, hyphens, or underscores")
        if not description or len(description) > 240:
            raise ValueError("skill description must contain 1 to 240 characters")
        if not instructions or len(instructions) > 32_000:
            raise ValueError("skill instructions must contain 1 to 32000 characters")
        workspace = Path(thread["workspace"]).resolve()
        skill_dir = (workspace / ".agents" / "skills" / name).resolve()
        if not skill_dir.is_relative_to(workspace):
            raise ValueError("skill path escaped the chat workspace")
        skill_file = skill_dir / "SKILL.md"
        if skill_file.exists():
            raise ConflictError("a skill with this name already exists in this workspace")
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_file.write_text(
            f"---\nname: {json.dumps(name)}\ndescription: {json.dumps(description, ensure_ascii=False)}\n---\n\n{instructions}\n",
            encoding="utf-8",
        )
        if self._runtime_for_thread(thread).healthy():
            try:
                self._runtime_for_thread(thread).request("skills/list", {"cwds": [str(workspace)], "forceReload": True})
            except AppServerError:
                pass
        relative = skill_file.relative_to(workspace).as_posix()
        self.registry.audit("thread", thread_id, "skill_recorded", {"name": name, "path": relative})
        return {"name": name, "path": relative}

    def submit(self, payload: dict[str, Any], *, internal: bool = False) -> dict[str, Any]:
        text = str(payload.get("text", "")).strip()
        images = self._decode_input_images(payload.get("images", []))
        files = self._decode_input_files(payload.get("files", []))
        if not text and not images and not files:
            raise ValueError("text or at least one attachment is required")
        for ignored in ("model", "provider", "provider_id", "tier", "base_url", "secret", "api_key", "model_provider", "config_key"):
            payload.pop(ignored, None)
        owner_id = payload.get("user_id")
        resolved = None
        if owner_id:
            user = self.registry.get_user(owner_id)
            if not user or user.get("status") != "active": raise ValueError("user is not active")
            quota = self.registry.user_quota(owner_id)
            if quota and self.registry.user_usage(owner_id) + sum(len(item.get("bytes", b"")) for item in images + files) > quota:
                raise ValueError("user storage quota exceeded; new commands are disabled until space is available")
            route_thread = self.registry.get_thread(payload.get("thread_id")) if payload.get("thread_id") else None
            tier, reason = tier_for_turn(self.registry, route_thread, internal=internal)
            resolved = self.registry.resolve_model(owner_id, tier)
            if not resolved:
                raise ValueError(f"{tier} is not configured")
            resolved = {**resolved, "routing_reason": reason}
        requested_plan_mode = payload.get("plan_mode")
        if requested_plan_mode is not None and not isinstance(requested_plan_mode, bool):
            raise ValueError("plan_mode must be a boolean")
        task_mode = payload.get("task_mode")
        if task_mode is not None and task_mode not in TASK_MODES:
            raise ValueError("task_mode must be documents, pdf, or spreadsheets")
        command_id = payload.get("id") or str(uuid.uuid4())
        payload = {**payload, "id": command_id, "text": text}
        if command_id:
            existing = self.registry.find_command(command_id)
            if existing:
                existing_thread = self.registry.get_thread(existing["thread_id"])
                if existing_thread and existing_thread.get("automation_run_id") and not internal:
                    raise ValueError("automation runs accept only their scheduled command")
                frozen = ("text", "mode", "expected_turn_id", "related_command_id", "related_voice_id", "approval_mode")
                project = self.registry.get_thread(existing["thread_id"])
                expected_values = {"mode": "start", "approval_mode": existing.get("approval_mode", "ask")}
                expected_plan_mode = bool(existing.get("plan_mode")) if requested_plan_mode is None else requested_plan_mode
                existing_hashes = [item.get("sha256") for item in existing.get("input_images", [])]
                incoming_hashes = [item["sha256"] for item in images]
                existing_file_hashes = [(item.get("relative_path"), item.get("sha256")) for item in existing.get("input_files", [])]
                incoming_file_hashes = [(item["relative_path"], item["sha256"]) for item in files]
                project_id = project.get("project_id") if project else None
                if any(existing[key] != payload.get(key, expected_values.get(key)) for key in frozen) or existing_hashes != incoming_hashes or existing_file_hashes != incoming_file_hashes or existing.get("task_mode") != task_mode or bool(existing.get("plan_mode")) != expected_plan_mode or (payload.get("thread_id") is not None and existing["thread_id"] != payload["thread_id"]) or (payload.get("profile") is not None and existing["profile"] != payload["profile"]) or (payload.get("project_id") is not None and project_id != payload["project_id"]) or (resolved and existing.get("model") not in (None, resolved["model"])):
                    raise ConflictError("command id already exists with different frozen content")
                return existing
        thread_id = payload.get("thread_id")
        existing_thread = self.registry.get_thread(thread_id) if thread_id else None
        plan_mode = bool(existing_thread.get("plan_mode")) if requested_plan_mode is None and existing_thread else bool(requested_plan_mode)
        payload = {**payload, "plan_mode": plan_mode}
        if thread_id and not existing_thread:
            raise ValueError("thread not found")
        if existing_thread and owner_id and existing_thread.get("user_id") != owner_id:
            raise ValueError("thread not found")
        if internal:
            run = self.registry.get_automation_run(existing_thread["automation_run_id"]) if existing_thread and existing_thread.get("automation_run_id") else None
            if not run or run["thread_id"] != thread_id or run["command_id"] != command_id:
                raise ValueError("automation command does not match its run")
        elif existing_thread and existing_thread.get("automation_run_id"):
            raise ValueError("automation runs accept only their scheduled command")
        profile = get_profile(payload.get("profile") or (existing_thread["profile"] if existing_thread else None))
        approval_mode = get_approval_mode(payload.get("approval_mode") or (existing_thread.get("approval_mode") if existing_thread else None))
        if existing_thread and profile.name != existing_thread["profile"]:
            raise ValueError("chat profile cannot be changed after creation")
        if not thread_id:
            thread_id = str(uuid.uuid4())
            project_id = payload.get("project_id")
            project = self.registry.get_project(project_id) if project_id else None
            if project_id and project is None:
                raise ValueError("project not found")
            if project and owner_id and project.get("user_id") != owner_id:
                raise ValueError("project not found")
            workspace = project["workspace"] if project else str(self.root / "users" / owner_id / "workspaces" / "chats" / thread_id) if owner_id else str(self.root / "workspaces" / "chats" / thread_id)
            Path(workspace).mkdir(parents=True, exist_ok=True)
            title = text[:48].replace("\n", " ").strip() or ("图片消息" if images else "附件消息")
            self.registry.create_thread(workspace, profile.name, thread_id=thread_id, title=title, project_id=project_id, approval_mode=approval_mode, plan_mode=plan_mode, user_id=owner_id)
            self.broadcast({"kind": "registry/changed"})
        else:
            project_id = payload.get("project_id")
            if project_id and not self.registry.get_project(project_id, owner_id):
                raise ValueError("project not found")
            if project_id and project_id != existing_thread["project_id"]:
                raise ValueError("chat project cannot be changed after creation")
            if existing_thread and existing_thread["title"] == "New chat":
                self.registry.update_thread(thread_id, title=text[:48].replace("\n", " ").strip() or ("图片消息" if images else "附件消息"))
            if not internal and existing_thread.get("approval_mode", "ask") != approval_mode:
                self.registry.update_thread(thread_id, approval_mode=approval_mode)
            if not internal and bool(existing_thread.get("plan_mode")) != plan_mode:
                self.registry.update_thread(thread_id, plan_mode=int(plan_mode))
        workspace = Path(self.registry.get_thread(thread_id)["workspace"])
        input_images = self._save_input_images(workspace, images)
        input_files = self._save_input_files(workspace, files)
        command_payload = {key: value for key, value in payload.items() if key not in {"images", "files"}}
        try:
            command = self.registry.create_command({**command_payload, "input_images": input_images, "input_files": input_files,
                                                    "plan_mode": plan_mode, "task_mode": task_mode,
                                                    "actor": "automation" if internal else "single-user",
                                                    "source": "automation" if internal else payload.get("source", "web"),
                                                    "profile": profile.name, "approval_mode": approval_mode, "thread_id": thread_id,
                                                    "user_id": owner_id, **(resolved or {})})
        except Exception:
            for image in input_images:
                try:
                    (workspace / image["path"]).unlink(missing_ok=True)
                except OSError:
                    pass
            for file in input_files:
                try:
                    (workspace / file["path"]).unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        self._dispatch_async(command["id"])
        return self.registry.get_command(command["id"])  # type: ignore[return-value]

    @staticmethod
    def _decode_input_images(images: Any) -> list[dict[str, Any]]:
        if images is None:
            return []
        if not isinstance(images, list) or len(images) > MAX_INPUT_IMAGES:
            raise ValueError(f"attach no more than {MAX_INPUT_IMAGES} images")
        decoded: list[dict[str, Any]] = []
        total_bytes = 0
        for image in images:
            if not isinstance(image, dict):
                raise ValueError("each image attachment must be an object")
            mime_type = image.get("mime_type")
            encoded = image.get("data")
            if mime_type not in IMAGE_FORMATS or not isinstance(encoded, str):
                raise ValueError("images must be PNG, JPEG, or WebP files")
            try:
                content = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("an image attachment contains invalid base64 data") from exc
            extension, signature = IMAGE_FORMATS[mime_type]
            if not content or len(content) > MAX_INPUT_IMAGE_BYTES or not content.startswith(signature):
                raise ValueError("an image is empty, too large, or does not match its file type")
            if mime_type == "image/webp" and content[8:12] != b"WEBP":
                raise ValueError("an image does not match its declared WebP type")
            total_bytes += len(content)
            if total_bytes > MAX_INPUT_IMAGES_BYTES:
                raise ValueError("combined image attachments exceed 16 MiB")
            name = str(image.get("name") or f"image{extension}").replace("\\", "/").split("/")[-1][:120]
            decoded.append({"name": name, "mime_type": mime_type, "extension": extension,
                            "bytes": content, "sha256": hashlib.sha256(content).hexdigest()})
        return decoded

    @staticmethod
    def _decode_input_files(files: Any) -> list[dict[str, Any]]:
        if files is None:
            return []
        if not isinstance(files, list) or len(files) > MAX_INPUT_FILES:
            raise ValueError(f"attach no more than {MAX_INPUT_FILES} files")
        decoded: list[dict[str, Any]] = []
        total_bytes = 0
        for file in files:
            if not isinstance(file, dict) or not isinstance(file.get("data"), str):
                raise ValueError("each file attachment must include base64 data")
            try:
                content = base64.b64decode(file["data"], validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("a file attachment contains invalid base64 data") from exc
            if not content or len(content) > MAX_INPUT_FILE_BYTES:
                raise ValueError("each file attachment must be 8 MiB or smaller")
            total_bytes += len(content)
            if total_bytes > MAX_INPUT_FILES_BYTES:
                raise ValueError("combined file attachments exceed 16 MiB")
            raw_path = str(file.get("relative_path") or file.get("name") or "file").replace("\\", "/")
            parts = raw_path.split("/")
            if raw_path.startswith("/") or any(part in {"", ".", ".."} for part in parts):
                raise ValueError("file attachment paths must stay below the workspace")
            safe_parts = [re.sub(r"[\x00-\x1f\x7f]", "_", part)[:160] for part in parts]
            relative_path = "/".join(safe_parts)
            mime_type = str(file.get("mime_type") or "application/octet-stream")[:120]
            name = safe_parts[-1]
            decoded.append({"name": name, "relative_path": relative_path, "mime_type": mime_type,
                            "bytes": content, "sha256": hashlib.sha256(content).hexdigest()})
        return decoded

    @staticmethod
    def _save_input_images(workspace: Path, images: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not images:
            return []
        directory = workspace / "attachments"
        directory.mkdir(parents=True, exist_ok=True)
        saved = []
        try:
            for image in images:
                filename = f"{uuid.uuid4().hex}{image['extension']}"
                path = directory / filename
                path.write_bytes(image["bytes"])
                saved.append({"path": f"attachments/{filename}", "name": image["name"],
                              "mime_type": image["mime_type"], "sha256": image["sha256"]})
        except Exception:
            for image in saved:
                (workspace / image["path"]).unlink(missing_ok=True)
            raise
        return saved

    @staticmethod
    def _save_input_files(workspace: Path, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not files:
            return []
        directory = workspace / "attachments" / uuid.uuid4().hex
        saved = []
        try:
            for file in files:
                path = (directory / file["relative_path"]).resolve()
                if not path.is_relative_to(directory.resolve()):
                    raise ValueError("file attachment path escaped the workspace")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(file["bytes"])
                saved.append({"path": path.relative_to(workspace.resolve()).as_posix(), "name": file["name"],
                              "mime_type": file["mime_type"], "sha256": file["sha256"]})
        except Exception:
            for file in saved:
                (workspace / file["path"]).unlink(missing_ok=True)
            raise
        return saved

    @staticmethod
    def _turn_input(command: dict[str, Any], thread: dict[str, Any]) -> list[dict[str, Any]]:
        inputs = []
        text = command.get("text", "")
        if command.get("input_files"):
            file_list = "\n".join(f"- {image['path']}" for image in command["input_files"])
            instruction = f"User attached files in the workspace. Inspect them as needed:\n{file_list}"
            text = f"{text}\n\n{instruction}".strip()
        task_instructions = {
            "documents": "Create or edit the requested Word document in the current workspace. Save the finished .docx file there and provide a concise summary.",
            "pdf": "Create, read, or edit the requested PDF in the current workspace. Save the finished PDF file there and provide a concise summary.",
            "spreadsheets": "Create or edit the requested spreadsheet in the current workspace. Save the finished .xlsx or .csv file there and provide a concise summary.",
        }
        if command.get("task_mode") in task_instructions:
            task_instruction = task_instructions[command["task_mode"]]
            text = f"{task_instruction}\n\n{text}".strip()
        if text:
            inputs.append({"type": "text", "text": text})
        workspace = Path(thread["workspace"]).resolve()
        for image in command.get("input_images", []):
            path = (workspace / image["path"]).resolve()
            if not path.is_relative_to(workspace) or not path.is_file():
                raise AppServerError("an attached image is missing from this chat workspace")
            inputs.append({"type": "localImage", "path": str(path)})
        return inputs

    def _dispatch_async(self, command_id: str) -> None:
        threading.Thread(target=self.dispatch, args=(command_id,), daemon=True).start()

    def dispatch(self, command_id: str) -> dict[str, Any] | None:
        command = self.registry.get_command(command_id)
        if not command or command["status"] not in {"queued", "reconcile"}:
            return command
        try:
            profile = get_profile(command["profile"])
            lock = self._thread_locks.setdefault(command["thread_id"], threading.Lock())
            with lock:
                if self.registry.get_command(command_id)["status"] == "cancelled":
                    return self.registry.get_command(command_id)
                thread = self._ensure_thread(command, profile)
                if command["mode"] != "steer":
                    while self.registry.get_thread(thread["id"])["status"] == "running":
                        if self.registry.get_command(command_id)["status"] == "cancelled":
                            return self.registry.get_command(command_id)
                        time.sleep(0.25)
                with self._slots:
                    self._submit_native_turn(command, thread, profile, command_id)
        except Exception as exc:
            if self.registry.get_command(command_id)["status"] == "cancelled":
                return self.registry.get_command(command_id)
            attempted = self.registry.get_command(command_id)["status"] == "dispatching"
            unconfirmed = isinstance(exc, AppServerError) and "not confirmed stopped" in str(exc)
            status = "unknown" if unconfirmed or (attempted and not isinstance(exc, AppServerRpcError)) or isinstance(exc, AppServerTimeout) else "failed"
            failed_command = self.registry.update_command(command_id, status=status, error=str(exc))
            if status == "failed" and command.get("thread_id"):
                self.registry.update_thread(command["thread_id"], status="idle")
            if command and command.get("thread_id"):
                self._emit(command["thread_id"], "command/status", {"commandId": command_id, "status": status, "error": str(exc), "command": failed_command})
        return self.registry.get_command(command_id)

    def _submit_native_turn(self, command: dict[str, Any], thread: dict[str, Any], profile: Any, command_id: str) -> None:
        runtime = self._runtime_for_thread(thread)
        native_thread_id = thread.get("codex_thread_id")
        if not native_thread_id:
            raise AppServerError("thread mapping is unavailable")
        if command.get("model") and native_thread_id:
            try:
                runtime.request("thread/settings/update", {"threadId": native_thread_id, "model": command["model"]})
            except AppServerRpcError as exc:
                if '"code": -32601' not in str(exc):
                    raise
        if not self.registry.claim_command_dispatch(command_id):
            return
        self.registry.update_thread(thread["id"], status="running")
        turn_input = self._turn_input(command, thread)
        if command["mode"] == "steer":
            params = {"threadId": native_thread_id, "expectedTurnId": command["expected_turn_id"], "input": turn_input, "clientUserMessageId": command["id"]}
            response = runtime.request("turn/steer", params)
            native_turn_id = response.get("turnId")
        else:
            text = command["text"] or "Please inspect the attached image."
            params = profile.turn_params(native_thread_id, text, thread["workspace"], command.get("approval_mode", "ask"))
            params["input"] = turn_input
            if command.get("model"):
                params["model"] = command["model"]
            if command.get("plan_mode"):
                native_thread = runtime.request("thread/read", {"threadId": native_thread_id, "includeTurns": False}).get("thread", {})
                model = native_thread.get("model") or profile.model
                if not model:
                    raise AppServerError("Plan mode could not resolve the current model")
                params["collaborationMode"] = {
                    "mode": "plan",
                    "settings": {
                        "model": model,
                        "reasoningEffort": native_thread.get("reasoningEffort"),
                        "developerInstructions": None,
                    },
                }
            params["clientUserMessageId"] = command["id"]
            try:
                response = runtime.request("turn/start", params)
            except AppServerRpcError as exc:
                fallback_model = command.get("fallback_model")
                if not fallback_model or fallback_model == command.get("model") or not provider_error_can_fallback(str(exc)):
                    raise
                params["model"] = fallback_model
                try:
                    runtime.request("thread/settings/update", {"threadId": native_thread_id, "model": fallback_model})
                except AppServerRpcError as update_error:
                    if '"code": -32601' not in str(update_error):
                        raise
                response = runtime.request("turn/start", params)
                self.registry.update_command(command_id, model=fallback_model, provider_id=command.get("fallback_provider_id"), config_key=command.get("fallback_config_key"), routing_reason="fallback")
            native_turn_id = response.get("turn", {}).get("id") or response.get("turnId")
        self.registry.update_command(command_id, status="submitted", native_turn_id=native_turn_id)
        self._emit(thread["id"], "command/submitted", {"command": self.registry.get_command(command_id), "native": response})
        if native_turn_id and self.registry.get_command(command_id).get("cancel_requested"):
            try:
                runtime.request("turn/interrupt", {"threadId": native_thread_id, "turnId": native_turn_id}, timeout=10)
            except Exception as exc:
                self._emit(thread["id"], "command/stopFailed", {"commandId": command_id, "error": str(exc)})

    def active_turn(self, thread: dict[str, Any]) -> dict[str, Any] | None:
        runtime = self._runtime_for_thread(thread)
        if not thread.get("codex_thread_id"):
            raise AppServerError("native thread is unavailable")
        page = runtime.request("thread/turns/list", {
            "threadId": thread["codex_thread_id"], "limit": 20, "sortDirection": "desc",
        }, timeout=10)
        return next((turn for turn in page.get("data", []) if turn.get("status") == "inProgress"), None)

    def interrupt(self, thread_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        command_id = payload.get("command_id")
        expected = payload.get("expected_turn_id")
        command = self.registry.get_command(command_id) if command_id else None
        if command_id and (not command or command["thread_id"] != thread_id):
            raise ValueError("command not found in this thread")
        if command and expected and command.get("native_turn_id") != expected:
            raise ConflictError("the requested turn does not match this command")
        if command and command["status"] in {"queued", "reconcile", "dispatching", "cancelled"}:
            command = self.registry.request_command_stop(command_id, thread_id)
            self._emit(thread_id, "command/status", {"command": command, "commandId": command_id, "status": command["status"]})
            if command["status"] in {"cancelled", "dispatching"}:
                return {"threadId": thread_id, "status": "cancelled" if command["status"] == "cancelled" else "stopping", "command": command}
        turn = self.active_turn(thread)
        if not turn:
            return {"threadId": thread_id, "status": "already_finished"}
        if (expected and turn["id"] != expected) or (command and turn["id"] != command.get("native_turn_id")):
            raise ConflictError("the active turn has changed; reload before stopping")
        if command:
            self.registry.request_command_stop(command_id, thread_id)
        self.registry.audit("thread", thread_id, "interrupt_requested", {"nativeTurnId": turn["id"]})
        self._runtime_for_thread(thread).request("turn/interrupt", {"threadId": thread["codex_thread_id"], "turnId": turn["id"]}, timeout=10)
        return {"threadId": thread_id, "turnId": turn["id"], "status": "stopping"}

    def _ensure_thread(self, command: dict[str, Any], profile: Any) -> dict[str, Any]:
        if command.get("thread_id"):
            thread = self.registry.get_thread(command["thread_id"])
            if thread:
                approval_mode = command.get("approval_mode", thread.get("approval_mode", "ask"))
                profile.permission_config(thread["workspace"], self.root, self._automation_env(thread), approval_mode)
                workspace = Path(thread["workspace"])
                if not workspace.is_dir():
                    workspace.mkdir(parents=True, exist_ok=True)
                    self.registry.audit("thread", thread["id"], "workspace_recreated", {"workspace": str(workspace)})
                (workspace / ".aicenter-tmp").mkdir(parents=True, exist_ok=True)
                if not thread.get("codex_thread_id"):
                    self._start_native_thread(thread, profile, approval_mode, command.get("model"), command.get("config_key"))
                else:
                    self._resume_native_thread(thread, profile, approval_mode)
                return self.registry.get_thread(thread["id"])  # type: ignore[return-value]
        thread_id = command.get("thread_id") or self.registry.create_thread(str(self.root / "workspaces" / "chats" / command["id"]), profile.name)["id"]
        thread = self.registry.get_thread(thread_id)
        if not thread:
            thread = self.registry.create_thread(str(self.root / "workspaces" / "chats" / thread_id), profile.name, thread_id=thread_id)
        Path(thread["workspace"]).mkdir(parents=True, exist_ok=True)
        # Persist the business mapping before the native RPC.  If App Server is
        # unavailable or the RPC result is unknown, the command still points to
        # the allocated workspace for audit and disposition.
        self.registry.update_command(command["id"], thread_id=thread_id)
        self._start_native_thread(thread, profile, command.get("approval_mode", "ask"), command.get("model"), command.get("config_key"))
        return self.registry.get_thread(thread_id)  # type: ignore[return-value]

    def _secret_env_keys(self, thread: dict[str, Any]) -> tuple[str, ...]:
        user_id = thread.get("user_id")
        if not user_id:
            return ()
        return tuple(row["env_key"] for row in self.registry.list_model_providers(user_id))

    def _start_native_thread(self, thread: dict[str, Any], profile: Any, approval_mode: str = "ask", model: str | None = None, config_key: str | None = None) -> None:
        runtime = self._runtime_for_thread(thread)
        Path(thread["workspace"], ".aicenter-tmp").mkdir(parents=True, exist_ok=True)
        params = profile.thread_params(thread["workspace"], self.root, self._automation_env(thread), approval_mode, self._secret_env_keys(thread))
        if model:
            params["model"] = model
        if config_key:
            params["modelProvider"] = config_key
        response = runtime.request("thread/start", params)
        native_thread_id = response.get("thread", {}).get("id")
        if not native_thread_id:
            raise AppServerError("thread/start did not return a thread id")
        effective = {key: response.get(key) for key in ("cwd", "approvalPolicy", "approvalsReviewer", "sandbox", "activePermissionProfile")}
        if response.get("cwd") and Path(response["cwd"]).resolve() != Path(thread["workspace"]).resolve():
            raise AppServerError("app-server returned a different cwd")
        if (response.get("activePermissionProfile") or {}).get("id") != "aicenter_workspace":
            raise AppServerError("app-server did not apply the managed permission profile")
        self.registry.update_thread(thread["id"], codex_thread_id=native_thread_id, status="idle")
        self.registry.audit("thread", thread["id"], "native_started", {"nativeThreadId": native_thread_id, "effective": effective})

    def _resume_native_thread(self, thread: dict[str, Any], profile: Any, approval_mode: str = "ask") -> None:
        runtime = self._runtime_for_thread(thread)
        if not thread.get("codex_thread_id"):
            raise AppServerError("thread mapping is unavailable")
        response = runtime.request("thread/resume", {
            "threadId": thread["codex_thread_id"],
            "cwd": thread["workspace"],
            "excludeTurns": True,
            "permissions": "aicenter_workspace",
            "config": profile.permission_config(thread["workspace"], self.root, self._automation_env(thread), approval_mode, self._secret_env_keys(thread)),
            "approvalPolicy": "never" if approval_mode == "full" else "on-request",
            "approvalsReviewer": "auto_review" if approval_mode == "approve" else "user",
        })
        returned_cwd = response.get("cwd")
        if returned_cwd and Path(returned_cwd).resolve() != Path(thread["workspace"]).resolve():
            raise AppServerError("thread/resume returned a different cwd")
        if (response.get("activePermissionProfile") or {}).get("id") != "aicenter_workspace":
            raise AppServerError("thread/resume did not apply the managed permission profile")
        native_status = response.get("thread", {}).get("status", {}).get("type")
        self.registry.update_thread(thread["id"], status="running" if native_status == "active" else "idle")
        self.registry.audit("thread", thread["id"], "native_resumed", {"nativeThreadId": thread["codex_thread_id"]})

    def reconcile(self, command_id: str) -> dict[str, Any] | None:
        command = self.registry.get_command(command_id)
        if not command or command["status"] != "unknown":
            return command
        thread = self.registry.get_thread(command.get("thread_id")) if command.get("thread_id") else None
        if not thread or not thread.get("codex_thread_id"):
            return self.registry.update_command(command_id, status="unknown", error="reconciliation evidence unavailable")
        try:
            response = self._runtime_for_thread(thread).request("thread/items/list", {"threadId": thread["codex_thread_id"], "limit": 200, "sortDirection": "desc"})
            matched = next(
                (entry for entry in response.get("data", []) if entry.get("item", {}).get("type") == "userMessage" and entry["item"].get("clientId") == command_id),
                None,
            )
            self.registry.audit("command", command_id, "reconciled", {"matched": bool(matched), "nextCursor": response.get("nextCursor")})
            if matched:
                return self.registry.update_command(command_id, status="submitted", native_turn_id=matched.get("turnId"), error=None)
            return self.registry.update_command(command_id, error="native submission could not be confirmed")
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
        if parent.get("automation_run_id"):
            raise ValueError("automation run threads cannot create child chats")
        profile = get_profile(payload.get("profile") or parent["profile"])
        child_id = str(__import__("uuid").uuid4())
        user_id = parent.get("user_id")
        child_workspace = parent["workspace"] if parent["project_id"] else str(self.root / "users" / user_id / "workspaces" / "chats" / child_id) if user_id else str(self.root / "workspaces" / "chats" / child_id)
        child = self.registry.create_thread(child_workspace, profile.name, runtime_group=parent["runtime_group"], parent_thread_id=parent_thread_id, thread_id=child_id, project_id=parent["project_id"], user_id=user_id)
        self.registry.link_child(parent_thread_id, child_id)
        if parent.get("codex_thread_id"):
            try:
                response = self._runtime_for_thread(parent).request("thread/fork", {"threadId": parent["codex_thread_id"], "cwd": child["workspace"], "ephemeral": False, "excludeTurns": True})
                native = response.get("thread", {}).get("id")
                if native:
                    self.registry.update_thread(child_id, codex_thread_id=native, status="idle")
            except Exception as exc:
                self.registry.update_thread(child_id, status="unknown")
                self.registry.audit("thread", child_id, "fork_unknown", {"error": str(exc)})
        if payload.get("text"):
            command = self.submit({"text": payload["text"], "thread_id": child_id, "profile": profile.name, "source": "subtask", "user_id": user_id})
        else:
            command = None
        return {"thread": self.registry.get_thread(child_id), "command": command}

    def rename_thread(self, thread_id: str, title: str) -> dict[str, Any]:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        if thread.get("automation_run_id"):
            raise ValueError("automation run threads cannot be renamed")
        title = str(title).strip()
        if not title or len(title) > 200:
            raise ValueError("title must contain 1-200 characters")
        if thread.get("codex_thread_id"):
            self._runtime_for_thread(thread).request("thread/name/set", {"threadId": thread["codex_thread_id"], "name": title})
        result = self.registry.update_thread(thread_id, title=title)
        self.broadcast({"kind": "registry/changed"})
        return result  # type: ignore[return-value]

    def _blocking_status(self, thread: dict[str, Any], *, include_unknown: bool = True) -> str | None:
        blocked = BLOCKING_STATUSES if include_unknown else BLOCKING_STATUSES - {"unknown"}
        if thread.get("status") in blocked:
            return str(thread["status"])
        for command in self.registry.commands_for_thread(thread["id"]):
            if command.get("status") in blocked:
                return str(command["status"])
        if any(item.get("thread_id") == thread["id"] and item.get("status") == "pending" for item in self.registry.pending_list()):
            return "waiting_approval"
        return None

    def move_thread(self, thread_id: str, project_id: str | None) -> dict[str, Any]:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        if thread.get("automation_run_id"):
            raise ValueError("automation run threads cannot be moved")
        if project_id is not None:
            raise ValueError("a chat can only be detached from its project")
        if not thread.get("project_id"):
            return thread
        blocked = self._blocking_status(thread)
        if blocked:
            raise ConflictError(f"a {blocked} chat cannot be detached")
        owner = thread.get("user_id")
        workspace = self.root / "users" / owner / "workspaces" / "chats" / thread_id if owner else self.root / "workspaces" / "chats" / thread_id
        workspace.mkdir(parents=True, exist_ok=True)
        result = self.registry.update_thread(thread_id, project_id=None, workspace=str(workspace))
        self.broadcast({"kind": "registry/changed"})
        return result  # type: ignore[return-value]

    def archive_thread(self, thread_id: str, archived: bool) -> dict[str, Any]:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        if thread.get("automation_run_id"):
            raise ValueError("automation run threads cannot be archived")
        blocked = self._blocking_status(thread, include_unknown=False)
        if archived and blocked:
            raise ConflictError(f"a {blocked} chat cannot be archived")
        native_id = thread.get("codex_thread_id")
        if native_id:
            method = "thread/archive" if archived else "thread/unarchive"
            self._runtime_for_thread(thread).request(method, {"threadId": native_id})
        result = self.registry.update_thread(thread_id, archived=int(archived), status=thread["status"])
        self.broadcast({"kind": "registry/changed"})
        return result  # type: ignore[return-value]

    def delete_thread(self, thread_id: str) -> dict[str, Any]:
        thread = self.registry.get_thread(thread_id)
        if not thread:
            raise ValueError("thread not found")
        if thread.get("automation_run_id") or thread.get("automation_id"):
            raise ValueError("automation threads cannot be permanently deleted from chat")
        blocked = self._blocking_status(thread)
        if blocked:
            raise ConflictError(f"a {blocked} chat cannot be permanently deleted")
        workspace = Path(thread["workspace"]).resolve()
        workspace_roots = [(self.root / "workspaces").resolve()]
        if thread.get("user_id"):
            workspace_roots.append((self.root / "users" / thread["user_id"] / "workspaces").resolve())
        if not any(workspace.is_relative_to(root) for root in workspace_roots):
            raise ValueError("chat workspace is outside the managed workspaces root")
        native_id = thread.get("codex_thread_id")
        if native_id:
            self._runtime_for_thread(thread).request("thread/delete", {"threadId": native_id})
        deleted = self.registry.delete_thread(thread_id)
        chat_workspace_roots = [(self.root / "workspaces" / "chats").resolve()]
        if thread.get("user_id"):
            chat_workspace_roots.append((self.root / "users" / thread["user_id"] / "workspaces" / "chats").resolve())
        if not thread.get("project_id") and any(workspace.is_relative_to(root) for root in chat_workspace_roots):
            shutil.rmtree(workspace, ignore_errors=True)
        self.broadcast({"kind": "registry/changed"})
        return deleted or thread

    def delete_project(self, project_id: str) -> dict[str, Any]:
        project = self.registry.get_project(project_id)
        if not project:
            raise ValueError("project not found")
        workspace = Path(project["workspace"]).resolve()
        project_roots = [(self.root / "workspaces" / "projects").resolve()]
        if project.get("user_id"):
            project_roots.append((self.root / "users" / project["user_id"] / "workspaces" / "projects").resolve())
        if not any(workspace.is_relative_to(root) for root in project_roots):
            raise ValueError("project workspace is outside the managed projects root")
        threads = [thread for thread in self.registry.list_threads(include_archived=True)["data"] if thread.get("project_id") == project_id]
        blocked = next((self._blocking_status(thread) for thread in threads if self._blocking_status(thread)), None)
        if blocked:
            raise ConflictError(f"project contains a {blocked} chat")
        if any(thread.get("automation_id") or thread.get("automation_run_id") for thread in threads):
            raise ConflictError("project contains an Automation chat that cannot be permanently deleted here")
        for thread in threads:
            self.delete_thread(thread["id"])
        deleted = self.registry.delete_project(project_id, self.root)
        self.broadcast({"kind": "registry/changed"})
        return deleted or project

    def delete_preview(self, kind: str, item_id: str, user_id: str | None) -> dict[str, Any]:
        if kind == "thread":
            thread = self.registry.get_thread(item_id)
            if not thread or (user_id is not None and thread.get("user_id") != user_id):
                raise ValueError("thread not found")
            return {"kind": "thread", "id": thread["id"], "workspace": thread["workspace"], "blocker": self._blocking_status(thread)}
        project = self.registry.get_project(item_id, user_id)
        if not project:
            raise ValueError("project not found")
        threads = [thread for thread in self.registry.list_threads(include_archived=True, user_id=user_id)["data"] if thread.get("project_id") == item_id]
        directories = [row["canonical_path"] for row in self.registry.list_project_dirs(user_id, item_id)] if user_id else []
        return {
            "kind": "project", "id": project["id"], "workspace": project["workspace"], "directories": directories,
            "threads": [{"id": thread["id"], "blocker": self._blocking_status(thread)} for thread in threads],
        }

    def cancel_parent(self, parent_thread_id: str, timeout: float = 10) -> dict[str, Any]:
        children = self.registry.children(parent_thread_id)
        unresolved = []
        for child in children:
            thread = self.registry.get_thread(child["child_thread_id"])
            if thread and thread.get("codex_thread_id"):
                try:
                    runtime = self._runtime_for_thread(thread)
                    active = next((command for command in self.registry.commands_for_thread(thread["id"]) if command.get("native_turn_id") and command["status"] in {"submitted", "dispatching"}), None)
                    if active:
                        runtime.request("turn/interrupt", {"threadId": thread["codex_thread_id"], "turnId": active["native_turn_id"]}, timeout=timeout)
                    self.registry.update_child(thread["id"], "cancelled")
                except Exception:
                    self.registry.update_child(thread["id"], "cancel_unknown")
                    unresolved.append(thread["id"])
            else:
                self.registry.update_child(child["child_thread_id"], "cancel_unknown")
                unresolved.append(child["child_thread_id"])
        return {"parentThreadId": parent_thread_id, "children": self.registry.children(parent_thread_id), "unresolved": unresolved}

    def _automation_env(self, thread: dict[str, Any]) -> str | None:
        automation_id = thread.get("automation_id")
        if not automation_id:
            return None
        base = self.root / "workspaces" / "automation" / automation_id
        if Path(thread["workspace"]).resolve() != (base / "work").resolve():
            raise ValueError("automation thread has an invalid workspace")
        return str(base / "env")

    def _emit(self, thread_id: str, kind: str, payload: Any) -> None:
        event = self.registry.append_event(thread_id, kind, payload)
        self.broadcast(event)

    def _on_event(self, message: dict[str, Any]) -> None:
        self._on_event_for(None, message)

    def _on_event_for(self, user_id: str | None, message: dict[str, Any]) -> None:
        params = message.get("params") or {}
        native_thread_id = params.get("threadId") or params.get("thread", {}).get("id")
        matched_thread = self.registry.get_thread_by_native_id(native_thread_id) if native_thread_id else None
        thread_id = matched_thread["id"] if matched_thread else None
        method = message.get("method", "")
        runtime = self.runtimes.get(user_id) if user_id else self.runtime
        if method == "serverRequest/resolved" and runtime:
            self.registry.resolve_pending_native(runtime.runtime_id, str(params.get("requestId")))
            self.broadcast({"kind": "request/changed"})
        if thread_id and method in {"turn/started", "turn/started"}:
            self.registry.update_thread(thread_id, status="running")
        elif thread_id and method in {"turn/completed", "turn/failed", "turn/aborted", "turn/interrupted"}:
            self.registry.update_thread(thread_id, status="idle")
        event = {"kind": "native", "payload": message}
        if thread_id:
            event = self.registry.append_event(thread_id, message.get("method", "native"), message)
            self.broadcast(event)
            if method in {"turn/started", "turn/completed", "thread/name/updated", "thread/status/changed"}:
                self.broadcast({"kind": "registry/changed"})
        elif method.startswith("account/"):
            self.broadcast(event)

    def _on_request(self, runtime: Runtime, message: dict[str, Any]) -> None:
        params = message.get("params") or {}
        native_thread_id = params.get("threadId")
        thread = self.registry.get_thread_by_native_id(native_thread_id) if native_thread_id else None
        thread_id = thread["id"] if thread else None
        pending = self.registry.create_pending(thread_id, runtime.runtime_id, str(message["id"]), message.get("method", ""), params)
        self.broadcast({"kind": "request", "payload": pending})

    @staticmethod
    def _fingerprint(payload: dict[str, Any]) -> str:
        frozen = {key: payload.get(key) for key in ("text", "thread_id", "profile", "mode", "expected_turn_id", "related_command_id", "related_voice_id")}
        return hashlib.sha256(json.dumps(frozen, sort_keys=True).encode()).hexdigest()
