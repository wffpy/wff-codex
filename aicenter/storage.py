"""SQLite registry for AICenter business facts and rebuildable projections."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")


def now() -> float:
    return time.time()


class Registry:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def _init_schema(self) -> None:
        with self.db:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS threads (
                    id TEXT PRIMARY KEY,
                    user_id TEXT,
                    title TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    runtime_group TEXT NOT NULL,
                    codex_thread_id TEXT,
                    profile TEXT NOT NULL,
                    approval_mode TEXT NOT NULL DEFAULT 'ask',
                    plan_mode INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'online',
                    project_id TEXT,
                    archived INTEGER NOT NULL DEFAULT 0,
                    parent_thread_id TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS commands (
                    id TEXT PRIMARY KEY,
                    user_id TEXT,
                    actor TEXT NOT NULL,
                    source TEXT NOT NULL,
                    text TEXT NOT NULL,
                    input_images TEXT NOT NULL DEFAULT '[]',
                    input_files TEXT NOT NULL DEFAULT '[]',
                    plan_mode INTEGER NOT NULL DEFAULT 0,
                    task_mode TEXT,
                    thread_id TEXT,
                    profile TEXT NOT NULL,
                    approval_mode TEXT NOT NULL DEFAULT 'ask',
                    mode TEXT NOT NULL,
                    expected_turn_id TEXT,
                    related_command_id TEXT,
                    related_voice_id TEXT,
                    status TEXT NOT NULL,
                    native_turn_id TEXT,
                    native_request_id TEXT,
                    error TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY(thread_id) REFERENCES threads(id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    thread_id TEXT NOT NULL,
                    stream_epoch INTEGER NOT NULL,
                    event_seq INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(thread_id, stream_epoch, event_seq)
                );
                CREATE TABLE IF NOT EXISTS pending_requests (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT,
                    runtime_id TEXT NOT NULL,
                    native_id TEXT NOT NULL,
                    method TEXT NOT NULL,
                    params TEXT NOT NULL,
                    status TEXT NOT NULL,
                    decision TEXT,
                    created_at REAL NOT NULL,
                    resolved_at REAL
                );
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT,
                    host TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    parameters TEXT NOT NULL,
                    status TEXT NOT NULL,
                    approval_request_id TEXT,
                    result TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_links (
                    parent_thread_id TEXT NOT NULL,
                    child_thread_id TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL,
                    result TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voices (
                    voice_id TEXT PRIMARY KEY,
                    actor TEXT NOT NULL,
                    transcript TEXT,
                    status TEXT NOT NULL,
                    command_id TEXT,
                    related_voice_id TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    user_id TEXT,
                    title TEXT NOT NULL,
                    workspace TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS automations (
                    id TEXT PRIMARY KEY,
                    user_id TEXT,
                    name TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    enabled INTEGER NOT NULL,
                    archived INTEGER NOT NULL DEFAULT 0,
                    project_id TEXT,
                    profile TEXT NOT NULL,
                    action TEXT NOT NULL,
                    cron TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    prompt TEXT,
                    script_id TEXT,
                    trigger_kind TEXT NOT NULL DEFAULT 'schedule',
                    event_source TEXT,
                    event_pattern TEXT,
                    event_filter TEXT,
                    repository TEXT,
                    credential_ref TEXT,
                    allowed_operations TEXT NOT NULL DEFAULT '[]',
                    output_operation TEXT,
                    last_checked_utc INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS automation_runs (
                    id TEXT PRIMARY KEY,
                    automation_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    trigger_kind TEXT NOT NULL,
                    trigger_key TEXT NOT NULL,
                    planned_at_utc INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    definition TEXT NOT NULL,
                    thread_id TEXT,
                    command_id TEXT,
                    workspace TEXT NOT NULL,
                    environment TEXT NOT NULL,
                    result TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(automation_id,version,trigger_key),
                    FOREIGN KEY(automation_id) REFERENCES automations(id)
                );
                CREATE TABLE IF NOT EXISTS automation_deliveries (
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    event_key TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    received_at REAL NOT NULL,
                    PRIMARY KEY(source,external_id)
                );
                CREATE TABLE IF NOT EXISTS connector_operations (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    operation_key TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    parameters TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(run_id,operation_key)
                );
                CREATE TABLE IF NOT EXISTS automation_reviews (
                    repository TEXT NOT NULL,
                    pull_number INTEGER NOT NULL,
                    head_sha TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    credential_ref TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(repository,pull_number,head_sha,run_id)
                );
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    password_hash TEXT NOT NULL,
                    quota_bytes INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL UNIQUE,
                    user_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at REAL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_skills (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    path TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(user_id, name)
                );
                CREATE TABLE IF NOT EXISTS remote_hosts (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    connector_id TEXT NOT NULL,
                    endpoint_ref TEXT NOT NULL,
                    credential_ref TEXT NOT NULL,
                    allowed_operations TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(user_id, label)
                );
                CREATE TABLE IF NOT EXISTS automation_dirs (
                    automation_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    dir_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    PRIMARY KEY(automation_id, dir_id)
                );
                CREATE TABLE IF NOT EXISTS project_dirs (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    canonical_path TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'rw',
                    created_at REAL NOT NULL,
                    UNIQUE(project_id,label)
                );
                CREATE TABLE IF NOT EXISTS automation_hosts (
                    automation_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    host_id TEXT NOT NULL,
                    allowed_operations TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY(automation_id, host_id)
                );
                CREATE TABLE IF NOT EXISTS model_providers (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    model TEXT NOT NULL,
                    config_key TEXT NOT NULL,
                    env_key TEXT NOT NULL,
                    secret_ref TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(user_id, config_key)
                );
                CREATE TABLE IF NOT EXISTS user_tiers (
                    user_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    primary_provider_id TEXT NOT NULL,
                    fallback_provider_id TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(user_id, tier)
                );
                """
            )
            for table in ("threads", "commands", "projects", "automations"):
                columns = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})").fetchall()}
                if "user_id" not in columns:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN user_id TEXT")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(threads)").fetchall()}
            if "project_id" not in columns:
                self.db.execute("ALTER TABLE threads ADD COLUMN project_id TEXT")
            if "archived" not in columns:
                self.db.execute("ALTER TABLE threads ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            if "automation_id" not in columns:
                self.db.execute("ALTER TABLE threads ADD COLUMN automation_id TEXT")
            if "automation_run_id" not in columns:
                self.db.execute("ALTER TABLE threads ADD COLUMN automation_run_id TEXT")
            if "approval_mode" not in columns:
                self.db.execute("ALTER TABLE threads ADD COLUMN approval_mode TEXT NOT NULL DEFAULT 'ask'")
            if "plan_mode" not in columns:
                self.db.execute("ALTER TABLE threads ADD COLUMN plan_mode INTEGER NOT NULL DEFAULT 0")
            command_columns = {row[1] for row in self.db.execute("PRAGMA table_info(commands)").fetchall()}
            if "cancel_requested" not in command_columns:
                self.db.execute("ALTER TABLE commands ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0")
            if "approval_mode" not in command_columns:
                self.db.execute("ALTER TABLE commands ADD COLUMN approval_mode TEXT NOT NULL DEFAULT 'ask'")
            if "input_images" not in command_columns:
                self.db.execute("ALTER TABLE commands ADD COLUMN input_images TEXT NOT NULL DEFAULT '[]'")
            if "input_files" not in command_columns:
                self.db.execute("ALTER TABLE commands ADD COLUMN input_files TEXT NOT NULL DEFAULT '[]'")
            if "plan_mode" not in command_columns:
                self.db.execute("ALTER TABLE commands ADD COLUMN plan_mode INTEGER NOT NULL DEFAULT 0")
            if "task_mode" not in command_columns:
                self.db.execute("ALTER TABLE commands ADD COLUMN task_mode TEXT")
            for name in ("tier", "provider_id", "model", "config_key", "config_revision", "fallback_provider_id", "fallback_model", "fallback_config_key", "routing_reason"):
                if name not in command_columns:
                    self.db.execute(f"ALTER TABLE commands ADD COLUMN {name} TEXT")
            session_columns = {row[1] for row in self.db.execute("PRAGMA table_info(sessions)").fetchall()}
            if "last_seen_at" not in session_columns:
                self.db.execute("ALTER TABLE sessions ADD COLUMN last_seen_at REAL")
                self.db.execute("UPDATE sessions SET last_seen_at=created_at WHERE last_seen_at IS NULL")
            self.db.execute("""CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                source TEXT NOT NULL,
                success INTEGER NOT NULL,
                created_at REAL NOT NULL
            )""")
            automation_columns = {row[1] for row in self.db.execute("PRAGMA table_info(automations)").fetchall()}
            if "user_id" not in automation_columns:
                self.db.execute("ALTER TABLE automations ADD COLUMN user_id TEXT")
            for name, sql_type in (("trigger_kind", "TEXT NOT NULL DEFAULT 'schedule'"), ("event_source", "TEXT"),
                                   ("event_pattern", "TEXT"), ("event_filter", "TEXT"),
                                   ("repository", "TEXT"), ("credential_ref", "TEXT"),
                                   ("allowed_operations", "TEXT NOT NULL DEFAULT '[]'"), ("output_operation", "TEXT")):
                if name not in automation_columns:
                    self.db.execute(f"ALTER TABLE automations ADD COLUMN {name} {sql_type}")
            project_columns = {row[1] for row in self.db.execute("PRAGMA table_info(projects)").fetchall()}
            if "workspace" not in project_columns:
                self.db.execute("ALTER TABLE projects ADD COLUMN workspace TEXT")
            for row in self.db.execute("SELECT id FROM projects WHERE workspace IS NULL").fetchall():
                workspace = self._project_workspace(row["id"])
                workspace.mkdir(parents=True, exist_ok=True)
                self.db.execute("UPDATE projects SET workspace=? WHERE id=?", (str(workspace), row["id"]))
            self.db.execute("""INSERT OR IGNORE INTO project_dirs(id,user_id,project_id,label,canonical_path,mode,created_at)
                SELECT id,user_id,id,'default',workspace,'rw',created_at FROM projects WHERE user_id IS NOT NULL AND workspace IS NOT NULL""")
            self.db.execute(
                """UPDATE threads SET title = substr(replace(
                    (SELECT text FROM commands WHERE commands.thread_id = threads.id
                     ORDER BY created_at LIMIT 1), char(10), ' '), 1, 48)
                   WHERE title = 'New chat' AND EXISTS
                    (SELECT 1 FROM commands WHERE commands.thread_id = threads.id AND trim(text) <> '')"""
            )

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if not row:
            return None
        value = dict(row)
        for field in ("input_images", "input_files"):
            if field not in value:
                continue
            try:
                value[field] = json.loads(value[field] or "[]")
            except json.JSONDecodeError:
                value[field] = []
        return value

    def _project_workspace(self, project_id: str, user_id: str | None = None) -> Path:
        base = Path(self.path).resolve().parent
        if user_id:
            return base / "users" / user_id / "workspaces" / "projects" / project_id
        return base / "workspaces" / "projects" / project_id

    def _execute(self, sql: str, args: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def audit(self, entity_type: str, entity_id: str, action: str, payload: Any) -> None:
        self._execute(
            "INSERT INTO audit(entity_type,entity_id,action,payload,created_at) VALUES(?,?,?,?,?)",
            (entity_type, entity_id, action, json.dumps(payload, ensure_ascii=True), now()),
        )

    def create_thread(self, workspace: str, profile: str, runtime_group: str = "default", mode: str = "online", parent_thread_id: str | None = None, thread_id: str | None = None, title: str = "New chat", project_id: str | None = None, automation_id: str | None = None, automation_run_id: str | None = None, approval_mode: str = "ask", plan_mode: bool = False, user_id: str | None = None) -> dict[str, Any]:
        thread_id = thread_id or str(uuid.uuid4())
        timestamp = now()
        self._execute(
            "INSERT INTO threads(id,user_id,title,workspace,runtime_group,profile,approval_mode,plan_mode,status,mode,project_id,parent_thread_id,automation_id,automation_run_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (thread_id, user_id, title, workspace, runtime_group, profile, approval_mode, int(plan_mode), "created", mode, project_id, parent_thread_id, automation_id, automation_run_id, timestamp, timestamp),
        )
        self.audit("thread", thread_id, "created", {"workspace": workspace, "profile": profile})
        return self.get_thread(thread_id)  # type: ignore[return-value]

    def get_thread(self, thread_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            query = "SELECT * FROM threads WHERE id=?"; params: tuple[Any, ...] = (thread_id,)
            if user_id is not None: query += " AND user_id=?"; params += (user_id,)
            return self._row(self.db.execute(query, params).fetchone())

    def get_thread_by_native_id(self, native_thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.db.execute("SELECT * FROM threads WHERE codex_thread_id=?", (native_thread_id,)).fetchone())

    def list_threads(self, after: int | None = None, include_archived: bool = False, user_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            query = "SELECT * FROM threads"
            params: list[Any] = []
            if user_id is not None:
                query += " WHERE user_id=?"
                params.append(user_id)
            if not include_archived:
                query += " AND archived=0" if user_id is not None else " WHERE archived=0"
            rows = self.db.execute(query + " ORDER BY updated_at DESC", params).fetchall()
            seq = self.db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
        return {"data": [dict(row) for row in rows], "registrySeq": seq}

    def create_project(self, title: str, project_id: str | None = None, user_id: str | None = None) -> dict[str, Any]:
        project_id = project_id or str(uuid.uuid4())
        workspace = self._project_workspace(project_id, user_id)
        workspace.mkdir(parents=True, exist_ok=False)
        timestamp = now()
        self._execute("INSERT INTO projects(id,user_id,title,workspace,created_at,updated_at) VALUES(?,?,?,?,?,?)", (project_id, user_id, title.strip() or "New project", str(workspace), timestamp, timestamp))
        if user_id:
            self._execute("INSERT INTO project_dirs(id,user_id,project_id,label,canonical_path,mode,created_at) VALUES(?,?,?,?,?,?,?)",
                          (project_id, user_id, project_id, "default", str(workspace), "rw", timestamp))
        return self.get_project(project_id)  # type: ignore[return-value]

    def add_project_dir(self, user_id: str, project_id: str, label: str, path: str, mode: str) -> dict[str, Any]:
        project = self.get_project(project_id, user_id)
        if not project: raise ValueError("project not found")
        label = self._directory_label(label)
        if mode not in {"ro", "rw"}: raise ValueError("directory mode must be ro or rw")
        self._require_unique_dir_label(user_id, project_id, label)
        target = Path(path).resolve(strict=True)
        owner_root = (Path(self.path).resolve().parent / "users" / user_id / "workspaces").resolve()
        # Existing installations may keep workspaces under the data root; these are migrated/claimed roots.
        if not target.is_dir(): raise ValueError("directory path must exist and be a directory")
        if not target.is_relative_to(owner_root):
            raise ValueError("directory must be within the user's managed workspace")
        return self._insert_project_dir(user_id, project_id, label, target, mode)

    def list_attachable_dirs(self, user_id: str, project_id: str) -> list[dict[str, Any]]:
        """Directories already inside this account's workspace that this project can register."""
        project = self.get_project(project_id, user_id)
        if not project:
            return []
        owner_root = (Path(self.path).resolve().parent / "users" / user_id / "workspaces").resolve()
        with self._lock:
            registered = self.db.execute("SELECT canonical_path FROM project_dirs WHERE user_id=?", (user_id,)).fetchall()
        claimed = {Path(row["canonical_path"]).resolve() for row in registered}
        for other in self.list_projects(user_id):
            if other.get("workspace"):
                claimed.add(Path(other["workspace"]).resolve())
        found: dict[Path, dict[str, str]] = {}
        for thread in self.list_threads(include_archived=True, user_id=user_id)["data"]:
            if thread.get("project_id") or not thread.get("workspace"):
                continue
            self._consider_attachable(found, owner_root, claimed, Path(thread["workspace"]), f"独立聊天 · {thread.get('title') or '未命名聊天'}", "chat")
        dirs_root = owner_root / "dirs"
        if dirs_root.is_dir():
            known = {}
            with self._lock:
                rows = self.db.execute("SELECT label, canonical_path FROM project_dirs WHERE user_id=?", (user_id,)).fetchall()
            for row in rows:
                known[Path(row["canonical_path"]).resolve()] = row["label"]
            for child in dirs_root.iterdir():
                label = known.get(child.resolve(), child.name) if not child.is_symlink() else child.name
                self._consider_attachable(found, owner_root, claimed, child, f"目录 · {label}", "directory")
        return [found[path] for path in sorted(found, key=lambda item: found[item]["label"])]

    def _consider_attachable(self, found: dict[Path, dict[str, str]], owner_root: Path, claimed: set[Path], path: Path, label: str, kind: str) -> None:
        try:
            target = path.resolve(strict=True)
        except FileNotFoundError:
            return
        if path.is_symlink() or not target.is_dir() or target in claimed or not target.is_relative_to(owner_root):
            return
        if target == owner_root or target.is_relative_to(owner_root / "automation") or target.is_relative_to(owner_root / "projects"):
            return
        found[target] = {"path": str(target), "label": label, "kind": kind}

    def register_existing_directory(self, user_id: str, project_id: str, label: str, path: str, mode: str) -> dict[str, Any]:
        allowed = {item["path"] for item in self.list_attachable_dirs(user_id, project_id)}
        try:
            target = str(Path(path).resolve(strict=True))
        except FileNotFoundError as exc:
            raise ValueError("directory is not available to register") from exc
        if target not in allowed:
            raise ValueError("directory is not available to register")
        return self.add_project_dir(user_id, project_id, label, target, mode)

    def create_project_dir(self, user_id: str, project_id: str, label: str, mode: str = "rw") -> dict[str, Any]:
        """Create one extra directory inside the project's default workspace.

        Placing it there makes it visible to both the terminal (/workspace/<label>)
        and chat sessions, which already run in that workspace. The client does not
        choose the path. New directories are always read-write because a read-only
        subdirectory of a writable workspace could not be enforced.
        """
        project = self.get_project(project_id, user_id)
        if not project:
            raise ValueError("project not found")
        if mode != "rw":
            raise ValueError("directories added to a project are read-write")
        label = self._directory_label(label)
        if label.startswith("."):
            raise ValueError("directory label must not start with a dot")
        self._require_unique_dir_label(user_id, project_id, label)
        target = Path(project["workspace"]).resolve() / label
        if target.exists() or target.is_symlink():
            raise ValueError("a file or directory with this name already exists in the project workspace")
        target.mkdir(exist_ok=False)
        return self._insert_project_dir(user_id, project_id, label, target, "rw", str(uuid.uuid4()))

    @staticmethod
    def _directory_label(label: str) -> str:
        label = str(label or "").strip()
        if not label or label in {"default", ".", ".."} or len(label) > 64 or any(char in label for char in "/\\\x00"):
            raise ValueError("directory label must contain 1 to 64 characters and no path separators")
        return label

    def _require_unique_dir_label(self, user_id: str, project_id: str, label: str) -> None:
        if any(row["label"] == label for row in self.list_project_dirs(user_id, project_id)):
            raise ValueError("a directory with this label already exists")

    def _insert_project_dir(self, user_id: str, project_id: str, label: str, target: Path, mode: str, dir_id: str | None = None) -> dict[str, Any]:
        dir_id = dir_id or str(uuid.uuid4())
        self._execute("INSERT INTO project_dirs(id,user_id,project_id,label,canonical_path,mode,created_at) VALUES(?,?,?,?,?,?,?)",
                      (dir_id,user_id,project_id,label,str(target),mode,now()))
        return {"id":dir_id,"project_id":project_id,"label":label,"path":str(target),"mode":mode}

    def list_project_dirs(self, user_id: str, project_id: str) -> list[dict[str, Any]]:
        if not self.get_project(project_id,user_id): return []
        with self._lock:
            rows=self.db.execute("SELECT * FROM project_dirs WHERE user_id=? AND project_id=? ORDER BY label",(user_id,project_id)).fetchall()
        return [dict(row) for row in rows]

    def get_project_dir(self, user_id: str, dir_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM project_dirs WHERE id=? AND user_id=?", (dir_id, user_id)).fetchone()
        return dict(row) if row else None

    def get_project(self, project_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            query = "SELECT * FROM projects WHERE id=?"
            params: tuple[Any, ...] = (project_id,)
            if user_id is not None:
                query += " AND user_id=?"; params += (user_id,)
            return self._row(self.db.execute(query, params).fetchone())

    def list_projects(self, user_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if user_id is None:
                rows = self.db.execute("SELECT * FROM projects ORDER BY updated_at DESC").fetchall()
            else:
                rows = self.db.execute("SELECT * FROM projects WHERE user_id=? ORDER BY updated_at DESC", (user_id,)).fetchall()
        return [dict(row) for row in rows]

    def create_user(self, username: str, display_name: str, role: str, password_hash: str, quota_bytes: int = 0, user_id: str | None = None) -> dict[str, Any]:
        user_id = user_id or str(uuid.uuid4())
        timestamp = now()
        self._execute("INSERT INTO users(id,username,display_name,role,status,password_hash,quota_bytes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      (user_id, username, display_name or username, role, "active", password_hash, int(quota_bytes), timestamp, timestamp))
        return self.get_user(user_id)  # type: ignore[return-value]

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return dict(row) if row else None

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return dict(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self.db.execute("SELECT id,username,display_name,role,status,quota_bytes,created_at,updated_at FROM users ORDER BY username").fetchall()]

    def create_session(self, session_id: str, token_hash_value: str, user_id: str, expires_at: float) -> dict[str, Any]:
        timestamp = now()
        self._execute("INSERT INTO sessions(id,token_hash,user_id,expires_at,created_at,last_seen_at) VALUES(?,?,?,?,?,?)", (session_id, token_hash_value, user_id, expires_at, timestamp, timestamp))
        return {"id": session_id, "user_id": user_id, "expires_at": expires_at}

    def get_session(self, token_hash_value: str, idle_seconds: int = 12 * 3600) -> dict[str, Any] | None:
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM sessions WHERE token_hash=? AND revoked_at IS NULL", (token_hash_value,)).fetchone()
            if not row or row["expires_at"] <= now():
                return None
            seen = row["last_seen_at"] or row["created_at"]
            if now() - seen > idle_seconds:
                self.db.execute("UPDATE sessions SET revoked_at=? WHERE token_hash=?", (now(), token_hash_value))
                return None
            self.db.execute("UPDATE sessions SET last_seen_at=? WHERE token_hash=?", (now(), token_hash_value))
        return dict(row)

    def revoke_session(self, token_hash_value: str) -> None:
        self._execute("UPDATE sessions SET revoked_at=? WHERE token_hash=?", (now(), token_hash_value))

    def revoke_user_sessions(self, user_id: str) -> None:
        self._execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL", (now(), user_id))

    def disable_user(self, user_id: str) -> None:
        self._execute("UPDATE users SET status='disabled',updated_at=? WHERE id=?", (now(), user_id))
        self.revoke_user_sessions(user_id)
        self.audit("user", user_id, "disabled", {})

    def record_login_attempt(self, username: str, source: str, success: bool) -> None:
        self._execute("INSERT INTO login_attempts(username,source,success,created_at) VALUES(?,?,?,?)", (username, source, int(success), now()))

    def login_limited(self, username: str, source: str, limit: int = 8, window_seconds: int = 900) -> bool:
        cutoff = now() - window_seconds
        with self._lock:
            count = self.db.execute(
                "SELECT COUNT(*) FROM login_attempts WHERE username=? AND source=? AND success=0 AND created_at>=?",
                (username, source, cutoff),
            ).fetchone()[0]
            source_count = self.db.execute(
                "SELECT COUNT(*) FROM login_attempts WHERE source=? AND success=0 AND created_at>=?",
                (source, cutoff),
            ).fetchone()[0]
        return count >= limit or source_count >= limit * 4

    def set_password_hash(self, user_id: str, password_hash: str) -> None:
        self._execute("UPDATE users SET password_hash=?,updated_at=? WHERE id=?", (password_hash, now(), user_id))

    def claim_unowned(self, user_id: str) -> None:
        with self._lock, self.db:
            for table in ("threads", "commands", "projects", "automations"):
                self.db.execute(f"UPDATE {table} SET user_id=? WHERE user_id IS NULL", (user_id,))
            self.db.execute("""INSERT OR IGNORE INTO project_dirs(id,user_id,project_id,label,canonical_path,mode,created_at)
                SELECT id,user_id,id,'default',workspace,'rw',created_at FROM projects WHERE user_id=? AND workspace IS NOT NULL""", (user_id,))
            self.db.execute("INSERT INTO audit(entity_type,entity_id,action,payload,created_at) VALUES(?,?,?,?,?)",
                            ("user", user_id, "claimed_unowned_data", "{}", now()))

    def user_usage(self, user_id: str) -> int:
        base = Path(self.path).resolve().parent
        roots = [base / "users" / user_id / "workspaces", base / "users" / user_id / "codex-home"]
        with self._lock:
            rows = self.db.execute(
                "SELECT workspace FROM projects WHERE user_id=? UNION SELECT workspace FROM threads WHERE user_id=? UNION SELECT canonical_path FROM project_dirs WHERE user_id=?",
                (user_id, user_id, user_id),
            ).fetchall()
        for row in rows:
            if not row[0]:
                continue
            path = Path(row[0])
            if not any(self._path_within(path, root) for root in roots):
                roots.append(path)
        return self._directory_bytes(roots)

    @staticmethod
    def _path_within(path: Path, root: Path) -> bool:
        try:
            path.resolve().relative_to(root.resolve())
            return True
        except (OSError, ValueError):
            return False

    @staticmethod
    def _directory_bytes(roots: list[Path]) -> int:
        total = 0
        seen: set[tuple[int, int]] = set()
        for root in roots:
            if not root.exists():
                continue
            items = [root] if root.is_file() else root.rglob("*")
            for item in items:
                try:
                    if item.is_symlink() or not item.is_file():
                        continue
                    stat = item.stat()
                    key = (stat.st_dev, stat.st_ino)
                    if key in seen:
                        continue
                    seen.add(key)
                    total += stat.st_size
                except OSError:
                    pass
        return total

    def user_quota(self, user_id: str) -> int:
        with self._lock:
            row = self.db.execute("SELECT quota_bytes FROM users WHERE id=?", (user_id,)).fetchone()
        return int(row[0]) if row else 0

    def save_model_provider(self, user_id: str, provider_id: str, display_name: str, base_url: str, model: str, config_key: str, env_key: str, secret_ref: str) -> dict[str, Any]:
        timestamp = now()
        self._execute(
            """INSERT INTO model_providers(id,user_id,display_name,base_url,model,config_key,env_key,secret_ref,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET display_name=excluded.display_name,base_url=excluded.base_url,model=excluded.model,updated_at=excluded.updated_at""",
            (provider_id, user_id, display_name, base_url, model, config_key, env_key, secret_ref, timestamp, timestamp),
        )
        self.audit("model_provider", provider_id, "saved", {"user_id": user_id, "model": model, "base_url": base_url})
        return self.get_model_provider(user_id, provider_id)  # type: ignore[return-value]

    def get_model_provider(self, user_id: str, provider_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM model_providers WHERE id=? AND user_id=?", (provider_id, user_id)).fetchone()
        return dict(row) if row else None

    def list_model_providers(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM model_providers WHERE user_id=? ORDER BY model, display_name", (user_id,)).fetchall()
        return [dict(row) for row in rows]

    def delete_model_provider(self, user_id: str, provider_id: str) -> dict[str, Any] | None:
        existing = self.get_model_provider(user_id, provider_id)
        if not existing:
            return None
        for choice in self.user_tiers(user_id).values():
            if provider_id in {choice.get("primary_provider_id"), choice.get("fallback_provider_id")}:
                raise ValueError("这个模型还被某一档使用，先改层级再删除")
        self._execute("DELETE FROM model_providers WHERE id=? AND user_id=?", (provider_id, user_id))
        self.audit("model_provider", provider_id, "deleted", {"user_id": user_id, "model": existing["model"]})
        return existing

    def set_user_tiers(self, user_id: str, tiers: dict[str, dict[str, str | None]]) -> dict[str, Any]:
        timestamp = now()
        with self._lock, self.db:
            for tier, choice in tiers.items():
                primary = choice["primary_provider_id"]
                fallback = choice.get("fallback_provider_id")
                self.db.execute(
                    """INSERT INTO user_tiers(user_id,tier,primary_provider_id,fallback_provider_id,updated_at)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(user_id,tier) DO UPDATE SET primary_provider_id=excluded.primary_provider_id,fallback_provider_id=excluded.fallback_provider_id,updated_at=excluded.updated_at""",
                    (user_id, tier, primary, fallback, timestamp),
                )
            self.db.execute("INSERT INTO audit(entity_type,entity_id,action,payload,created_at) VALUES(?,?,?,?,?)",
                            ("user", user_id, "tiers_saved", json.dumps({"tiers": sorted(tiers)}), timestamp))
            self.db.commit()
        return self.user_tiers(user_id)

    def user_tiers(self, user_id: str) -> dict[str, Any]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM user_tiers WHERE user_id=?", (user_id,)).fetchall()
        return {row["tier"]: {"primary_provider_id": row["primary_provider_id"], "fallback_provider_id": row["fallback_provider_id"], "updated_at": row["updated_at"]} for row in rows}

    def resolve_model(self, user_id: str, tier: str) -> dict[str, Any] | None:
        chosen = self.user_tiers(user_id).get(tier)
        if not chosen:
            return None
        provider = self.get_model_provider(user_id, chosen["primary_provider_id"])
        if not provider:
            return None
        fallback = self.get_model_provider(user_id, chosen["fallback_provider_id"]) if chosen.get("fallback_provider_id") else None
        return {
            "tier": tier, "provider_id": provider["id"], "model": provider["model"], "config_key": provider["config_key"],
            "config_revision": str(provider["updated_at"]),
            "fallback_provider_id": fallback["id"] if fallback else None,
            "fallback_model": fallback["model"] if fallback else None,
            "fallback_config_key": fallback["config_key"] if fallback else None,
        }

    def _project_has_skill_name(self, user_id: str, name: str) -> bool:
        roots: list[Path] = []
        for project in self.list_projects(user_id):
            if project.get("workspace"):
                roots.append(Path(project["workspace"]))
        with self._lock:
            rows = self.db.execute("SELECT canonical_path FROM project_dirs WHERE user_id=?", (user_id,)).fetchall()
        roots.extend(Path(row[0]) for row in rows if row[0])
        relative = (Path(".agents") / "skills" / name / "SKILL.md", Path("skills") / name / "SKILL.md")
        for root in roots:
            if any((root / item).is_file() for item in relative):
                return True
        return False

    def create_user_skill(self, user_id: str, name: str, description: str, instructions: str, root: Path) -> dict[str, Any]:
        name = name.strip()
        description = description.strip()
        instructions = instructions.strip()
        if not SKILL_NAME.fullmatch(name):
            raise ValueError("skill name must use 1-64 letters, numbers, hyphens, or underscores")
        if not description or len(description) > 240:
            raise ValueError("skill description must contain 1 to 240 characters")
        if not instructions or len(instructions) > 32_000:
            raise ValueError("skill instructions must contain 1 to 32000 characters")
        quota = self.user_quota(user_id)
        extra = len(instructions.encode()) + len(description.encode())
        if quota and self.user_usage(user_id) + extra > quota:
            raise ValueError("user storage quota exceeded; new commands are disabled until space is available")
        with self._lock:
            existing = self.db.execute("SELECT id FROM user_skills WHERE user_id=? AND name=?", (user_id, name)).fetchone()
        if existing:
            raise ValueError("a skill with this name already exists")
        if self._project_has_skill_name(user_id, name):
            raise ValueError("a project skill uses this name; same names are rejected until the locked app-server override is verified")
        skill_dir = (root / "users" / user_id / "codex-home" / "skills" / name).resolve()
        skill_root = (root / "users" / user_id / "codex-home" / "skills").resolve()
        if not skill_dir.is_relative_to(skill_root):
            raise ValueError("skill path escaped user root")
        skill_file = skill_dir / "SKILL.md"
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_file.write_text(f"---\nname: {name}\ndescription: {description}\n---\n\n{instructions}\n", encoding="utf-8")
        self._execute("INSERT INTO user_skills(id,user_id,name,description,path,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (str(uuid.uuid4()), user_id, name, description, str(skill_file), now(), now()))
        self.audit("skill", name, "created", {"user_id": user_id})
        return {"name": name, "path": str(skill_file.relative_to(skill_root))}

    def list_user_skills(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT id,name,description,updated_at FROM user_skills WHERE user_id=? ORDER BY name", (user_id,)).fetchall()
        return [dict(row) for row in rows]

    def delete_user_skill(self, user_id: str, name: str, root: Path) -> dict[str, Any] | None:
        if not SKILL_NAME.fullmatch(name):
            return None
        with self._lock:
            row = self.db.execute("SELECT * FROM user_skills WHERE user_id=? AND name=?", (user_id, name)).fetchone()
        if row is None:
            return None
        skill_root = (root / "users" / user_id / "codex-home" / "skills").resolve()
        path = Path(row["path"]).resolve()
        if path.is_relative_to(skill_root) and path.is_file():
            path.unlink()
            try:
                path.parent.rmdir()
            except OSError:
                pass
        self._execute("DELETE FROM user_skills WHERE user_id=? AND name=?", (user_id, name))
        self.audit("skill", name, "deleted", {"user_id": user_id})
        return {"name": name, "deleted": True}

    def create_remote_host(self, user_id: str, label: str, connector_id: str, endpoint_ref: str, credential_ref: str, allowed_operations: list[str]) -> dict[str, Any]:
        host_id = str(uuid.uuid4())
        timestamp = now()
        self._execute(
            """INSERT INTO remote_hosts(id,user_id,label,connector_id,endpoint_ref,credential_ref,allowed_operations,status,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,'active',?,?)""",
            (host_id, user_id, label, connector_id, endpoint_ref, credential_ref, json.dumps(allowed_operations), timestamp, timestamp),
        )
        self.audit("remote_host", host_id, "created", {"label": label, "connector_id": connector_id})
        return self.get_remote_host(host_id, user_id)  # type: ignore[return-value]

    def get_remote_host(self, host_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            query = "SELECT * FROM remote_hosts WHERE id=?"
            params: tuple[Any, ...] = (host_id,)
            if user_id is not None:
                query += " AND user_id=?"
                params += (user_id,)
            row = self.db.execute(query, params).fetchone()
        return self._host_row(row)

    def get_remote_host_by_label(self, user_id: str, label: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM remote_hosts WHERE user_id=? AND label=?", (user_id, label)).fetchone()
        return self._host_row(row)

    def list_remote_hosts(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM remote_hosts WHERE user_id=? ORDER BY label", (user_id,)).fetchall()
        return [self._host_row(row) for row in rows]  # type: ignore[misc]

    @staticmethod
    def _host_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        value["allowed_operations"] = json.loads(value["allowed_operations"] or "[]")
        return value

    def update_project(self, project_id: str, title: str) -> dict[str, Any] | None:
        title = title.strip()
        if not title:
            raise ValueError("title is required")
        self._execute("UPDATE projects SET title=?,updated_at=? WHERE id=?", (title, now(), project_id))
        project = self.get_project(project_id)
        if project:
            self.audit("project", project_id, "renamed", {"title": title})
        return project

    def project_delete_blocked(self, project_id: str) -> bool:
        with self._lock:
            row = self.db.execute(
                """SELECT 1 FROM automation_runs AS runs
                   JOIN automations ON automations.id = runs.automation_id
                   WHERE runs.status IN ('accepted','starting','running','waiting_approval','unknown','abandoned')
                     AND (
                       automations.project_id=?
                       OR EXISTS (
                         SELECT 1 FROM automation_dirs
                         JOIN project_dirs ON project_dirs.id = automation_dirs.dir_id
                         WHERE automation_dirs.automation_id = automations.id AND project_dirs.project_id=?
                       )
                     )
                   LIMIT 1""",
                (project_id, project_id),
            ).fetchone()
        return row is not None

    def _detach_project_access(self, project_id: str) -> None:
        timestamp = now()
        self.db.execute(
            """UPDATE automations SET version=version+1, project_id=CASE WHEN project_id=? THEN NULL ELSE project_id END, updated_at=?
               WHERE project_id=? OR id IN (
                 SELECT automation_id FROM automation_dirs WHERE dir_id IN (SELECT id FROM project_dirs WHERE project_id=?)
               )""",
            (project_id, timestamp, project_id, project_id),
        )
        self.db.execute("DELETE FROM automation_dirs WHERE dir_id IN (SELECT id FROM project_dirs WHERE project_id=?)", (project_id,))
        self.db.execute("DELETE FROM project_dirs WHERE project_id=?", (project_id,))

    def remove_project(self, project_id: str) -> dict[str, Any] | None:
        if self.project_delete_blocked(project_id):
            raise ValueError("project is referenced by an active or unknown Automation")
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                return None
            project = dict(row)
            self.db.execute("UPDATE threads SET project_id=NULL,updated_at=? WHERE project_id=?", (now(), project_id))
            self._detach_project_access(project_id)
            self.db.execute("DELETE FROM projects WHERE id=?", (project_id,))
            self.db.execute("INSERT INTO audit(entity_type,entity_id,action,payload,created_at) VALUES(?,?,?,?,?)",
                            ("project", project_id, "removed", json.dumps({"title": project["title"]}), now()))
        return project

    def delete_project(self, project_id: str, root: Path) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            threads = self.db.execute("SELECT * FROM threads WHERE project_id=?", (project_id,)).fetchall()
        if row is None:
            return None
        if self.project_delete_blocked(project_id):
            raise ValueError("project is referenced by an active or unknown Automation")
        project = dict(row)
        project_workspace = Path(project["workspace"]).resolve()
        project_roots = [(root / "workspaces" / "projects").resolve()]
        if project.get("user_id"):
            project_roots.append((root / "users" / project["user_id"] / "workspaces" / "projects").resolve())
        if not any(project_workspace.is_relative_to(item) for item in project_roots):
            raise ValueError("project workspace is outside the managed projects root")
        for thread in threads:
            if thread["status"] == "running":
                raise ValueError("project contains a running chat")
        for thread in threads:
            self.delete_thread(thread["id"])
        with self._lock, self.db:
            self.db.execute("UPDATE automations SET enabled=0,archived=1,updated_at=? WHERE project_id=?", (now(), project_id))
            self._detach_project_access(project_id)
            self.db.execute("DELETE FROM projects WHERE id=?", (project_id,))
        shutil.rmtree(project_workspace, ignore_errors=True)
        self.audit("project", project_id, "deleted", {"title": project["title"], "workspace": str(project_workspace)})
        return project

    @staticmethod
    def _automation_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        value["enabled"] = bool(value["enabled"])
        value["archived"] = bool(value["archived"])
        value["allowed_operations"] = json.loads(value["allowed_operations"] or "[]")
        return value

    @staticmethod
    def _run_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        value["definition"] = json.loads(value["definition"])
        value["result"] = json.loads(value["result"]) if value["result"] else None
        return value

    def create_automation(self, data: dict[str, Any], checked_utc: int) -> dict[str, Any]:
        automation_id = str(uuid.uuid4())
        timestamp = now()
        self._execute(
            """INSERT INTO automations(id,user_id,name,version,enabled,project_id,profile,action,cron,timezone,prompt,script_id,
               trigger_kind,event_source,event_pattern,event_filter,repository,credential_ref,allowed_operations,output_operation,
               last_checked_utc,created_at,updated_at)
               VALUES(?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (automation_id, data.get("user_id"), data["name"], int(data.get("enabled", True)), data.get("project_id"), data["profile"],
             data["action"], data["cron"], data["timezone"], data.get("prompt"), data.get("script_id"),
             data.get("trigger_kind", "schedule"), data.get("event_source"), data.get("event_pattern"),
             data.get("event_filter"), data.get("repository"), data.get("credential_ref"),
             json.dumps(data.get("allowed_operations", [])), data.get("output_operation"), checked_utc, timestamp, timestamp),
        )
        self.audit("automation", automation_id, "created", {"version": 1, "name": data["name"]})
        return self.get_automation(automation_id)  # type: ignore[return-value]

    def save_automation_access(self, automation_id: str, user_id: str, directories: list[dict[str, Any]], hosts: list[dict[str, Any]]) -> None:
        with self._lock, self.db:
            automation = self.db.execute("SELECT id FROM automations WHERE id=? AND user_id=?", (automation_id, user_id)).fetchone()
            if not automation: raise ValueError("automation not found")
            self.db.execute("DELETE FROM automation_dirs WHERE automation_id=?", (automation_id,))
            self.db.execute("DELETE FROM automation_hosts WHERE automation_id=?", (automation_id,))
            for item in directories:
                project_dir = self.db.execute("SELECT id,mode FROM project_dirs WHERE id=? AND user_id=?", (item["dir_id"], user_id)).fetchone()
                if not project_dir: raise ValueError("project directory is not owned by this user")
                if item["mode"] not in {"ro", "rw"} or (project_dir["mode"] == "ro" and item["mode"] == "rw"):
                    raise ValueError("Automation directory mode exceeds Project directory permission")
                self.db.execute("INSERT INTO automation_dirs(automation_id,user_id,dir_id,label,mode) VALUES(?,?,?,?,?)", (automation_id,user_id,item["dir_id"],item["label"],item["mode"]))
            for item in hosts:
                host = self.db.execute("SELECT id FROM remote_hosts WHERE id=? AND user_id=? AND status='active'", (item["host_id"],user_id)).fetchone()
                if not host: raise ValueError("remote host is not owned by this user")
                self.db.execute("INSERT INTO automation_hosts(automation_id,user_id,host_id,allowed_operations) VALUES(?,?,?,?)", (automation_id,user_id,item["host_id"],json.dumps(item["allowed_operations"])))
            self.db.execute("UPDATE automations SET version=version+1,updated_at=? WHERE id=?", (now(),automation_id))
        self.audit("automation",automation_id,"access_updated",{"directories":len(directories),"hosts":len(hosts)})

    def automation_access(self, automation_id: str, user_id: str) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            dirs=self.db.execute("SELECT * FROM automation_dirs WHERE automation_id=? AND user_id=?",(automation_id,user_id)).fetchall()
            hosts=self.db.execute("SELECT * FROM automation_hosts WHERE automation_id=? AND user_id=?",(automation_id,user_id)).fetchall()
        return {"directories":[dict(row) for row in dirs],"hosts":[{**dict(row),"allowed_operations":json.loads(row["allowed_operations"])} for row in hosts]}

    def get_automation(self, automation_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            query = "SELECT * FROM automations WHERE id=?"
            params: tuple[Any, ...] = (automation_id,)
            if user_id is not None:
                query += " AND user_id=?"; params += (user_id,)
            row = self.db.execute(query, params).fetchone()
        return self._automation_row(row)

    def list_automations(self, user_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            query = "SELECT * FROM automations WHERE archived=0"; params: tuple[Any, ...] = ()
            if user_id is not None:
                query += " AND user_id=?"; params = (user_id,)
            rows = self.db.execute(query + " ORDER BY updated_at DESC", params).fetchall()
        return [self._automation_row(row) for row in rows]  # type: ignore[misc]

    def record_automation_delivery(self, source: str, external_id: str, body_sha256: str,
                                   event_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self.db:
            existing = self.db.execute("SELECT * FROM automation_deliveries WHERE source=? AND external_id=?",
                                       (source, external_id)).fetchone()
            if existing:
                if existing["body_sha256"] != body_sha256:
                    raise ValueError("delivery id already used for different content")
                return {**dict(existing), "payload": json.loads(existing["payload"]), "duplicate": True}
            self.db.execute("INSERT INTO automation_deliveries(source,external_id,body_sha256,event_key,payload,received_at) VALUES(?,?,?,?,?,?)",
                            (source, external_id, body_sha256, event_key, json.dumps(payload, ensure_ascii=True), now()))
        return {"source": source, "external_id": external_id, "event_key": event_key,
                "payload": payload, "duplicate": False}

    def set_automation_enabled(self, automation_id: str, enabled: bool, checked_utc: int) -> dict[str, Any]:
        with self._lock, self.db:
            row = self.db.execute("SELECT archived FROM automations WHERE id=?", (automation_id,)).fetchone()
            if not row or row["archived"]:
                raise ValueError("automation not found")
            self.db.execute("UPDATE automations SET enabled=?,last_checked_utc=?,updated_at=? WHERE id=?",
                            (int(enabled), checked_utc, now(), automation_id))
        self.audit("automation", automation_id, "enabled" if enabled else "disabled", {})
        return self.get_automation(automation_id)  # type: ignore[return-value]

    def archive_automation(self, automation_id: str) -> dict[str, Any]:
        with self._lock, self.db:
            row = self.db.execute("SELECT archived FROM automations WHERE id=?", (automation_id,)).fetchone()
            if not row or row["archived"]:
                raise ValueError("automation not found")
            self.db.execute("UPDATE automations SET enabled=0,archived=1,updated_at=? WHERE id=?", (now(), automation_id))
        self.audit("automation", automation_id, "archived", {})
        return self.get_automation(automation_id)  # type: ignore[return-value]

    def update_automation_cursor(self, automation_id: str, version: int, checked_utc: int) -> None:
        self._execute("UPDATE automations SET last_checked_utc=MAX(last_checked_utc,?) WHERE id=? AND version=?",
                      (checked_utc, automation_id, version))

    def claim_automation_run(self, automation_id: str, trigger_kind: str, trigger_key: str, planned_at_utc: int,
                             workspace: str, environment: str, event: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock, self.db:
            automation = self.db.execute("SELECT * FROM automations WHERE id=?", (automation_id,)).fetchone()
            if not automation or automation["archived"] or not automation["enabled"]:
                raise ValueError("automation is disabled or archived")
            existing = self.db.execute(
                "SELECT * FROM automation_runs WHERE automation_id=? AND version=? AND trigger_key=?",
                (automation_id, automation["version"], trigger_key),
            ).fetchone()
            if existing:
                return self._run_row(existing)  # type: ignore[return-value]
            active = self.db.execute(
                "SELECT id FROM automation_runs WHERE automation_id=? AND status IN ('accepted','starting','running','waiting_approval','unknown','abandoned') LIMIT 1",
                (automation_id,),
            ).fetchone()
            definition = {key: automation[key] for key in ("name", "project_id", "profile", "action", "cron", "timezone", "prompt", "script_id",
                                                              "trigger_kind", "event_source", "event_pattern", "event_filter",
                                                              "repository", "credential_ref", "output_operation")}
            definition["allowed_operations"] = json.loads(automation["allowed_operations"] or "[]")
            owner_id = automation["user_id"] or ""
            directories = self.db.execute(
                "SELECT dir_id,label,mode FROM automation_dirs WHERE automation_id=? AND user_id=?",
                (automation_id, owner_id),
            ).fetchall()
            hosts = self.db.execute(
                """SELECT automation_hosts.host_id, automation_hosts.allowed_operations, remote_hosts.connector_id, remote_hosts.credential_ref
                   FROM automation_hosts LEFT JOIN remote_hosts ON remote_hosts.id = automation_hosts.host_id
                   WHERE automation_hosts.automation_id=? AND automation_hosts.user_id=?""",
                (automation_id, owner_id),
            ).fetchall()
            definition["directories"] = [dict(item) for item in directories]
            definition["hosts"] = [{**dict(item), "allowed_operations": json.loads(item["allowed_operations"] or "[]")} for item in hosts]
            if event is not None:
                definition["event"] = event
            run_id = str(uuid.uuid4())
            timestamp = now()
            status = "skipped" if active else "accepted"
            self.db.execute(
                """INSERT INTO automation_runs(id,automation_id,version,trigger_kind,trigger_key,planned_at_utc,status,definition,
                   thread_id,command_id,workspace,environment,error,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, automation_id, automation["version"], trigger_kind, trigger_key, planned_at_utc, status,
                 json.dumps(definition, ensure_ascii=True), str(uuid.uuid4()) if status == "accepted" and definition["action"] == "prompt" else None,
                 str(uuid.uuid4()) if status == "accepted" and definition["action"] == "prompt" else None,
                 workspace, environment, "previous run still owns the workspace" if active else None, timestamp, timestamp),
            )
        self.audit("automation_run", run_id, "claimed", {"status": status, "triggerKey": trigger_key})
        return self.get_automation_run(run_id)  # type: ignore[return-value]

    def get_automation_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM automation_runs WHERE id=?", (run_id,)).fetchone()
        return self._run_row(row)

    def list_automation_runs(self, automation_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            if automation_id:
                rows = self.db.execute("SELECT * FROM automation_runs WHERE automation_id=? ORDER BY created_at DESC LIMIT ?", (automation_id, limit)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM automation_runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._run_row(row) for row in rows]  # type: ignore[misc]

    def runs_for_delivery(self, source: str, external_id: str) -> list[dict[str, Any]]:
        trigger_key = f"event:{source}:{external_id}"
        with self._lock:
            rows = self.db.execute("SELECT * FROM automation_runs WHERE trigger_key=? ORDER BY created_at", (trigger_key,)).fetchall()
        return [self._run_row(row) for row in rows]  # type: ignore[misc]

    def active_automation_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM automation_runs WHERE status IN ('accepted','starting','running','waiting_approval') ORDER BY created_at").fetchall()
        return [self._run_row(row) for row in rows]  # type: ignore[misc]

    def claim_automation_start(self, run_id: str) -> bool:
        with self._lock, self.db:
            result = self.db.execute("UPDATE automation_runs SET status='starting',updated_at=? WHERE id=? AND status='accepted'", (now(), run_id))
            return result.rowcount == 1

    def claim_automation_script(self, run_id: str) -> bool:
        with self._lock, self.db:
            result = self.db.execute("UPDATE automation_runs SET status='running',updated_at=? WHERE id=? AND status='starting'", (now(), run_id))
            return result.rowcount == 1

    def update_automation_run(self, run_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"status", "result", "error"}
        changes = {key: value for key, value in fields.items() if key in allowed}
        if not changes:
            return self.get_automation_run(run_id)
        if "result" in changes:
            changes["result"] = json.dumps(changes["result"], ensure_ascii=True) if changes["result"] is not None else None
        changes["updated_at"] = now()
        clause = ",".join(f"{key}=?" for key in changes)
        self._execute(f"UPDATE automation_runs SET {clause} WHERE id=?", tuple(changes.values()) + (run_id,))
        return self.get_automation_run(run_id)

    def claim_connector_operation(self, run_id: str, operation_key: str, operation: str,
                                  repository: str, parameters: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self.db:
            existing = self.db.execute("SELECT * FROM connector_operations WHERE run_id=? AND operation_key=?",
                                       (run_id, operation_key)).fetchone()
            if existing:
                value = dict(existing)
                if (value["operation"] != operation or value["repository"] != repository or
                        json.loads(value["parameters"]) != parameters):
                    raise ValueError("operation key already used with different parameters")
                return value
            operation_id = str(uuid.uuid4())
            timestamp = now()
            self.db.execute("INSERT INTO connector_operations(id,run_id,operation_key,operation,repository,parameters,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                            (operation_id, run_id, operation_key, operation, repository,
                             json.dumps(parameters, ensure_ascii=True), "accepted", timestamp, timestamp))
        return self.get_connector_operation(operation_id)  # type: ignore[return-value]

    def get_connector_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM connector_operations WHERE id=?", (operation_id,)).fetchone()
        if row is None:
            return None
        value = dict(row)
        value["parameters"] = json.loads(value["parameters"])
        value["result"] = json.loads(value["result"]) if value["result"] else None
        return value

    def update_connector_operation(self, operation_id: str, status: str, result: Any = None,
                                   error: str | None = None) -> dict[str, Any]:
        self._execute("UPDATE connector_operations SET status=?,result=?,error=?,updated_at=? WHERE id=?",
                      (status, json.dumps(result, ensure_ascii=True) if result is not None else None,
                       error, now(), operation_id))
        return self.get_connector_operation(operation_id)  # type: ignore[return-value]

    def record_review(self, repository: str, pull_number: int, head_sha: str, run_id: str,
                      credential_ref: str, verdict: str) -> None:
        self._execute("INSERT OR REPLACE INTO automation_reviews(repository,pull_number,head_sha,run_id,credential_ref,verdict,created_at) VALUES(?,?,?,?,?,?,?)",
                      (repository, pull_number, head_sha, run_id, credential_ref, verdict, now()))

    def matching_reviews(self, repository: str, pull_number: int, head_sha: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM automation_reviews WHERE repository=? AND pull_number=? AND head_sha=?",
                                   (repository, pull_number, head_sha)).fetchall()
        return [dict(row) for row in rows]

    def unknown_runs_for_pull(self, repository: str, pull_number: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM automation_runs WHERE status='unknown'").fetchall()
        return [run for row in rows if (run := self._run_row(row)) and
                run["definition"].get("event", {}).get("repository") == repository and
                run["definition"].get("event", {}).get("number") == pull_number]

    def update_thread(self, thread_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"title", "codex_thread_id", "status", "profile", "approval_mode", "plan_mode", "mode", "workspace", "project_id", "archived", "parent_thread_id"}
        changes = {key: value for key, value in fields.items() if key in allowed}
        if not changes:
            return self.get_thread(thread_id)
        changes["updated_at"] = now()
        clause = ",".join(f"{key}=?" for key in changes)
        self._execute(f"UPDATE threads SET {clause} WHERE id=?", tuple(changes.values()) + (thread_id,))
        return self.get_thread(thread_id)

    def delete_thread(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
            if row is None:
                return None
            thread = dict(row)
            command_ids = [value[0] for value in self.db.execute("SELECT id FROM commands WHERE thread_id=?", (thread_id,)).fetchall()]
            if command_ids:
                placeholders = ",".join("?" for _ in command_ids)
                self.db.execute(f"DELETE FROM voices WHERE command_id IN ({placeholders})", command_ids)
            self.db.execute("DELETE FROM pending_requests WHERE thread_id=?", (thread_id,))
            self.db.execute("DELETE FROM operations WHERE thread_id=?", (thread_id,))
            self.db.execute("DELETE FROM events WHERE thread_id=?", (thread_id,))
            self.db.execute("DELETE FROM commands WHERE thread_id=?", (thread_id,))
            self.db.execute("DELETE FROM task_links WHERE parent_thread_id=? OR child_thread_id=?", (thread_id, thread_id))
            self.db.execute("DELETE FROM threads WHERE id=?", (thread_id,))
            self.db.execute("INSERT INTO audit(entity_type,entity_id,action,payload,created_at) VALUES(?,?,?,?,?)",
                            ("thread", thread_id, "deleted", json.dumps({"title": thread["title"]}), now()))
        return thread

    def create_command(self, data: dict[str, Any]) -> dict[str, Any]:
        timestamp = now()
        values = {
            "id": data.get("id") or str(uuid.uuid4()), "user_id": data.get("user_id"), "actor": data.get("actor", "single-user"),
            "source": data.get("source", "web"), "text": data["text"],
            "input_images": json.dumps(data.get("input_images", []), ensure_ascii=True),
            "input_files": json.dumps(data.get("input_files", []), ensure_ascii=True),
            "plan_mode": int(bool(data.get("plan_mode", False))), "task_mode": data.get("task_mode"),
            "thread_id": data.get("thread_id"),
            "profile": data.get("profile", "code"), "approval_mode": data.get("approval_mode", "ask"), "mode": data.get("mode", "start"),
            "expected_turn_id": data.get("expected_turn_id"), "related_command_id": data.get("related_command_id"),
            "related_voice_id": data.get("related_voice_id"), "status": data.get("status", "queued"),
            "tier": data.get("tier"), "provider_id": data.get("provider_id"), "model": data.get("model"),
            "config_key": data.get("config_key"), "config_revision": data.get("config_revision"),
            "fallback_provider_id": data.get("fallback_provider_id"), "fallback_model": data.get("fallback_model"),
            "fallback_config_key": data.get("fallback_config_key"), "routing_reason": data.get("routing_reason"),
            "created_at": timestamp, "updated_at": timestamp,
        }
        self._execute(
            "INSERT INTO commands(id,user_id,actor,source,text,input_images,input_files,plan_mode,task_mode,thread_id,profile,approval_mode,mode,expected_turn_id,related_command_id,related_voice_id,status,tier,provider_id,model,config_key,config_revision,fallback_provider_id,fallback_model,fallback_config_key,routing_reason,created_at,updated_at) VALUES(:id,:user_id,:actor,:source,:text,:input_images,:input_files,:plan_mode,:task_mode,:thread_id,:profile,:approval_mode,:mode,:expected_turn_id,:related_command_id,:related_voice_id,:status,:tier,:provider_id,:model,:config_key,:config_revision,:fallback_provider_id,:fallback_model,:fallback_config_key,:routing_reason,:created_at,:updated_at)", values,
        )
        self.audit("command", values["id"], "created", values)
        return self.get_command(values["id"])  # type: ignore[return-value]

    def get_command(self, command_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.db.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone())

    def find_command(self, command_id: str) -> dict[str, Any] | None:
        return self.get_command(command_id)

    def update_command(self, command_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"thread_id", "status", "native_turn_id", "native_request_id", "error", "attempts", "related_command_id", "model", "provider_id", "config_key", "routing_reason"}
        changes = {key: value for key, value in fields.items() if key in allowed}
        if not changes:
            return self.get_command(command_id)
        changes["updated_at"] = now()
        clause = ",".join(f"{key}=?" for key in changes)
        self._execute(f"UPDATE commands SET {clause} WHERE id=?", tuple(changes.values()) + (command_id,))
        self.audit("command", command_id, "updated", changes)
        return self.get_command(command_id)

    def claim_command_dispatch(self, command_id: str) -> bool:
        with self._lock, self.db:
            result = self.db.execute(
                "UPDATE commands SET status='dispatching',attempts=attempts+1,updated_at=? WHERE id=? AND status IN ('queued','reconcile') AND cancel_requested=0",
                (now(), command_id),
            )
            return result.rowcount == 1

    def request_command_stop(self, command_id: str, thread_id: str) -> dict[str, Any]:
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM commands WHERE id=? AND thread_id=?", (command_id, thread_id)).fetchone()
            if not row:
                raise ValueError("command not found in this thread")
            if row["status"] in {"queued", "reconcile", "dispatching", "submitted"}:
                status = "cancelled" if row["status"] in {"queued", "reconcile"} else row["status"]
                self.db.execute("UPDATE commands SET cancel_requested=1,status=?,updated_at=? WHERE id=?", (status, now(), command_id))
        command = self.get_command(command_id)
        self.audit("command", command_id, "stop_requested", {"status": command["status"]})
        return command  # type: ignore[return-value]

    def queue(self, limit: int = 100) -> list[dict[str, Any]]:
        return [self._row(row) for row in self.db.execute("SELECT * FROM commands WHERE status IN ('queued','reconcile') ORDER BY created_at LIMIT ?", (limit,)).fetchall()]  # type: ignore[misc]

    def commands_for_thread(self, thread_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM commands WHERE thread_id=? ORDER BY created_at DESC", (thread_id,)).fetchall()
        return [self._row(row) for row in rows]  # type: ignore[misc]

    def history_for_thread(self, thread_id: str) -> list[dict[str, Any]]:
        return self.commands_for_thread(thread_id)[::-1]

    def append_event(self, thread_id: str, kind: str, payload: Any, epoch: int = 1) -> dict[str, Any]:
        # Sequence allocation and insertion must share one transaction. Native
        # App Server notifications can arrive concurrently on the reader path.
        with self._lock, self.db:
            current = self.db.execute(
                "SELECT COALESCE(MAX(event_seq),0) FROM events WHERE thread_id=? AND stream_epoch=?",
                (thread_id, epoch),
            ).fetchone()[0]
            seq = current + 1
            self.db.execute(
                "INSERT INTO events(thread_id,stream_epoch,event_seq,kind,payload,created_at) VALUES(?,?,?,?,?,?)",
                (thread_id, epoch, seq, kind, json.dumps(payload), now()),
            )
        return {"threadId": thread_id, "streamEpoch": epoch, "eventSeq": seq, "kind": kind, "payload": payload}

    def events(self, thread_id: str, after: int = 0, epoch: int = 1) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM events WHERE thread_id=? AND stream_epoch=? AND event_seq>? ORDER BY event_seq", (thread_id, epoch, after)).fetchall()
        return [{"threadId": row["thread_id"], "streamEpoch": row["stream_epoch"], "eventSeq": row["event_seq"], "kind": row["kind"], "payload": json.loads(row["payload"])} for row in rows]

    def event_head(self, thread_id: str, epoch: int = 1) -> int:
        with self._lock:
            return self.db.execute(
                "SELECT COALESCE(MAX(event_seq),0) FROM events WHERE thread_id=? AND stream_epoch=?",
                (thread_id, epoch),
            ).fetchone()[0]

    def create_pending(self, thread_id: str | None, runtime_id: str, native_id: str, method: str, params: Any) -> dict[str, Any]:
        with self._lock, self.db:
            existing = self.db.execute("SELECT id FROM pending_requests WHERE runtime_id=? AND native_id=? ORDER BY created_at LIMIT 1",
                                       (runtime_id, native_id)).fetchone()
            if existing:
                return self.pending(existing["id"])  # type: ignore[return-value]
            pending_id = str(uuid.uuid4())
            self.db.execute("INSERT INTO pending_requests(id,thread_id,runtime_id,native_id,method,params,status,created_at) VALUES(?,?,?,?,?,?,?,?)", (pending_id, thread_id, runtime_id, native_id, method, json.dumps(params), "pending", now()))
        return self.pending(pending_id)  # type: ignore[return-value]

    def pending(self, pending_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM pending_requests WHERE id=?", (pending_id,)).fetchone()
        if not row:
            return None
        value = dict(row)
        value["params"] = json.loads(value["params"])
        return value

    def pending_list(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM pending_requests WHERE status IN ('pending','submitted') ORDER BY created_at").fetchall()
        return [self.pending(row["id"]) for row in rows]  # type: ignore[misc]

    def request_list(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT id FROM pending_requests ORDER BY created_at").fetchall()
        return [self.pending(row["id"]) for row in rows]  # type: ignore[misc]

    def claim_pending(self, pending_id: str, decision: Any, runtime_id: str) -> dict[str, Any] | None:
        with self._lock, self.db:
            cursor = self.db.execute(
                "UPDATE pending_requests SET status='submitted',decision=? WHERE id=? AND status='pending' AND runtime_id=?",
                (json.dumps(decision), pending_id, runtime_id),
            )
            if cursor.rowcount != 1:
                return None
        return self.pending(pending_id)

    def finish_pending(self, pending_id: str, status: str) -> dict[str, Any] | None:
        if status not in {"resolved", "delivery_failed", "expired"}:
            raise ValueError("invalid request resolution")
        self._execute("UPDATE pending_requests SET status=?,resolved_at=? WHERE id=?", (status, now(), pending_id))
        return self.pending(pending_id)

    def resolve_pending_native(self, runtime_id: str, native_id: str) -> None:
        self._execute(
            "UPDATE pending_requests SET status='resolved',resolved_at=? WHERE runtime_id=? AND native_id=? AND status IN ('pending','submitted')",
            (now(), runtime_id, native_id),
        )

    def expire_old_pending(self, runtime_id: str) -> None:
        self._execute(
            "UPDATE pending_requests SET status='expired',resolved_at=? WHERE runtime_id<>? AND status IN ('pending','submitted')",
            (now(), runtime_id),
        )

    def resolve_pending(self, pending_id: str, decision: Any, status: str = "resolved") -> dict[str, Any] | None:
        self._execute("UPDATE pending_requests SET status=?,decision=?,resolved_at=? WHERE id=? AND status='pending'", (status, json.dumps(decision), now(), pending_id))
        return self.pending(pending_id)

    def create_operation(self, host: str, operation: str, parameters: Any, thread_id: str | None = None) -> dict[str, Any]:
        op_id = str(uuid.uuid4())
        timestamp = now()
        self._execute("INSERT INTO operations(id,thread_id,host,operation,parameters,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)", (op_id, thread_id, host, operation, json.dumps(parameters), "pending_approval", timestamp, timestamp))
        return self.operation(op_id)  # type: ignore[return-value]

    def operation(self, operation_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
        if not row:
            return None
        value = dict(row)
        value["parameters"] = json.loads(value["parameters"])
        if value["result"]:
            try:
                value["result"] = json.loads(value["result"])
            except json.JSONDecodeError:
                pass
        return value

    def update_operation(self, operation_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"status", "approval_request_id", "result"}
        changes = {k: (json.dumps(v) if k == "result" else v) for k, v in fields.items() if k in allowed}
        changes["updated_at"] = now()
        clause = ",".join(f"{k}=?" for k in changes)
        self._execute(f"UPDATE operations SET {clause} WHERE id=?", tuple(changes.values()) + (operation_id,))
        return self.operation(operation_id)

    def link_child(self, parent: str, child: str) -> None:
        self._execute("INSERT OR REPLACE INTO task_links(parent_thread_id,child_thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?)", (parent, child, "running", now(), now()))

    def children(self, parent: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT l.*,t.title,t.status AS thread_status FROM task_links l JOIN threads t ON t.id=l.child_thread_id WHERE l.parent_thread_id=? ORDER BY l.created_at", (parent,)).fetchall()
        return [dict(row) for row in rows]

    def update_child(self, child: str, status: str, result: Any = None) -> None:
        self._execute("UPDATE task_links SET status=?,result=?,updated_at=? WHERE child_thread_id=?", (status, json.dumps(result) if result is not None else None, now(), child))

    def create_voice(self, voice_id: str, actor: str = "single-user", related_voice_id: str | None = None) -> dict[str, Any]:
        timestamp = now()
        self._execute("INSERT INTO voices(voice_id,actor,transcript,status,related_voice_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (voice_id, actor, None, "recorded", related_voice_id, timestamp, timestamp))
        return self.voice(voice_id)  # type: ignore[return-value]

    def voice(self, voice_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM voices WHERE voice_id=?", (voice_id,)).fetchone()
        return self._row(row)

    def update_voice(self, voice_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"transcript", "status", "command_id"}
        changes = {k: v for k, v in fields.items() if k in allowed}
        changes["updated_at"] = now()
        clause = ",".join(f"{k}=?" for k in changes)
        self._execute(f"UPDATE voices SET {clause} WHERE voice_id=?", tuple(changes.values()) + (voice_id,))
        return self.voice(voice_id)

