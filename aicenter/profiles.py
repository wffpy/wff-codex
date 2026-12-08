"""Server-owned profile policy.

Profiles are deliberately small and allowlisted.  Request payloads cannot
override the fields that define the isolation boundary.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any


APPROVAL_MODES = {"ask", "approve", "full"}


def get_approval_mode(name: str | None) -> str:
    mode = name or "ask"
    if mode not in APPROVAL_MODES:
        raise ValueError(f"approval_mode must be one of: {', '.join(sorted(APPROVAL_MODES))}")
    return mode


@dataclass(frozen=True)
class Profile:
    name: str
    sandbox: str
    approval_policy: str
    approvals_reviewer: str
    allowed_tools: tuple[str, ...]
    model: str | None = None
    remote_mcp: bool = False

    def permission_config(self, cwd: str, root: Path, automation_env: str | None = None, approval_mode: str = "ask") -> dict[str, Any]:
        get_approval_mode(approval_mode)
        root = root.resolve()
        workspace = Path(cwd).resolve()
        if not workspace.is_relative_to((root / "workspaces").resolve()):
            raise ValueError("workspace must be below the managed workspaces root")
        filesystem = {
            ":minimal": "read",
            str(root / "workspaces"): "deny",
            str(workspace): "read" if self.name == "survey" else "write",
            str(root / "codex" / "default" / "tmp"): "read",
        }
        if automation_env is not None:
            environment = Path(automation_env).resolve()
            if (workspace.name != "work" or environment.name != "env" or workspace.parent != environment.parent
                    or workspace.parent.parent != root / "workspaces" / "automation"):
                raise ValueError("automation environment must match its managed workspace")
            filesystem[str(environment)] = "read" if self.name == "survey" else "write"
        return {
            "permissions": {
                "aicenter_workspace": {
                    "filesystem": filesystem,
                    "network": {
                        "enabled": automation_env is None,
                        "mode": "limited",
                    },
                }
            },
            "shell_environment_policy": {
                "inherit": "core",
                "set": {"TMPDIR": str(workspace / ".aicenter-tmp"), **({"AICENTER_AUTOMATION_ENV": str(environment)} if automation_env else {})},
                "exclude": ["DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY"],
            },
        }

    def thread_params(self, cwd: str, root: Path, automation_env: str | None = None, approval_mode: str = "ask") -> dict[str, Any]:
        approval_mode = get_approval_mode(approval_mode)
        params: dict[str, Any] = {
            "cwd": cwd,
            "permissions": "aicenter_workspace",
            "config": self.permission_config(cwd, root, automation_env, approval_mode),
            "approvalPolicy": "never" if approval_mode == "full" else "on-request",
            "approvalsReviewer": "auto_review" if approval_mode == "approve" else "user",
            "ephemeral": False,
        }
        if self.model:
            params["model"] = self.model
        return params

    def turn_params(self, thread_id: str, text: str, cwd: str, approval_mode: str = "ask") -> dict[str, Any]:
        approval_mode = get_approval_mode(approval_mode)
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text}],
            "cwd": cwd,
            "permissions": "aicenter_workspace",
            "approvalPolicy": "never" if approval_mode == "full" else "on-request",
            "approvalsReviewer": "auto_review" if approval_mode == "approve" else "user",
        }
        if self.model:
            params["model"] = self.model
        return params


PROFILES: dict[str, Profile] = {
    "code": Profile(
        "code", "workspace-write", "on-request", "user", ("shell", "files"),
    ),
    "ops": Profile(
        "ops", "workspace-write", "on-request", "user", ("shell", "files", "remote"),
        remote_mcp=True,
    ),
    "survey": Profile(
        "survey", "read-only", "never", "user", ("files", "remote"),
        remote_mcp=True,
    ),
}


def get_profile(name: str | None) -> Profile:
    profile = PROFILES.get(name or "code")
    if profile is None:
        raise ValueError(f"profile must be one of: {', '.join(sorted(PROFILES))}")
    return profile
