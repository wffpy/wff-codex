"""Native approval response shaping and workspace-boundary checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _inside_workspace(path: str | None, workspace: str) -> bool:
    if not path:
        return False
    candidate = Path(path)
    return candidate.is_absolute() and candidate.resolve().is_relative_to(Path(workspace).resolve())


def can_accept(pending: dict[str, Any], thread: dict[str, Any] | None) -> bool:
    if not thread:
        return False
    method = pending["method"]
    params = pending["params"]
    if method == "item/commandExecution/requestApproval":
        decisions = params.get("availableDecisions")
        network_context = params.get("networkApprovalContext")
        if network_context is not None:
            return (
                thread.get("approval_mode", "ask") == "ask"
                and isinstance(network_context.get("host"), str)
                and bool(network_context["host"].strip())
                and decisions is not None
                and "accept" in decisions
            )
        return (
            thread["profile"] != "survey"
            and params.get("kind", "command") in {"command", "humanCommand", "writeStdin"}
            and (decisions is None or "accept" in decisions)
            and _inside_workspace(params.get("cwd"), thread["workspace"])
            and not params.get("additionalPermissions")
        )
    if method == "item/fileChange/requestApproval":
        return thread["profile"] != "survey" and _inside_workspace(params.get("grantRoot"), thread["workspace"])
    if method == "mcpServer/elicitation/request":
        return thread["profile"] == "ops" and params.get("serverName") == "aicenter-remote"
    return False


def rejection_action(pending: dict[str, Any]) -> str | None:
    if pending["method"] != "item/commandExecution/requestApproval":
        return "decline"
    decisions = pending["params"].get("availableDecisions")
    if decisions is None or "decline" in decisions:
        return "decline"
    if "cancel" in decisions:
        return "cancel"
    return None


def response_for(pending: dict[str, Any], thread: dict[str, Any] | None, action: str, content: Any = None) -> dict[str, Any]:
    method = pending["method"]
    if action not in {"accept", "decline", "cancel", "answer"}:
        raise ValueError("unsupported request action")
    if action == "accept" and not can_accept(pending, thread):
        raise PermissionError("approval would exceed the chat workspace or profile boundary")
    if method == "item/commandExecution/requestApproval":
        # Older clients send decline; a native cancel-only prompt must receive
        # cancel rather than an unsupported decision. Never persist a policy.
        decision = rejection_action(pending) if action == "decline" else action
        decisions = pending["params"].get("availableDecisions")
        if decision not in {"accept", "decline", "cancel"} or (decisions is not None and decision not in decisions):
            raise ValueError("decision is not available for this native request")
        return {"decision": decision}
    if action == "cancel":
        raise ValueError("cancel is only supported for command approvals")
    if method == "item/fileChange/requestApproval":
        if action == "answer":
            raise ValueError("this request requires accept or decline")
        return {"decision": action}
    if method == "mcpServer/elicitation/request":
        if action == "answer":
            raise ValueError("this request requires accept or decline")
        return {"action": action, "content": content if action == "accept" else None, "_meta": None}
    if method == "item/permissions/requestApproval":
        if action != "decline":
            raise PermissionError("permission expansion is not available through the web UI")
        return {"permissions": {}, "scope": "turn"}
    if method == "item/tool/requestUserInput":
        if action != "answer" or not isinstance(content, dict):
            raise ValueError("answers are required")
        questions = pending["params"].get("questions", [])
        answer_ids = {question["id"] for question in questions}
        if set(content) != answer_ids or not all(isinstance(value, list) and all(isinstance(text, str) for text in value) for value in content.values()):
            raise ValueError("answers must match the requested questions")
        return {"answers": {key: {"answers": value} for key, value in content.items()}}
    raise ValueError("unsupported native request type")
