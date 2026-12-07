"""Validate preview targets supplied by native items, never client URLs."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote
from urllib.parse import urlsplit


def item_target(item: dict, workspace: str) -> tuple[str, str] | None:
    candidate = (item.get("mcpAppUi") or {}).get("resourceUri") or item.get("mcpAppResourceUri") or item.get("previewUrl")
    if not isinstance(candidate, str):
        return None
    parsed = urlsplit(candidate)
    if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password:
        return "url", candidate
    if parsed.scheme == "file" and not parsed.netloc:
        path = Path(unquote(parsed.path)).resolve()
        if path.is_relative_to(Path(workspace).resolve()) and path.suffix.lower() in {".html", ".htm", ".png", ".jpg", ".jpeg", ".webp"} and path.is_file():
            return "file", str(path)
    return None
