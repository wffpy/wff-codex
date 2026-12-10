"""Non-destructive checks for the launch gate.

The public listener stays closed. This copy of the registry is opened and then
removed. The service env file is not read and is not deleted.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any


def rehearse_rollback(root: Path) -> dict[str, Any]:
    source = root / "registry.db"
    env_file = Path(os.environ.get("AICENTER_ENV_FILE", "/etc/aicenter/deepseek.env"))
    if not source.is_file():
        return {"copy_opened": False, "reason": "registry missing", "public_https_opened": False, "service_env_file_present": env_file.is_file()}
    copy = root / f"registry.rollback-rehearsal-{os.getpid()}.db"
    source_conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    destination = sqlite3.connect(copy)
    try:
        source_conn.backup(destination)
    finally:
        destination.close()
        source_conn.close()
    try:
        from .storage import Registry
        registry = Registry(copy)
        users = len(registry.list_users())
        registry.db.close()
        return {
            "copy_opened": True,
            "users": users,
            "live_registry_untouched": True,
            "public_https_opened": False,
            "service_env_file_present": env_file.is_file(),
        }
    finally:
        copy.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            extra = Path(str(copy) + suffix)
            extra.unlink(missing_ok=True)
