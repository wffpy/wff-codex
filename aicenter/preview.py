"""Validate preview targets supplied by native items, never client URLs."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote
from urllib.parse import urlsplit


def item_target(item: dict, workspace: str) -> tuple[str, str] | None:
    candidate = (item.get("mcpAppUi") or {}).get("resourceUri") or item.get("mcpAppResourceUri") or item.get("previewUrl")
    if isinstance(candidate, str):
        parsed = urlsplit(candidate)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password:
            return "url", candidate
        if parsed.scheme == "file" and not parsed.netloc:
            path = Path(unquote(parsed.path)).resolve()
            if _workspace_preview_file(path, workspace):
                return "file", str(path)
    output = item.get("aggregatedOutput") or item.get("output") or ""
    if isinstance(output, str):
        for match in re.finditer(r"(?<![\w])(/[A-Za-z0-9_./ -]+\.(?:html?|png|jpe?g|webp))(?=[\s'\"<>]|$)", output, re.IGNORECASE):
            path = Path(match.group(1).strip()).resolve()
            if _workspace_preview_file(path, workspace):
                return "file", str(path)
    for change in item.get("changes", []):
        candidate = change.get("path") if isinstance(change, dict) else None
        if isinstance(candidate, str):
            path = Path(candidate).resolve()
            if _workspace_preview_file(path, workspace):
                return "file", str(path)
    return None


def _workspace_preview_file(path: Path, workspace: str) -> bool:
    return (path.is_relative_to(Path(workspace).resolve())
            and path.suffix.lower() in {".html", ".htm", ".png", ".jpg", ".jpeg", ".webp"}
            and path.is_file())
