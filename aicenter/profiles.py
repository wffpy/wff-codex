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

    def permission_config(self, cwd: str, root: Path, automation_env: str | None = None, approval_mode: str = "ask", secret_env_keys: tuple[str, ...] = ()) -> dict[str, Any]:
        get_approval_mode(approval_mode)
        root = root.resolve()
        workspace = Path(cwd).resolve()
        if not _managed_workspace(workspace, root):
            raise ValueError("workspace must be below the managed workspaces root")
        filesystem = {
            ":minimal": "read",
            str(root / "workspaces"): "deny",
            str(root / "users"): "deny",
            str(workspace): "read" if self.name == "survey" else "write",
            str(root / "codex" / "default" / "tmp"): "read",
        }
        helper_root = _sandbox_helper_root(workspace, root)
        if helper_root is not None:
            filesystem[str(helper_root)] = "read"
        if automation_env is not None:
            environment = Path(automation_env).resolve()
            if not _automation_pair(workspace, environment, root):
                raise ValueError("automation environment must match its managed workspace")
            filesystem[str(environment)] = "read" if self.name == "survey" else "write"
        excluded = ["DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", *secret_env_keys]
        return {
            "permissions": {
                "aicenter_workspace": {
                    "filesystem": filesystem,
                    "network": {
                        "enabled": True,
                        "mode": "limited",
                    },
                }
            },
            "shell_environment_policy": {
                "inherit": "core",
                "set": {"TMPDIR": str(workspace / ".aicenter-tmp"), **({"AICENTER_AUTOMATION_ENV": str(environment)} if automation_env else {})},
                "exclude": excluded,
            },
        }

    def thread_params(self, cwd: str, root: Path, automation_env: str | None = None, approval_mode: str = "ask", secret_env_keys: tuple[str, ...] = ()) -> dict[str, Any]:
        approval_mode = get_approval_mode(approval_mode)
        params: dict[str, Any] = {
            "cwd": cwd,
            "permissions": "aicenter_workspace",
            "config": self.permission_config(cwd, root, automation_env, approval_mode, secret_env_keys),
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


def _sandbox_helper_root(workspace: Path, root: Path) -> Path | None:
    """Readable directory that contains the Codex sandbox helper.

    A deny rule on ``users`` is mounted over that whole tree after narrower
    read grants, so the helper cannot live there. It lives under ``codex/``.
    """
    try:
        parts = workspace.relative_to(root / "users").parts
    except ValueError:
        return None
    if not (len(parts) >= 4 and parts[1] == "workspaces"):
        return None
    user_id = parts[0]
    legacy = root / "users" / user_id / "codex-home"
    if legacy.is_symlink():
        target = legacy.resolve()
        if target.is_relative_to((root / "codex").resolve()):
            return target / "tmp"
    return root / "codex" / "users" / user_id / "tmp"


def runtime_codex_home(root: Path, user_id: str) -> Path:
    """CODEX_HOME outside the denied users tree. A real legacy directory is moved once."""
    root = root.resolve()
    legacy = root / "users" / user_id / "codex-home"
    if legacy.is_symlink():
        target = legacy.resolve()
        if target.is_relative_to(root / "codex"):
            return target
    managed = root / "codex" / "users" / user_id
    if legacy.is_dir() and not legacy.is_symlink() and not managed.exists():
        managed.parent.mkdir(parents=True, exist_ok=True)
        legacy.rename(managed)
        legacy.symlink_to(managed, target_is_directory=True)
    managed.mkdir(parents=True, exist_ok=True)
    return managed


def _managed_workspace(workspace: Path, root: Path) -> bool:
    if workspace.is_relative_to(root / "workspaces"):
        return True
    try:
        parts = workspace.relative_to(root / "users").parts
    except ValueError:
        return False
    return len(parts) >= 4 and parts[1] == "workspaces"


def _automation_pair(workspace: Path, environment: Path, root: Path) -> bool:
    if workspace.name != "work" or environment.name != "env" or workspace.parent != environment.parent:
        return False
    parent = workspace.parent.parent
    if parent == root / "workspaces" / "automation":
        return True
    try:
        parts = parent.relative_to(root / "users").parts
    except ValueError:
        return False
    return len(parts) == 3 and parts[1:] == ("workspaces", "automation")


def get_profile(name: str | None) -> Profile:
    profile = PROFILES.get(name or "code")
    if profile is None:
        raise ValueError(f"profile must be one of: {', '.join(sorted(PROFILES))}")
    return profile
