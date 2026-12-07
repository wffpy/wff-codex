"""Server-owned profile policy.

Profiles are deliberately small and allowlisted.  Request payloads cannot
override the fields that define the isolation boundary.
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Profile:
    name: str
    sandbox: str
    approval_policy: str
    approvals_reviewer: str
    allowed_tools: tuple[str, ...]
    model: str | None = None
    remote_mcp: bool = False

    def thread_params(self, cwd: str) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": cwd,
            "sandbox": self.sandbox,
            "approvalPolicy": self.approval_policy,
            "approvalsReviewer": self.approvals_reviewer,
            "ephemeral": False,
        }
        if self.model:
            params["model"] = self.model
        return params

    def turn_params(self, thread_id: str, text: str, cwd: str) -> dict[str, Any]:
        if self.sandbox == "read-only":
            sandbox_policy: dict[str, Any] = {"type": "readOnly", "networkAccess": False}
        else:
            sandbox_policy = {
                "type": "workspaceWrite",
                "writableRoots": [cwd],
                "networkAccess": False,
                "excludeTmpdirEnvVar": True,
                "excludeSlashTmp": True,
            }
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text}],
            "cwd": cwd,
            "sandboxPolicy": sandbox_policy,
            "approvalPolicy": self.approval_policy,
            "approvalsReviewer": self.approvals_reviewer,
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
