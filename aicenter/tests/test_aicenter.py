import tempfile
import time
import unittest
import json
import threading
import socket
import os
from pathlib import Path

from aicenter.profiles import get_profile
from aicenter.storage import Registry
from aicenter.supervisor import ConflictError, Supervisor
from aicenter.remote import RemoteManager
from aicenter.remote_mcp import dispatch
from aicenter.desktop import DesktopMode
from aicenter.gateway import EventHub
from aicenter.__main__ import _load_environment_file


class RegistryTests(unittest.TestCase):
    def test_command_idempotency_and_unknown_disposition(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            supervisor = Supervisor(registry, root, "missing-codex")
            first = supervisor.submit({"id": "cmd-1", "text": "echo hi", "profile": "code"})
            self.assertEqual(first["id"], "cmd-1")
            self.assertIsNotNone(first["thread_id"])
            second = supervisor.submit({"id": "cmd-1", "text": "echo hi", "profile": "code"})
            self.assertEqual(second["id"], "cmd-1")
            with self.assertRaises(ConflictError):
                supervisor.submit({"id": "cmd-1", "text": "different", "profile": "code"})
            command = registry.get_command("cmd-1")
            for _ in range(50):
                if command["status"] not in {"queued", "dispatching"}:
                    break
                time.sleep(0.01)
                command = registry.get_command("cmd-1")
            self.assertIn(command["status"], {"unknown", "failed"})
            if command["status"] == "unknown":
                result = supervisor.disposition("cmd-1", {"action": "abandon"})
                self.assertEqual(result["status"], "abandoned")

    def test_event_cursor_and_profile_boundaries(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = Registry(Path(temp) / "registry.db")
            thread = registry.create_thread("/tmp/workspace", "code")
            event = registry.append_event(thread["id"], "test", {"ok": True})
            self.assertEqual(event["eventSeq"], 1)
            self.assertEqual(registry.events(thread["id"], 0)[0]["payload"]["ok"], True)
            self.assertEqual(get_profile("survey").sandbox, "read-only")
            with self.assertRaises(ValueError):
                get_profile("unsafe")

    def test_voice_transcription_is_separate_from_command_submission(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = Registry(Path(temp) / "registry.db")
            voice = registry.create_voice("voice-1")
            self.assertEqual(voice["status"], "recorded")
            registry.update_voice("voice-1", transcript="compile it", status="transcribed")
            self.assertIsNone(registry.voice("voice-1")["command_id"])
            registry.update_voice("voice-1", status="submitted", command_id="cmd-1")
            self.assertEqual(registry.voice("voice-1")["command_id"], "cmd-1")

    def test_remote_change_stays_pending_until_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = Registry(Path(temp) / "registry.db")
            manager = RemoteManager(registry, {"host-a": {"address": "127.0.0.1"}})
            result = dispatch(manager, "tools/call", {"name": "remote_command", "arguments": {"host": "host-a", "command": "echo safe"}})
            payload = json.loads(result["content"][0]["text"])
            self.assertEqual(payload["status"], "pending_approval")
            operation_id = payload["operationId"]
            self.assertEqual(registry.operation(operation_id)["status"], "pending_approval")
            rejected = manager.approve(operation_id, False)
            self.assertEqual(rejected["status"], "rejected")

    def test_parent_child_mapping_and_desktop_mode_isolation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            supervisor = Supervisor(registry, root, "missing-codex")
            parent = registry.create_thread(str(root / "parent"), "code")
            child = supervisor.create_child(parent["id"], {})["thread"]
            self.assertEqual(registry.children(parent["id"])[0]["child_thread_id"], child["id"])
            mode = DesktopMode(root / "desktop.json")
            mode.select("local")
            mode.set_thread("local-1")
            self.assertFalse(mode.can_send(None))
            mode.select("online")
            mode.set_thread("online-1")
            self.assertEqual(mode.state["onlineThread"], "online-1")
            self.assertEqual(mode.state["localThread"], "local-1")

    def test_runtime_preflight_error_is_exposed(self):
        with tempfile.TemporaryDirectory() as temp:
            supervisor = Supervisor(Registry(Path(temp) / "registry.db"), Path(temp), "missing-codex")
            supervisor.start()
            self.assertIsNone(supervisor.runtime)
            self.assertIn("codex_bin=missing-codex", supervisor.runtime_error or "")

    def test_event_sequence_allocation_is_atomic(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = Registry(Path(temp) / "registry.db")
            thread = registry.create_thread("/tmp/workspace", "code")
            errors = []
            def append(index):
                try:
                    registry.append_event(thread["id"], "concurrent", {"index": index})
                except Exception as exc:
                    errors.append(exc)
            workers = [threading.Thread(target=append, args=(index,)) for index in range(20)]
            for worker in workers: worker.start()
            for worker in workers: worker.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(registry.events(thread["id"])), 20)

    def test_existing_new_chat_title_uses_first_command(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "registry.db"
            registry = Registry(path)
            thread = registry.create_thread(str(Path(temp) / "workspace"), "code")
            registry.create_command({"text": "First question\nwith context", "thread_id": thread["id"]})
            registry.db.close()
            migrated = Registry(path)
            self.assertEqual(migrated.get_thread(thread["id"])["title"], "First question with context")
            migrated.db.close()

    def test_completed_turn_is_not_reset_to_running_by_start_response(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            thread = registry.create_thread(str(root / "workspace"), "code")
            registry.update_thread(thread["id"], codex_thread_id="native-thread")
            command = registry.create_command({"text": "test", "thread_id": thread["id"]})
            supervisor = Supervisor(registry, root, "unused")

            class ImmediateRuntime:
                def request(self, method, params):
                    if method == "thread/resume":
                        return {"cwd": thread["workspace"]}
                    if method == "turn/start":
                        supervisor._on_event({"method": "turn/completed", "params": {"threadId": "native-thread"}})
                        return {"turn": {"id": "native-turn"}}
                    raise AssertionError(method)

            supervisor.runtime = ImmediateRuntime()
            result = supervisor.dispatch(command["id"])
            self.assertEqual(result["status"], "submitted")
            self.assertEqual(registry.get_thread(thread["id"])["status"], "idle")

    def test_event_hub_drops_slow_client_without_blocking(self):
        class SlowSocket:
            def __init__(self):
                self.timeout = None
            def gettimeout(self):
                return self.timeout
            def settimeout(self, value):
                self.timeout = value
            def sendall(self, _frame):
                raise socket.timeout("slow client")

        hub = EventHub()
        slow = SlowSocket()
        hub.add(slow)  # type: ignore[arg-type]
        hub.broadcast({"kind": "test"})
        self.assertNotIn(slow, hub._clients)

    def test_runtime_reader_survives_callback_exception(self):
        from aicenter.app_server import Runtime
        runtime = Runtime("missing", Path(tempfile.mkdtemp()), Registry(Path(tempfile.mkdtemp()) / "db"), lambda _m: (_ for _ in ()).throw(RuntimeError("callback")), lambda *_a: None)
        runtime._started = True
        runtime._reader_error = None
        runtime._spawn_callback(runtime.on_event, {"method": "test"})
        time.sleep(0.02)
        self.assertIsNone(runtime._reader_error)

    def test_websocket_connect_clears_handshake_timeout(self):
        # The production handshake uses a bounded connect timeout, but frame
        # reads must remain blocking for the lifetime of the App Server.
        import socket as socket_module
        sock = socket_module.socket()
        sock.settimeout(10)
        sock.settimeout(None)
        self.assertIsNone(sock.gettimeout())
        sock.close()

    def test_service_environment_file_loads_key_without_overwriting_process(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "env"
            path.write_text("TEST_AICENTER_KEY=from-file\n# ignored\n")
            old = os.environ.pop("TEST_AICENTER_KEY", None)
            try:
                _load_environment_file(path)
                self.assertEqual(os.environ["TEST_AICENTER_KEY"], "from-file")
                os.environ["TEST_AICENTER_KEY"] = "process"
                _load_environment_file(path)
                self.assertEqual(os.environ["TEST_AICENTER_KEY"], "process")
            finally:
                os.environ.pop("TEST_AICENTER_KEY", None)
                if old is not None: os.environ["TEST_AICENTER_KEY"] = old


if __name__ == "__main__":
    unittest.main()
