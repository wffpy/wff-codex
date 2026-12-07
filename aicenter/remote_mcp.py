"""Trusted remote MCP bridge over newline-delimited JSON-RPC on stdio.

Observation tools execute immediately. Change tools create a Registry
operation in ``pending_approval`` and return its operation id; the Gateway's
approval endpoint is the only path that can execute it.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from .remote import CHANGE_OPERATIONS, RemoteManager
from .storage import Registry


TOOLS = [
    {"name": "remote_connectivity", "description": "Check a registered host connection", "inputSchema": {"type": "object", "required": ["host"]}},
    {"name": "remote_processes", "description": "Read the fixed process listing from a registered host", "inputSchema": {"type": "object", "required": ["host"]}},
    {"name": "remote_disk", "description": "Read disk usage from a registered host", "inputSchema": {"type": "object", "required": ["host"]}},
    {"name": "remote_logs", "description": "Read a bounded /var/log tail from a registered host", "inputSchema": {"type": "object", "required": ["host", "path"]}},
    {"name": "remote_command", "description": "Request a registered-host command; approval is required before execution", "inputSchema": {"type": "object", "required": ["host", "command"]}},
    {"name": "remote_write_file", "description": "Request a registered-host file change; approval is required before execution", "inputSchema": {"type": "object", "required": ["host", "path", "content"]}},
    {"name": "remote_install", "description": "Request a registered-host install; approval is required before execution", "inputSchema": {"type": "object", "required": ["host", "package"]}},
    {"name": "remote_restart", "description": "Request a registered-host restart; approval is required before execution", "inputSchema": {"type": "object", "required": ["host", "service"]}},
]


def _result(value: Any, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=True)}], "isError": is_error}


def dispatch(manager: RemoteManager, method: str, params: dict[str, Any]) -> Any:
    if method == "initialize":
        return {"protocolVersion": "2025-06-18", "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "aicenter-remote", "version": "0.1.0"}}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"tools": TOOLS}
    if method != "tools/call":
        raise ValueError(f"unsupported MCP method: {method}")
    name = params.get("name", "")
    args = dict(params.get("arguments") or {})
    mapping = {
        "remote_connectivity": "connectivity", "remote_processes": "processes", "remote_disk": "disk", "remote_logs": "logs",
        "remote_command": "command", "remote_write_file": "write_file", "remote_install": "install", "remote_restart": "restart",
    }
    operation = mapping.get(name)
    if not operation:
        raise ValueError("tool is not registered")
    host = args.pop("host", None)
    if not host:
        raise ValueError("host is required")
    record = manager.create(host, operation, args)
    if operation in CHANGE_OPERATIONS:
        return _result({"operationId": record["id"], "status": "pending_approval", "approvalRequired": True})
    return _result(record.get("result") or record)


def main() -> None:
    root = Path(os.environ.get("AICENTER_ROOT", ".aicenter")).resolve()
    hosts_path = root / "remote-hosts.json"
    hosts = json.loads(hosts_path.read_text()) if hosts_path.exists() else {}
    manager = RemoteManager(Registry(root / "registry.db"), hosts)
    for line in sys.stdin:
        request: dict[str, Any] = {}
        try:
            request = json.loads(line)
            response = dispatch(manager, request.get("method", ""), request.get("params") or {})
            if "id" in request:
                print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": response}), flush=True)
        except Exception as exc:
            if "id" in request:
                print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32603, "message": str(exc)}}), flush=True)


if __name__ == "__main__":
    main()
