"""Persistent A0 schedule dispatch using the existing Command and Codex runtime."""

from __future__ import annotations

import fcntl
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from string import Template
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
import jmespath

from .profiles import get_profile
from .connectors import GitHubConnector, OPERATIONS, REPOSITORY

STATION_OPERATIONS = {
    "developer": {"comment_issue", "add_label", "create_pr", "push_branch"},
    "review": {"comment_issue", "review_pr"},
    "merge": {"merge_pr"},
}
_FORBIDDEN_HOSTS = {"localhost", "localhost.localdomain", "metadata.google.internal", "169.254.169.254", "::1"}


def validate_endpoint(endpoint: str) -> str:
    value = endpoint.strip()
    if not value or any(token in value for token in ("://", "@", "\\", "\x00", " ")):
        raise ValueError("endpoint must be a host or host:port without credentials")
    host = value
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            raise ValueError("invalid endpoint")
        host = value[1:end]
    elif value.count(":") == 1:
        host, port = value.rsplit(":", 1)
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError("invalid endpoint port")
    elif value.count(":") > 1:
        raise ValueError("invalid endpoint")
    lowered = host.lower().rstrip(".")
    if lowered in _FORBIDDEN_HOSTS or lowered.startswith("127.") or lowered.startswith("0.") or lowered.endswith(".localhost"):
        raise ValueError("endpoint cannot target loopback or metadata addresses")
    return value


def validate_remote_host(payload: dict[str, Any]) -> dict[str, Any]:
    if any(key in payload for key in ("token", "secret", "password")):
        raise ValueError("store a credential reference, not the secret itself")
    label = str(payload.get("label", "")).strip()
    connector_id = str(payload.get("connector_id", "")).strip()
    credential_ref = str(payload.get("credential_ref", "")).strip()
    operations = payload.get("allowed_operations") or []
    if not label or len(label) > 80 or any(char in label for char in "/\\"):
        raise ValueError("label must contain 1-80 characters without path separators")
    if connector_id not in STATION_OPERATIONS:
        raise ValueError("connector_id must be developer, review, or merge")
    if not credential_ref or len(credential_ref) > 120 or any(char in credential_ref for char in "/\\"):
        raise ValueError("credential_ref must name a stored credential")
    if not isinstance(operations, list) or not operations or any(not isinstance(item, str) for item in operations):
        raise ValueError("allowed_operations must list station operations")
    if any(item not in STATION_OPERATIONS[connector_id] for item in operations):
        raise ValueError("allowed_operations exceed this station")
    return {"label": label, "connector_id": connector_id, "endpoint_ref": validate_endpoint(str(payload.get("endpoint_ref", ""))),
            "credential_ref": credential_ref, "allowed_operations": operations}


ACTIVE_STATUSES = {"accepted", "starting", "running", "waiting_approval"}
SCRIPT_IDS = {"record_time", "merge_guard"}
OUTPUT_SHAPES = {
    "comment_issue": '{"body":"acceptance criteria","ready":true}',
    "create_pr": '{"title":"pull request title","body":"summary and tests"}',
    "review_pr": '{"verdict":"APPROVE or REQUEST_CHANGES or COMMENT","body":"review findings"}',
}


class AutomationManager:
    def __init__(self, registry: Any, supervisor: Any, root: Path,
                 broadcast: Callable[[dict[str, Any]], None] | None = None,
                 connector: GitHubConnector | None = None):
        self.registry = registry
        self.supervisor = supervisor
        self.root = root.resolve()
        self.broadcast = broadcast or (lambda _: None)
        self.connector = connector
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._lock_file: Any = None
        self.last_error: str | None = None

    @staticmethod
    def _minute(timestamp: float) -> int:
        return int(timestamp // 60) * 60

    def _paths(self, automation_id: str, user_id: str | None = None) -> tuple[Path, Path]:
        if user_id:
            base = self.root / "users" / user_id / "workspaces" / "automation" / automation_id
        else:
            base = self.root / "workspaces" / "automation" / automation_id
        return base / "work", base / "env"

    def _owner_block(self, automation: dict[str, Any]) -> str | None:
        user_id = automation.get("user_id")
        if not user_id:
            return None
        user = self.registry.get_user(user_id)
        if not user or user.get("status") != "active":
            return "user is not active"
        quota = self.registry.user_quota(user_id)
        if quota and self.registry.user_usage(user_id) >= quota:
            return "user storage quota exceeded; new commands are disabled until space is available"
        return None

    def _normalize_bindings(self, user_id: str | None, directories: list[dict[str, Any]], hosts: list[dict[str, Any]], action: str) -> dict[str, list[dict[str, Any]]]:
        if not user_id:
            raise ValueError("directory and host allowlists require an authenticated owner")
        if not isinstance(directories, list) or not isinstance(hosts, list):
            raise ValueError("directories and hosts must be lists")
        normalized_dirs = []
        seen_dirs: set[str] = set()
        for item in directories:
            if not isinstance(item, dict) or not item.get("dir_id"):
                raise ValueError("each directory binding needs a dir_id")
            record = self.registry.get_project_dir(user_id, str(item["dir_id"]))
            if not record:
                raise ValueError("project directory is not owned by this user")
            mode = item.get("mode") or record["mode"]
            if mode not in {"ro", "rw"} or (record["mode"] == "ro" and mode == "rw"):
                raise ValueError("Automation directory mode exceeds Project directory permission")
            if record["id"] in seen_dirs:
                raise ValueError("directory is already bound")
            seen_dirs.add(record["id"])
            normalized_dirs.append({"dir_id": record["id"], "label": record["label"], "mode": mode})
        normalized_hosts = []
        seen_hosts: set[str] = set()
        for item in hosts:
            if not isinstance(item, dict) or not item.get("host_id"):
                raise ValueError("each host binding needs a host_id")
            host = self.registry.get_remote_host(str(item["host_id"]), user_id)
            if not host or host.get("status") != "active":
                raise ValueError("remote host is not owned by this user")
            requested = item.get("allowed_operations") or []
            if not isinstance(requested, list) or any(not isinstance(operation, str) for operation in requested):
                raise ValueError("host allowed_operations must be a list of operations")
            station = STATION_OPERATIONS.get(host["connector_id"], set())
            registered = set(host["allowed_operations"])
            if any(operation not in station or operation not in registered for operation in requested):
                raise ValueError("host operations exceed the station and registration allowlist")
            if host["connector_id"] == "review" and any(operation in {"push_branch", "create_pr"} for operation in requested):
                raise ValueError("review station cannot push")
            if host["connector_id"] == "merge" and action == "prompt":
                raise ValueError("merge station cannot start a model turn")
            if host["id"] in seen_hosts:
                raise ValueError("host is already bound")
            seen_hosts.add(host["id"])
            normalized_hosts.append({"host_id": host["id"], "allowed_operations": requested})
        return {"directories": normalized_dirs, "hosts": normalized_hosts}

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name", "")).strip()
        if not name or len(name) > 80:
            raise ValueError("name must contain 1-80 characters")
        trigger_kind = payload.get("trigger_kind", "schedule")
        if trigger_kind not in {"schedule", "event"}:
            raise ValueError("trigger_kind must be schedule or event")
        expression = str(payload.get("cron", "")).strip()
        if trigger_kind == "schedule" and (len(expression.split()) != 5 or not croniter.is_valid(expression)):
            raise ValueError("cron must be a valid five-field expression")
        if trigger_kind == "event":
            expression = ""
        event_source = str(payload.get("event_source") or "").strip()
        event_pattern = str(payload.get("event_pattern") or "").strip()
        event_filter = str(payload.get("event_filter") or "").strip()
        action = payload.get("action", "prompt")
        repository = str(payload.get("repository") or "").strip() or None
        credential_ref = str(payload.get("credential_ref") or "").strip() or None
        allowed_operations = payload.get("allowed_operations") or []
        output_operation = payload.get("output_operation") or None
        if (not isinstance(allowed_operations, list) or
                any(not isinstance(operation, str) or operation not in OPERATIONS for operation in allowed_operations)):
            raise ValueError("allowed_operations must contain registered GitHub operations")
        if repository and not REPOSITORY.fullmatch(repository):
            raise ValueError("repository must be owner/name")
        if allowed_operations and (not repository or not credential_ref):
            raise ValueError("connector operations require a repository and credential reference")
        if output_operation and action != "prompt":
            raise ValueError("output_operation requires a prompt action")
        if output_operation and output_operation not in allowed_operations:
            raise ValueError("output_operation must be declared in allowed_operations")
        if output_operation and output_operation not in OUTPUT_SHAPES:
            raise ValueError("output_operation must be comment_issue, create_pr, or review_pr")
        if trigger_kind == "event":
            if not event_source or len(event_source) > 80 or not event_pattern or len(event_pattern) > 100:
                raise ValueError("event source and pattern are required")
            if event_pattern != "*" and (event_pattern.count("*") > 1 or
                                          ("*" in event_pattern and not event_pattern.endswith(".*"))):
                raise ValueError("event pattern must be exact, one-level wildcard, or *")
            if event_filter:
                try:
                    jmespath.compile(event_filter)
                except jmespath.exceptions.JMESPathError as exc:
                    raise ValueError("invalid event filter") from exc
        zone = str(payload.get("timezone") or "UTC")
        try:
            ZoneInfo(zone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("timezone must be an IANA timezone") from exc
        if action not in {"prompt", "script"}:
            raise ValueError("action must be prompt or script")
        if action == "script" and payload.get("script_id") == "merge_guard" and "merge_pr" not in allowed_operations:
            raise ValueError("merge_guard requires the declared merge_pr operation")
        profile = get_profile(payload.get("profile"))
        project_id = payload.get("project_id") or None
        user_id = payload.get("user_id")
        if project_id and not self.registry.get_project(project_id, user_id):
            raise ValueError("project not found")
        prompt = str(payload.get("prompt") or "").strip()
        script_id = payload.get("script_id")
        if action == "prompt" and (not prompt or len(prompt) > 10000):
            raise ValueError("prompt must contain 1-10000 characters")
        if action == "script" and script_id not in SCRIPT_IDS:
            raise ValueError("script_id must name a registered script")
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        directories = payload.get("directories") or []
        hosts = payload.get("hosts") or []
        bindings = self._normalize_bindings(user_id, directories, hosts, action) if directories or hosts else None
        value = self.registry.create_automation({"name": name, "cron": expression, "timezone": zone,
                                                  "user_id": user_id,
                                                  "action": action, "profile": profile.name,
                                                  "project_id": project_id, "prompt": prompt if action == "prompt" else None,
                                                  "script_id": script_id if action == "script" else None,
                                                  "trigger_kind": trigger_kind,
                                                  "event_source": event_source or None,
                                                  "event_pattern": event_pattern or None,
                                                  "event_filter": event_filter or None,
                                                  "repository": repository, "credential_ref": credential_ref,
                                                  "allowed_operations": allowed_operations,
                                                  "output_operation": output_operation,
                                                  "enabled": enabled}, self._minute(time.time()))
        if bindings:
            self.registry.save_automation_access(value["id"], user_id, bindings["directories"], bindings["hosts"])
            value = self.registry.get_automation(value["id"], user_id)
        self._notify()
        return value

    def bind_access(self, automation_id: str, user_id: str, directories: list[dict[str, Any]], hosts: list[dict[str, Any]]) -> dict[str, Any]:
        automation = self.registry.get_automation(automation_id, user_id)
        if not automation:
            raise ValueError("automation not found")
        bindings = self._normalize_bindings(user_id, directories, hosts, automation["action"])
        self.registry.save_automation_access(automation_id, user_id, bindings["directories"], bindings["hosts"])
        self._notify()
        return self.registry.get_automation(automation_id, user_id)  # type: ignore[return-value]

    def set_enabled(self, automation_id: str, enabled: Any, user_id: str | None = None) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        if user_id is not None and not self.registry.get_automation(automation_id, user_id):
            raise ValueError("automation not found")
        result = self.registry.set_automation_enabled(automation_id, enabled, self._minute(time.time()))
        self._notify()
        return result

    def archive(self, automation_id: str, user_id: str | None = None) -> dict[str, Any]:
        if user_id is not None and not self.registry.get_automation(automation_id, user_id):
            raise ValueError("automation not found")
        result = self.registry.archive_automation(automation_id)
        self._notify()
        return result

    def run_now(self, automation_id: str, user_id: str | None = None) -> dict[str, Any]:
        automation = self.registry.get_automation(automation_id, user_id)
        if not automation:
            raise ValueError("automation not found")
        blocked = self._owner_block(automation)
        if blocked:
            raise ValueError(blocked)
        work, environment = self._paths(automation_id, automation.get("user_id"))
        run = self.registry.claim_automation_run(automation_id, "manual", f"manual:{uuid.uuid4()}",
                                                 int(time.time()), str(work), str(environment))
        self._notify()
        if run["status"] == "accepted":
            self._launch_async(run["id"])
        return run

    @staticmethod
    def _event_matches(pattern: str, key: str) -> bool:
        if pattern == "*" or pattern == key:
            return True
        return pattern.endswith(".*") and key.startswith(pattern[:-1]) and "." not in key[len(pattern) - 1:]

    def receive_event(self, source: str, external_id: str, event_key: str, payload: dict[str, Any],
                      body_sha256: str) -> list[dict[str, Any]]:
        envelope = self.registry.record_automation_delivery(source, external_id, body_sha256, event_key, payload)
        if envelope["duplicate"]:
            return self.registry.runs_for_delivery(source, external_id)
        runs = []
        for automation in self.registry.list_automations():
            if not automation["enabled"] or automation["trigger_kind"] != "event" or automation["event_source"] != source:
                continue
            if not self._event_matches(automation["event_pattern"], envelope["event_key"]):
                continue
            if automation["event_filter"] and not jmespath.search(automation["event_filter"], envelope["payload"]):
                continue
            if self._owner_block(automation):
                continue
            work, environment = self._paths(automation["id"], automation.get("user_id"))
            event = {"source": source, "external_id": external_id, "event_key": event_key,
                     "title": str(payload.get("title", ""))[:500], "url": str(payload.get("url", ""))[:1000],
                     "number": payload.get("number"), "repository": str(payload.get("repository", ""))[:200],
                     "label": str(payload.get("label", ""))[:80],
                     "review_state": str(payload.get("review_state", ""))[:40],
                     "head_sha": str(payload.get("head_sha", ""))[:40]}
            run = self.registry.claim_automation_run(automation["id"], "event", f"event:{source}:{external_id}",
                                                     int(time.time()), str(work), str(environment), event)
            runs.append(run)
            if run["status"] == "accepted" and not envelope["duplicate"]:
                self._launch_async(run["id"])
        self._notify()
        return runs

    def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock_file = (self.root / "automation-scheduler.lock").open("a+")
        try:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lock_file.close()
            self._lock_file = None
            raise RuntimeError("another automation scheduler owns this data root") from exc
        self._recover()
        self._worker = threading.Thread(target=self._loop, name="aicenter-automation", daemon=True)
        self._worker.start()

    def run_once(self, at: float | None = None) -> None:
        """Run one scheduler cycle synchronously for service startup/tests."""
        self.tick(at)
        self.sync_runs()

    def stop(self) -> None:
        self._stop.set()
        if self._worker:
            self._worker.join(timeout=5)
        if self._lock_file:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            self._lock_file.close()
            self._lock_file = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
                self.sync_runs()
                self.last_error = None
            except Exception as exc:
                self.last_error = str(exc)
            self._stop.wait(2)

    def tick(self, at: float | None = None) -> None:
        current = self._minute(time.time() if at is None else at)
        for automation in self.registry.list_automations():
            if not automation["enabled"] or automation["trigger_kind"] != "schedule":
                continue
            checked = automation["last_checked_utc"]
            if checked < current - 600:
                self.registry.audit("automation", automation["id"], "missed_schedule_window",
                                    {"from": checked, "to": current - 600})
            start = max(checked + 60, current - 600 + 60)
            zone = ZoneInfo(automation["timezone"])
            work, environment = self._paths(automation["id"], automation.get("user_id"))
            for planned in range(start, current + 1, 60):
                local_time = datetime.fromtimestamp(planned, timezone.utc).astimezone(zone)
                if not croniter.match(automation["cron"], local_time):
                    continue
                if self._owner_block(automation):
                    break
                try:
                    run = self.registry.claim_automation_run(automation["id"], "schedule", f"schedule:{planned}",
                                                             planned, str(work), str(environment))
                except ValueError:
                    break
                self._notify()
                if run["status"] == "accepted":
                    self._launch_async(run["id"])
            self.registry.update_automation_cursor(automation["id"], automation["version"], current)

    def _recover(self) -> None:
        for run in self.registry.active_automation_runs():
            if run["definition"]["action"] == "script" and run["status"] == "running":
                self.registry.update_automation_run(run["id"], status="unknown",
                                                    error="script execution ended without a persisted result")
                continue
            if run["status"] == "accepted":
                self._launch_async(run["id"])
            elif run["status"] == "starting":
                command = self.registry.get_command(run["command_id"]) if run["command_id"] else None
                if command and command["status"] == "dispatching":
                    self.registry.update_automation_run(run["id"], status="unknown", error="native submission was in progress during restart")
                elif command is None:
                    self._launch_async(run["id"])

    def _launch_async(self, run_id: str) -> None:
        threading.Thread(target=self._launch, args=(run_id,), name=f"automation-run-{run_id}", daemon=True).start()

    def _prepare_directories(self, run: dict[str, Any]) -> None:
        automation = self.registry.get_automation(run["automation_id"])
        work, environment = self._paths(run["automation_id"], automation.get("user_id") if automation else None)
        if run["workspace"] != str(work) or run["environment"] != str(environment):
            raise ValueError("run workspace does not match its automation")
        for path in (work.parent, work, environment):
            if path.is_symlink():
                raise ValueError("automation directories cannot be symlinks")
            path.mkdir(parents=True, exist_ok=True)
        (work / ".aicenter-tmp").mkdir(parents=True, exist_ok=True)

    def _launch(self, run_id: str) -> None:
        run = self.registry.get_automation_run(run_id)
        if not run:
            return
        if run["status"] == "accepted" and not self.registry.claim_automation_start(run_id):
            return
        run = self.registry.get_automation_run(run_id)
        if run["status"] != "starting":
            return
        try:
            self._prepare_directories(run)
            if run["definition"]["action"] == "script":
                if not self.registry.claim_automation_script(run_id):
                    return
                if run["definition"]["script_id"] == "merge_guard":
                    if not self.connector:
                        raise ValueError("GitHub connector is unavailable")
                    result = self.connector.merge_guard(run)
                    status = "unknown" if result.get("operationStatus") in {"unknown", "sent"} else "completed"
                else:
                    result = {"scheduledAt": datetime.fromtimestamp(run["planned_at_utc"], timezone.utc).isoformat(),
                              "observedAt": datetime.now(timezone.utc).isoformat()}
                    status = "completed"
                self.registry.update_automation_run(run_id, status=status, result=result)
            else:
                self._launch_prompt(run)
        except Exception as exc:
            self.registry.update_automation_run(run_id, status="failed", error=str(exc))
        self._notify()

    def _launch_prompt(self, run: dict[str, Any]) -> None:
        definition = run["definition"]
        if self.connector:
            self.connector.prepare_workspace(run)
        if definition.get("action") == "prompt" and any(item.get("connector_id") == "merge" for item in definition.get("hosts") or []):
            raise ValueError("merge station cannot start a model turn")
        automation = self.registry.get_automation(run["automation_id"])
        user_id = automation.get("user_id") if automation else None
        thread = self.registry.get_thread(run["thread_id"])
        if thread is None:
            stamp = datetime.fromtimestamp(run["planned_at_utc"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            self.registry.create_thread(run["workspace"], definition["profile"], thread_id=run["thread_id"],
                                        title=f"{definition['name']} - {stamp}", project_id=definition["project_id"],
                                        automation_id=run["automation_id"], automation_run_id=run["id"], user_id=user_id)
            self.broadcast({"kind": "registry/changed"})
        elif thread.get("automation_run_id") != run["id"] or thread["workspace"] != run["workspace"]:
            raise ValueError("automation thread mapping is inconsistent")
        if self.registry.get_command(run["command_id"]):
            return
        stamp = datetime.fromtimestamp(run["planned_at_utc"], timezone.utc).isoformat()
        text = Template(definition["prompt"]).safe_substitute(automation_name=definition["name"],
                                                              scheduled_at=stamp, run_id=run["id"],
                                                              event_key=(definition.get("event") or {}).get("event_key", ""),
                                                              external_id=(definition.get("event") or {}).get("external_id", ""),
                                                              event_title=(definition.get("event") or {}).get("title", ""),
                                                              event_url=(definition.get("event") or {}).get("url", ""))
        if definition.get("output_operation"):
            text += ("\n\nReturn only one valid JSON object for the configured connector action, with this shape: "
                     + OUTPUT_SHAPES[definition["output_operation"]])
        self.supervisor.submit({"id": run["command_id"], "thread_id": run["thread_id"],
                                "profile": definition["profile"], "text": text, "mode": "start", "user_id": user_id}, internal=True)

    def sync_runs(self) -> None:
        for run in self.registry.active_automation_runs():
            if run["definition"]["action"] == "script":
                if run["status"] == "starting":
                    self._launch_async(run["id"])
                continue
            command = self.registry.get_command(run["command_id"])
            if command is None:
                continue
            if command["status"] == "cancelled":
                self._set_run_status(run, "interrupted", result={"reason": "cancelled before native turn submission"})
                continue
            if command["status"] in {"failed", "unknown", "abandoned"}:
                status = "failed" if command["status"] == "failed" else "unknown"
                self._set_run_status(run, status, error=command.get("error"))
                continue
            if command["status"] != "submitted" or not command.get("native_turn_id"):
                continue
            thread = self.registry.get_thread(run["thread_id"])
            runtime = self.supervisor.runtimes.get(thread["user_id"]) if thread and thread.get("user_id") else self.supervisor.runtime
            if not thread or not thread.get("codex_thread_id") or not runtime or not runtime.healthy():
                continue
            try:
                page = runtime.request("thread/turns/list", {"threadId": thread["codex_thread_id"],
                                                              "limit": 20, "sortDirection": "desc", "itemsView": "summary"}, timeout=10)
            except Exception:
                continue
            turn = next((item for item in page.get("data", []) if item.get("id") == command["native_turn_id"]), None)
            if turn and turn.get("status") in {"completed", "failed", "interrupted"}:
                if turn["status"] == "completed" and run["definition"].get("output_operation"):
                    self._complete_output_operation(run, turn)
                else:
                    self._set_run_status(run, turn["status"], result={"nativeTurnId": turn["id"], "status": turn["status"]},
                                         error=(turn.get("error") or {}).get("message"))
            else:
                pending = any(item["thread_id"] == run["thread_id"] and item["status"] == "pending"
                              for item in self.registry.pending_list())
                self._set_run_status(run, "waiting_approval" if pending else "running")

    def _set_run_status(self, run: dict[str, Any], status: str, **fields: Any) -> None:
        if run["status"] == status and not fields:
            return
        self.registry.update_automation_run(run["id"], status=status, **fields)
        self._notify()

    def _complete_output_operation(self, run: dict[str, Any], turn: dict[str, Any]) -> None:
        if not self.connector:
            self._set_run_status(run, "failed", error="GitHub connector is unavailable")
            return
        text = next((item.get("text") for item in reversed(turn.get("items") or [])
                     if item.get("type") == "agentMessage" and item.get("text")), None)
        if not text:
            self._set_run_status(run, "failed", error="prompt did not return an agent message")
            return
        try:
            output = json.loads(text)
            if not isinstance(output, dict):
                raise ValueError("prompt output must be a JSON object")
            operation = run["definition"]["output_operation"]
            event = run["definition"].get("event") or {}
            if operation == "create_pr":
                pushed = self.connector.execute(run, "push_branch", {}, f"push:{turn['id']}")
                if pushed["status"] != "completed":
                    status = "unknown" if pushed["status"] in {"unknown", "sent"} else "failed"
                    self._set_run_status(run, status, result={"nativeTurnId": turn["id"], "operationId": pushed["id"]})
                    return
                settings = (self.connector.config.get("repositories") or {}).get(run["definition"]["repository"]) or {}
                output["head"] = pushed["result"]["head"]
                output["base"] = settings.get("base_ref") or "main"
            if operation in {"comment_issue", "add_label", "review_pr"}:
                output["number"] = event["number"]
            if operation == "review_pr":
                repository = run["definition"]["repository"]
                pull = self.connector.read(run["definition"]["credential_ref"], repository,
                                           f"/repos/{repository}/pulls/{event['number']}")
                output["head_sha"] = pull["head"]["sha"]
            record = self.connector.execute(run, operation, output, f"output:{turn['id']}")
            if (operation == "comment_issue" and output.get("ready") is True and
                    "add_label" in run["definition"].get("allowed_operations", [])):
                settings = (self.connector.config.get("repositories") or {}).get(run["definition"]["repository"]) or {}
                label = settings.get("ready_label")
                if not label:
                    raise ValueError("ready label is not configured")
                labeled = self.connector.execute(run, "add_label", {"number": event["number"], "label": label},
                                                  f"ready-label:{turn['id']}")
                if labeled["status"] != "completed":
                    status = "unknown" if labeled["status"] in {"unknown", "sent"} else "failed"
                    self._set_run_status(run, status, result={"nativeTurnId": turn["id"], "operationId": labeled["id"]})
                    return
        except Exception as exc:
            self._set_run_status(run, "failed", error=str(exc))
            return
        status = "completed" if record["status"] == "completed" else "unknown" if record["status"] in {"unknown", "sent"} else "failed"
        self._set_run_status(run, status, result={"nativeTurnId": turn["id"], "operationId": record["id"], "operationStatus": record["status"]})

    def _notify(self) -> None:
        self.broadcast({"kind": "automation/changed"})
