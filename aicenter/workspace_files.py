"""Save user edits to text files inside one workspace.

The gateway calls this after it has checked that the thread belongs to the
requesting user. Paths are resolved through symlinks and must stay inside the
workspace. Saves are refused when the file changed on disk since it was read,
so an edit never silently overwrites text that Codex wrote in the meantime.
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Any

EDITABLE_EXTENSIONS = {
    "txt", "md", "markdown", "json", "csv", "css", "js", "ts", "tsx", "jsx", "py", "sh",
    "yml", "yaml", "xml", "log", "toml", "ini", "sql", "html", "htm",
}
MAX_EDIT_BYTES = 2 * 1024 * 1024


class FileChanged(Exception):
    """The file on disk has a different modification time than the one the editor loaded."""

    def __init__(self, current_mtime_ns: int) -> None:
        super().__init__("file changed on disk")
        self.current_mtime_ns = current_mtime_ns


def resolve_editable(workspace: Path, relative: str) -> Path:
    root = workspace.resolve()
    if not relative or relative.startswith("/") or "\x00" in relative:
        raise ValueError("invalid path")
    target = (root / relative).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise FileNotFoundError("file not found")
    if target.suffix.lower().lstrip(".") not in EDITABLE_EXTENSIONS:
        raise ValueError("this file type cannot be edited here")
    return target


def save_text(workspace: Path, relative: str, text: Any, base_mtime_ns: Any) -> dict[str, Any]:
    if not isinstance(text, str):
        raise ValueError("content must be text")
    if "\x00" in text:
        raise ValueError("binary content is not allowed")
    data = text.encode("utf-8")
    if len(data) > MAX_EDIT_BYTES:
        raise ValueError("file is too large to edit here")
    try:
        base = int(base_mtime_ns)
    except (TypeError, ValueError):
        raise ValueError("baseMtimeNs is required") from None

    target = resolve_editable(workspace, relative)
    current = target.stat().st_mtime_ns
    if base != current:
        raise FileChanged(current)

    # Write beside the target and rename, so a failed write never leaves a half-written file.
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        shutil.copymode(target, temporary)
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return {"mtimeNs": target.stat().st_mtime_ns, "size": len(data)}
