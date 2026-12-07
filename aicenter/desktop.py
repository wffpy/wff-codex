"""Desktop mode state and local App Server connection boundary.

Online state is held by the Gateway Registry.  Local mode has a separate
state file and endpoint, so local history and credentials never enter the
online Registry.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from .app_server import Runtime


class DesktopMode:
    def __init__(self, state_path: str | Path):
        self.path = Path(state_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.state = self._read()

    def _read(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {"mode": "online", "onlineThread": None, "localThread": None, "onlineCursor": 0, "localCursor": None}

    def select(self, mode: str) -> dict[str, Any]:
        if mode not in {"online", "local"}:
            raise ValueError("mode must be online or local")
        with self._lock:
            self.state["mode"] = mode
            self.path.write_text(json.dumps(self.state, indent=2))
            return dict(self.state)

    def set_thread(self, thread_id: str | None) -> dict[str, Any]:
        with self._lock:
            self.state["onlineThread" if self.state["mode"] == "online" else "localThread"] = thread_id
            self.path.write_text(json.dumps(self.state, indent=2))
            return dict(self.state)

    def can_send(self, local_runtime: Runtime | None = None) -> bool:
        return self.state["mode"] == "online" or local_runtime is not None


class LocalAppServer:
    """Marker adapter used by the desktop shell to inject a local runtime."""

    def __init__(self, runtime: Runtime):
        self.runtime = runtime

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return self.runtime.request(method, params)
