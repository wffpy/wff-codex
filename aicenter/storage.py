"""SQLite registry for AICenter business facts and rebuildable projections."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any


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
                    title TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    runtime_group TEXT NOT NULL,
                    codex_thread_id TEXT,
                    profile TEXT NOT NULL,
                    status TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'online',
                    project_id TEXT,
                    parent_thread_id TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS commands (
                    id TEXT PRIMARY KEY,
                    actor TEXT NOT NULL,
                    source TEXT NOT NULL,
                    text TEXT NOT NULL,
                    thread_id TEXT,
                    profile TEXT NOT NULL,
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
                    title TEXT NOT NULL,
                    workspace TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(threads)").fetchall()}
            if "project_id" not in columns:
                self.db.execute("ALTER TABLE threads ADD COLUMN project_id TEXT")
            project_columns = {row[1] for row in self.db.execute("PRAGMA table_info(projects)").fetchall()}
            if "workspace" not in project_columns:
                self.db.execute("ALTER TABLE projects ADD COLUMN workspace TEXT")
            for row in self.db.execute("SELECT id FROM projects WHERE workspace IS NULL").fetchall():
                workspace = self._project_workspace(row["id"])
                workspace.mkdir(parents=True, exist_ok=True)
                self.db.execute("UPDATE projects SET workspace=? WHERE id=?", (str(workspace), row["id"]))
            self.db.execute(
                """UPDATE threads SET title = substr(replace(
                    (SELECT text FROM commands WHERE commands.thread_id = threads.id
                     ORDER BY created_at LIMIT 1), char(10), ' '), 1, 48)
                   WHERE title = 'New chat' AND EXISTS
                    (SELECT 1 FROM commands WHERE commands.thread_id = threads.id)"""
            )

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row else None

    def _project_workspace(self, project_id: str) -> Path:
        return Path(self.path).resolve().parent / "workspaces" / "projects" / project_id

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

    def create_thread(self, workspace: str, profile: str, runtime_group: str = "default", mode: str = "online", parent_thread_id: str | None = None, thread_id: str | None = None, title: str = "New chat", project_id: str | None = None) -> dict[str, Any]:
        thread_id = thread_id or str(uuid.uuid4())
        timestamp = now()
        self._execute(
            "INSERT INTO threads(id,title,workspace,runtime_group,profile,status,mode,project_id,parent_thread_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (thread_id, title, workspace, runtime_group, profile, "created", mode, project_id, parent_thread_id, timestamp, timestamp),
        )
        self.audit("thread", thread_id, "created", {"workspace": workspace, "profile": profile})
        return self.get_thread(thread_id)  # type: ignore[return-value]

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone())

    def get_thread_by_native_id(self, native_thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.db.execute("SELECT * FROM threads WHERE codex_thread_id=?", (native_thread_id,)).fetchone())

    def list_threads(self, after: int | None = None) -> dict[str, Any]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM threads ORDER BY updated_at DESC").fetchall()
            seq = self.db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
        return {"data": [dict(row) for row in rows], "registrySeq": seq}

    def create_project(self, title: str, project_id: str | None = None) -> dict[str, Any]:
        project_id = project_id or str(uuid.uuid4())
        workspace = self._project_workspace(project_id)
        workspace.mkdir(parents=True, exist_ok=False)
        timestamp = now()
        self._execute("INSERT INTO projects(id,title,workspace,created_at,updated_at) VALUES(?,?,?,?,?)", (project_id, title.strip() or "New project", str(workspace), timestamp, timestamp))
        return self.get_project(project_id)  # type: ignore[return-value]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone())

    def list_projects(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM projects ORDER BY updated_at DESC").fetchall()
        return [dict(row) for row in rows]

    def update_thread(self, thread_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"title", "codex_thread_id", "status", "profile", "mode", "workspace", "project_id", "parent_thread_id"}
        changes = {key: value for key, value in fields.items() if key in allowed}
        if not changes:
            return self.get_thread(thread_id)
        changes["updated_at"] = now()
        clause = ",".join(f"{key}=?" for key in changes)
        self._execute(f"UPDATE threads SET {clause} WHERE id=?", tuple(changes.values()) + (thread_id,))
        return self.get_thread(thread_id)

    def create_command(self, data: dict[str, Any]) -> dict[str, Any]:
        timestamp = now()
        values = {
            "id": data.get("id") or str(uuid.uuid4()), "actor": data.get("actor", "single-user"),
            "source": data.get("source", "web"), "text": data["text"], "thread_id": data.get("thread_id"),
            "profile": data.get("profile", "code"), "mode": data.get("mode", "start"),
            "expected_turn_id": data.get("expected_turn_id"), "related_command_id": data.get("related_command_id"),
            "related_voice_id": data.get("related_voice_id"), "status": data.get("status", "queued"),
            "created_at": timestamp, "updated_at": timestamp,
        }
        self._execute(
            "INSERT INTO commands(id,actor,source,text,thread_id,profile,mode,expected_turn_id,related_command_id,related_voice_id,status,created_at,updated_at) VALUES(:id,:actor,:source,:text,:thread_id,:profile,:mode,:expected_turn_id,:related_command_id,:related_voice_id,:status,:created_at,:updated_at)", values,
        )
        self.audit("command", values["id"], "created", values)
        return self.get_command(values["id"])  # type: ignore[return-value]

    def get_command(self, command_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.db.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone())

    def find_command(self, command_id: str) -> dict[str, Any] | None:
        return self.get_command(command_id)

    def update_command(self, command_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"thread_id", "status", "native_turn_id", "native_request_id", "error", "attempts", "related_command_id"}
        changes = {key: value for key, value in fields.items() if key in allowed}
        if not changes:
            return self.get_command(command_id)
        changes["updated_at"] = now()
        clause = ",".join(f"{key}=?" for key in changes)
        self._execute(f"UPDATE commands SET {clause} WHERE id=?", tuple(changes.values()) + (command_id,))
        self.audit("command", command_id, "updated", changes)
        return self.get_command(command_id)

    def queue(self, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute("SELECT * FROM commands WHERE status IN ('queued','reconcile') ORDER BY created_at LIMIT ?", (limit,)).fetchall()]

    def commands_for_thread(self, thread_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM commands WHERE thread_id=? ORDER BY created_at DESC", (thread_id,)).fetchall()
        return [dict(row) for row in rows]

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
        pending_id = str(uuid.uuid4())
        self._execute("INSERT INTO pending_requests(id,thread_id,runtime_id,native_id,method,params,status,created_at) VALUES(?,?,?,?,?,?,?,?)", (pending_id, thread_id, runtime_id, native_id, method, json.dumps(params), "pending", now()))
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
            "UPDATE pending_requests SET status='resolved',resolved_at=? WHERE runtime_id=? AND native_id=? AND status='submitted'",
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

