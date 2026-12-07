"""Registered-host operations with per-call approval and reconciliation."""

from __future__ import annotations

import subprocess
import base64
import re
import shlex
from typing import Any


OBSERVATION_OPERATIONS = {"connectivity", "processes", "disk", "logs"}
CHANGE_OPERATIONS = {"command", "write_file", "install", "restart"}


class RemoteManager:
    def __init__(self, registry: Any, allowed_hosts: dict[str, dict[str, Any]] | None = None):
        self.registry = registry
        self.allowed_hosts = allowed_hosts or {}

    def create(self, host: str, operation: str, parameters: dict[str, Any], thread_id: str | None = None) -> dict[str, Any]:
        if host not in self.allowed_hosts:
            raise ValueError("host is not registered")
        if operation not in OBSERVATION_OPERATIONS | CHANGE_OPERATIONS:
            raise ValueError("operation is not registered")
        record = self.registry.create_operation(host, operation, parameters, thread_id)
        if operation in OBSERVATION_OPERATIONS:
            return self.execute(record["id"])
        return record

    def approve(self, operation_id: str, accepted: bool) -> dict[str, Any]:
        record = self.registry.operation(operation_id)
        if not record or record["status"] != "pending_approval":
            raise ValueError("operation is not awaiting approval")
        if not accepted:
            return self.registry.update_operation(operation_id, status="rejected", result={"accepted": False})
        return self.execute(operation_id)

    def execute(self, operation_id: str) -> dict[str, Any]:
        record = self.registry.operation(operation_id)
        if not record:
            raise ValueError("operation not found")
        host_config = self.allowed_hosts[record["host"]]
        user = host_config.get("user", "root")
        address = host_config.get("address", record["host"])
        try:
            command = self._command(record["operation"], record["parameters"])
        except ValueError as exc:
            return self.registry.update_operation(operation_id, status="failed", result={"error": str(exc)})  # type: ignore[return-value]
        self.registry.update_operation(operation_id, status="sent")
        try:
            completed = subprocess.run(["ssh", f"{user}@{address}", "--", command], text=True, capture_output=True, timeout=host_config.get("timeout", 30), check=False)
            result = {"returncode": completed.returncode, "stdout": completed.stdout[-20000:], "stderr": completed.stderr[-20000:]}
            status = "completed" if completed.returncode == 0 else "failed"
        except subprocess.TimeoutExpired as exc:
            result = {"error": str(exc)}
            status = "unknown"
        except OSError as exc:
            result = {"error": str(exc)}
            status = "unknown"
        return self.registry.update_operation(operation_id, status=status, result=result)  # type: ignore[return-value]

    @staticmethod
    def _command(operation: str, parameters: dict[str, Any]) -> str:
        if operation == "connectivity":
            return "true"
        if operation == "processes":
            return "ps -eo pid,comm,args --no-headers | head -200"
        if operation == "disk":
            return "df -P -h"
        if operation == "logs":
            path = str(parameters.get("path", ""))
            if not path.startswith("/var/log/"):
                raise ValueError("logs are limited to /var/log")
            return f"tail -n {min(int(parameters.get('lines', 100)), 500)} -- {path}"
        if operation == "command":
            command = str(parameters.get("command", "")).strip()
            if not command or "\x00" in command:
                raise ValueError("command is empty")
            return command
        if operation == "write_file":
            path = str(parameters.get("path", ""))
            content = str(parameters.get("content", ""))
            if not path.startswith("/") or "\x00" in path or "\x00" in content:
                raise ValueError("write_file requires an absolute path and valid content")
            encoded = base64.b64encode(content.encode()).decode()
            return f"printf %s {shlex.quote(encoded)} | base64 -d > {shlex.quote(path)}"
        if operation == "install":
            package = str(parameters.get("package", ""))
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:_-]{0,127}", package):
                raise ValueError("package name is not allowlisted")
            return f"apt-get install -y -- {shlex.quote(package)}"
        if operation == "restart":
            service = str(parameters.get("service", ""))
            if not re.fullmatch(r"[A-Za-z0-9_.@:-]{1,128}", service):
                raise ValueError("service name is not allowlisted")
            return f"systemctl restart -- {shlex.quote(service)}"
        raise ValueError("change operation is not enabled")
