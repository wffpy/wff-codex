import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aicenter import terminal as terminal_module
from aicenter.terminal import TerminalManager


def plain_shell(_workspace: Path) -> tuple[list[str], dict[str, str]]:
    # The sandboxed launcher needs bwrap. These tests exercise the pseudo-terminal
    # and session code with a plain POSIX shell that every test host has.
    return ["/bin/sh", "-i"], {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PS1": "$ ", "TERM": "dumb"}


def read_until(session, needle: str, timeout: float = 8.0) -> str:
    deadline = time.time() + timeout
    collected = ""
    offset = 0
    while time.time() < deadline:
        result = session.read_since(offset, wait=0.5)
        offset = result["offset"]
        collected += result["data"].decode("utf-8", "replace")
        if needle in collected:
            return collected
        if result["closed"]:
            break
    raise AssertionError(f"{needle!r} not found in terminal output: {collected!r}")


class TerminalSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name) / "workspace"
        self.manager = TerminalManager(plain_shell)

    def tearDown(self) -> None:
        for session_id in list(self.manager._sessions):
            self.manager.end("alice", session_id)
            self.manager.end("bob", session_id)
        self.temp.cleanup()

    def test_shell_runs_commands_and_keeps_state_between_inputs(self) -> None:
        session = self.manager.open("alice", "project-a", self.workspace, 100, 30)
        session.write(b"CARRIED=kept-value\n")
        session.write(b"echo value=$CARRIED\n")
        read_until(session, "value=kept-value")

    def test_resize_is_visible_to_the_shell(self) -> None:
        session = self.manager.open("alice", "project-a", self.workspace, 80, 24)
        session.resize(132, 40)
        time.sleep(0.2)
        session.write(b"stty size\n")
        read_until(session, "40 132")

    def test_exit_reports_status_and_closes_the_session(self) -> None:
        session = self.manager.open("alice", "project-a", self.workspace, 80, 24)
        session.write(b"exit 3\n")
        deadline = time.time() + 8
        result = session.read_since(0, wait=0.5)
        while not result["closed"] and time.time() < deadline:
            result = session.read_since(result["offset"], wait=0.5)
        self.assertTrue(result["closed"])
        self.assertEqual(result["exitCode"], 3)
        with self.assertRaises(ValueError):
            session.write(b"echo late\n")

    def test_sessions_are_per_user_and_per_project(self) -> None:
        first = self.manager.open("alice", "project-a", self.workspace, 80, 24)
        again = self.manager.open("alice", "project-a", self.workspace, 80, 24)
        self.assertIs(first, again)
        self.assertIsNone(self.manager.get("bob", first.id))
        self.assertIs(self.manager.get("alice", first.id), first)
        self.assertFalse(self.manager.end("bob", first.id))
        self.assertTrue(self.manager.get("alice", first.id) is not None)

    def test_session_limit_per_user(self) -> None:
        with mock.patch.object(terminal_module, "MAX_SESSIONS_PER_USER", 1):
            self.manager.open("alice", "project-a", self.workspace, 80, 24)
            with self.assertRaises(ValueError):
                self.manager.open("alice", "project-b", self.workspace, 80, 24)
            # Another user is not affected by alice's limit.
            other = self.manager.open("bob", "project-c", self.workspace, 80, 24)
            self.assertEqual(other.user_id, "bob")

    def test_output_offsets_resume_without_duplicates(self) -> None:
        session = self.manager.open("alice", "project-a", self.workspace, 80, 24)
        session.write(b"echo first-line\n")
        read_until(session, "first-line")
        head = session.read_since(0)
        self.assertIn(b"first-line", head["data"])
        again = session.read_since(head["offset"])
        self.assertEqual(again["data"], b"")

    def test_end_removes_the_session(self) -> None:
        session = self.manager.open("alice", "project-a", self.workspace, 80, 24)
        self.assertTrue(self.manager.end("alice", session.id))
        self.assertIsNone(self.manager.get("alice", session.id))

    def test_input_size_limit(self) -> None:
        session = self.manager.open("alice", "project-a", self.workspace, 80, 24)
        with self.assertRaises(ValueError):
            session.write(b"x" * (terminal_module.MAX_INPUT_BYTES + 1))


if __name__ == "__main__":
    unittest.main()
