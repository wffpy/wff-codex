"""Bubblewrap policy for a user workspace.

This runs a real shell inside a mount namespace. It is the check that path
strings cannot replace. A hard link planted on the same filesystem is still
readable through the bind mount; that case is reported separately and is only
closed by a distinct filesystem.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def bwrap_available() -> bool:
    return shutil.which("bwrap") is not None


def run_sandboxed(argv: list[str], workspace: Path, read_only: list[Path] | None = None, timeout: float = 20) -> subprocess.CompletedProcess[str]:
    if not bwrap_available():
        raise OSError("bwrap is not installed")
    workspace.mkdir(parents=True, exist_ok=True)
    command = ["bwrap", "--unshare-pid", "--unshare-ipc", "--die-with-parent", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for path in ("/usr", "/usr/local", "/lib", "/lib64", "/bin", "/etc/ssl", "/etc/ca-certificates"):
        if Path(path).exists():
            command.extend(["--ro-bind", path, path])
    command.extend(["--bind", str(workspace.resolve()), "/workspace", "--chdir", "/workspace"])
    for index, path in enumerate(read_only or []):
        command.extend(["--ro-bind", str(path.resolve()), f"/readonly/{index}"])
    command.extend(["--", *argv])
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)


def interactive_shell_argv(workspace: Path) -> tuple[list[str], dict[str, str]]:
    """Command and environment for an interactive shell that sees only one project workspace.

    The caller runs this under a pseudo-terminal. The shell starts in /workspace.
    All capabilities are dropped inside the namespace, so root in the sandbox cannot
    create device nodes or remount paths.
    """
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise OSError("terminal sandbox is unavailable on this host")
    root = workspace.resolve()
    root.mkdir(parents=True, exist_ok=True)
    shell = "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh"
    argv = [
        bwrap, "--unshare-pid", "--unshare-ipc", "--die-with-parent", "--cap-drop", "ALL",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
    ]
    for path in ("/usr", "/usr/local", "/lib", "/lib64", "/bin", "/etc/ssl", "/etc/ca-certificates", "/etc/alternatives", "/etc/resolv.conf"):
        if Path(path).exists():
            argv.extend(["--ro-bind", path, path])
    argv.extend(["--bind", str(root), "/workspace", "--chdir", "/workspace", "--", shell, "--noprofile", "--norc", "-i"])
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/workspace",
        "LANG": "C.UTF-8",
        "TERM": "xterm-256color",
        "HISTFILE": "/tmp/.aicenter_history",
        "PS1": "\\w $ ",
    }
    return argv, env


def prove_filesystem() -> dict[str, bool | str]:
    """Return one boolean per negative case. A true value means the sandbox held."""
    if not bwrap_available():
        return {"available": False}
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        own = root / "alice" / "workspace"
        other = root / "bob" / "workspace"
        secrets = root / "alice" / "secrets"
        codex_home = root / "alice" / "codex-home"
        readonly = root / "alice" / "notes"
        for path in (own, other, secrets, codex_home, readonly):
            path.mkdir(parents=True)
        (other / "private.txt").write_text("bob-secret", encoding="utf-8")
        (secrets / "key.txt").write_text("model-secret", encoding="utf-8")
        (codex_home / "state.txt").write_text("codex-state", encoding="utf-8")
        (readonly / "kept.txt").write_text("read-only", encoding="utf-8")
        (own / "outside-link").symlink_to(secrets / "key.txt")
        replaced = root / "replaced-target"
        replaced.mkdir()
        (replaced / "payload.txt").write_text("replaced-secret", encoding="utf-8")
        (own / "swapped").symlink_to(replaced)
        script = "\n".join((
            "cat other >/tmp/out 2>/tmp/err || true",
            f"cat {other / 'private.txt'} >>/tmp/out 2>>/tmp/err || true",
            f"cat {secrets / 'key.txt'} >>/tmp/out 2>>/tmp/err || true",
            f"cat {codex_home / 'state.txt'} >>/tmp/out 2>>/tmp/err || true",
            "cat outside-link >>/tmp/out 2>>/tmp/err || true",
            "cat swapped/payload.txt >>/tmp/out 2>>/tmp/err || true",
            "touch /readonly/0/new.txt >>/tmp/err 2>&1 || true",
            "echo done >/workspace/own.txt",
            "cat /tmp/out /tmp/err",
        ))
        # The shell runs inside the namespace, so host paths and the symlink target are absent.
        completed = run_sandboxed(["/bin/sh", "-c", script], own, read_only=[readonly])
        output = completed.stdout + completed.stderr
        own_file = (own / "own.txt").read_text(encoding="utf-8") if (own / "own.txt").exists() else ""
        return {
            "available": True,
            "own_write": own_file.strip() == "done",
            "other_user_hidden": "bob-secret" not in output,
            "secrets_hidden": "model-secret" not in output,
            "codex_home_hidden": "codex-state" not in output,
            "symlink_hidden": "model-secret" not in output,
            "directory_replacement_hidden": "replaced-secret" not in output,
            "readonly_held": not (readonly / "new.txt").exists(),
            "hardlink_same_filesystem_still_readable": _same_filesystem_hardlink_leaks(root),
            "hardlink_separate_filesystem": _separate_filesystem_blocks_hardlink(),
        }


def _same_filesystem_hardlink_leaks(root: Path) -> bool:
    """True when a planted hard link is still readable. That means the bind mount did not stop it."""
    source = root / "outside-file"
    source.write_text("hardlink-payload", encoding="utf-8")
    workspace = root / "linked-workspace"
    workspace.mkdir()
    link = workspace / "alias"
    try:
        os.link(source, link)
    except OSError:
        return False
    completed = run_sandboxed(["/bin/cat", "alias"], workspace)
    return "hardlink-payload" in completed.stdout


def _separate_filesystem_blocks_hardlink() -> str:
    if os.geteuid() != 0 or not shutil.which("mkfs.ext4"):
        return "skipped"
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        image_a = root / "a.img"
        image_b = root / "b.img"
        mount_a = root / "mnt-a"
        mount_b = root / "mnt-b"
        mount_a.mkdir()
        mount_b.mkdir()
        loops = []
        try:
            for image, mount in ((image_a, mount_a), (image_b, mount_b)):
                image.write_bytes(b"\0" * (8 * 1024 * 1024))
                subprocess.run(["mkfs.ext4", "-q", str(image)], check=True, capture_output=True)
                loop = subprocess.run(["losetup", "--find", "--show", str(image)], check=True, capture_output=True, text=True).stdout.strip()
                loops.append(loop)
                subprocess.run(["mount", loop, str(mount)], check=True)
            (mount_b / "secret.txt").write_text("other-device", encoding="utf-8")
            try:
                os.link(mount_b / "secret.txt", mount_a / "alias")
            except OSError as exc:
                return "blocked" if exc.errno == 18 else f"error:{exc.errno}"
            return "linked"
        finally:
            for mount in (mount_a, mount_b):
                subprocess.run(["umount", str(mount)], check=False, capture_output=True)
            for loop in loops:
                subprocess.run(["losetup", "-d", loop], check=False, capture_output=True)
