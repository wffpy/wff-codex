"""Persistent interactive shells for Project workspaces.

One pseudo-terminal per (user, project). The gateway reads its output into a
bounded buffer; the browser reads it by byte offset, so a reconnect continues
where it left off. Input is written to the master side of the pseudo-terminal.
A session that nobody polls for IDLE_SECONDS is closed.
"""

from __future__ import annotations

import fcntl
import os
import pty
import select
import signal
import struct
import termios
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

OUTPUT_LIMIT = 1024 * 1024
IDLE_SECONDS = 20 * 60
MAX_SESSIONS_PER_USER = 4
MAX_INPUT_BYTES = 8192
COLS_RANGE = (20, 300)
ROWS_RANGE = (5, 120)

BuildArgv = Callable[[Path], tuple[list[str], dict[str, str]]]


def _size(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


class TerminalSession:
    def __init__(self, session_id: str, user_id: str, project_id: str, pid: int, master: int, cols: int, rows: int):
        self.id = session_id
        self.user_id = user_id
        self.project_id = project_id
        self._pid = pid
        self._master = master
        self._master_open = True
        self._cond = threading.Condition()
        self._buffer = bytearray()
        self._base = 0
        self.exit_code: int | None = None
        self.closed = False
        self.last_seen = time.time()
        self.resize(cols, rows)
        self._reader = threading.Thread(target=self._read_loop, name=f"terminal-read-{session_id[:8]}", daemon=True)
        self._waiter = threading.Thread(target=self._wait_loop, name=f"terminal-wait-{session_id[:8]}", daemon=True)
        self._reader.start()
        self._waiter.start()

    @classmethod
    def start(cls, user_id: str, project_id: str, argv: list[str], env: dict[str, str], cols: int, rows: int) -> "TerminalSession":
        session_id = uuid.uuid4().hex
        pid, master = pty.fork()
        if pid == 0:
            try:
                os.execve(argv[0], argv, env)
            except BaseException:
                os._exit(127)
        return cls(session_id, user_id, project_id, pid, master, cols, rows)

    def _end(self) -> int:
        return self._base + len(self._buffer)

    def _read_loop(self) -> None:
        while True:
            try:
                chunk = os.read(self._master, 65536)
            except OSError:
                break
            if not chunk:
                break
            with self._cond:
                self._buffer.extend(chunk)
                overflow = len(self._buffer) - OUTPUT_LIMIT
                if overflow > 0:
                    del self._buffer[:overflow]
                    self._base += overflow
                self._cond.notify_all()

    def _wait_loop(self) -> None:
        try:
            _, status = os.waitpid(self._pid, 0)
            code: int | None = os.waitstatus_to_exitcode(status)
        except ChildProcessError:
            code = None
        self._reader.join(timeout=2)
        with self._cond:
            self.exit_code = code
            self.closed = True
            self._cond.notify_all()

    def read_since(self, after: int, wait: float = 0.0) -> dict[str, Any]:
        with self._cond:
            self.last_seen = time.time()
            if wait > 0 and not self.closed and after >= self._end():
                self._cond.wait_for(lambda: self.closed or self._end() > after, timeout=wait)
            dropped = after < self._base
            start = max(after, self._base)
            data = bytes(self._buffer[start - self._base:])
            return {
                "data": data,
                "offset": self._end(),
                "closed": self.closed,
                "exitCode": self.exit_code,
                "dropped": dropped,
            }

    def write(self, data: bytes) -> None:
        if len(data) > MAX_INPUT_BYTES:
            raise ValueError("input is too large")
        with self._cond:
            if self.closed or not self._master_open:
                raise ValueError("terminal has ended")
        self.last_seen = time.time()
        view = memoryview(data)
        while view:
            _, writable, _ = select.select([], [self._master], [], 5)
            if not writable:
                raise ValueError("terminal is not accepting input")
            try:
                written = os.write(self._master, view[:4096])
            except OSError as exc:
                raise ValueError("terminal has ended") from exc
            view = view[written:]

    def resize(self, cols: int, rows: int) -> None:
        cols = _size(cols, *COLS_RANGE, default=100)
        rows = _size(rows, *ROWS_RANGE, default=30)
        if not self._master_open:
            return
        try:
            fcntl.ioctl(self._master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def close(self) -> None:
        with self._cond:
            running = not self.closed
        if running:
            try:
                os.killpg(self._pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self._waiter.join(timeout=3)
        self._reader.join(timeout=2)
        if self._master_open and not self._reader.is_alive():
            try:
                os.close(self._master)
            except OSError:
                pass
            self._master_open = False
        with self._cond:
            self.closed = True
            self._cond.notify_all()


class TerminalManager:
    def __init__(self, build_argv: BuildArgv):
        self._build_argv = build_argv
        self._lock = threading.Lock()
        self._sessions: dict[str, TerminalSession] = {}

    def open(self, user_id: str, project_id: str, workspace: Path, cols: int, rows: int) -> TerminalSession:
        with self._lock:
            self._reap_locked()
            for session in self._sessions.values():
                if session.user_id == user_id and session.project_id == project_id and not session.closed:
                    session.resize(cols, rows)
                    session.last_seen = time.time()
                    return session
            open_count = sum(1 for session in self._sessions.values() if session.user_id == user_id and not session.closed)
            if open_count >= MAX_SESSIONS_PER_USER:
                raise ValueError("too many open terminals; end one first")
            argv, env = self._build_argv(workspace)
            session = TerminalSession.start(user_id, project_id, argv, env, cols, rows)
            self._sessions[session.id] = session
            return session

    def get(self, user_id: str, session_id: str) -> TerminalSession | None:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None or session.user_id != user_id:
            return None
        return session

    def end(self, user_id: str, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.user_id != user_id:
                return False
            del self._sessions[session_id]
        session.close()
        return True

    def _reap_locked(self) -> None:
        now = time.time()
        for session_id, session in list(self._sessions.items()):
            if session.closed:
                del self._sessions[session_id]
            elif now - session.last_seen > IDLE_SECONDS:
                del self._sessions[session_id]
                session.close()
