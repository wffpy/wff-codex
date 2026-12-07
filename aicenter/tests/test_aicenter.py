import tempfile
import time
import unittest
import json
import threading
import socket
import os
import http.client
from pathlib import Path

from aicenter.profiles import get_profile
from aicenter.storage import Registry
from aicenter.supervisor import ConflictError, Supervisor
from aicenter.remote import RemoteManager
from aicenter.remote_mcp import dispatch
from aicenter.desktop import DesktopMode
from aicenter.gateway import EventHub, Gateway, request_view
from aicenter.requests import can_accept
from aicenter.requests import response_for
from aicenter.preview import item_target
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

    def test_project_chats_share_workspace_and_standalone_chats_do_not(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            project = registry.create_project("Example")
            self.assertTrue(Path(project["workspace"]).is_dir())
            supervisor = Supervisor(registry, root, "missing-codex")
            first = supervisor.submit({"text": "First", "project_id": project["id"]})
            second = supervisor.submit({"text": "Second", "project_id": project["id"]})
            standalone = supervisor.submit({"text": "Standalone"})
            self.assertEqual(registry.get_thread(first["thread_id"])["workspace"], project["workspace"])
            self.assertEqual(registry.get_thread(second["thread_id"])["workspace"], project["workspace"])
            self.assertEqual(
                registry.get_thread(standalone["thread_id"])["workspace"],
                str(root / "workspaces" / "chats" / standalone["thread_id"]),
            )
            with self.assertRaisesRegex(ValueError, "cannot be changed"):
                supervisor.submit({"text": "Move", "thread_id": standalone["thread_id"], "project_id": project["id"]})

    def test_legacy_project_chat_keeps_existing_cwd(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            project = registry.create_project("Old project")
            old_workspace = root / "workspaces" / "legacy-chat"
            thread = registry.create_thread(str(old_workspace), "code", project_id=project["id"])
            registry.db.close()
            migrated = Registry(root / "registry.db")
            self.assertEqual(migrated.get_thread(thread["id"])["workspace"], str(old_workspace))
            self.assertEqual(migrated.get_project(project["id"])["workspace"], project["workspace"])
            migrated.db.close()

    def test_completed_turn_is_not_reset_to_running_by_start_response(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            thread = registry.create_thread(str(root / "workspaces" / "chats" / "test"), "code")
            registry.update_thread(thread["id"], codex_thread_id="native-thread")
            command = registry.create_command({"text": "test", "thread_id": thread["id"]})
            supervisor = Supervisor(registry, root, "unused")

            class ImmediateRuntime:
                def request(self, method, params):
                    if method == "thread/resume":
                        return {"cwd": thread["workspace"], "activePermissionProfile": {"id": "aicenter_workspace"}}
                    if method == "turn/start":
                        supervisor._on_event({"method": "turn/completed", "params": {"threadId": "native-thread"}})
                        return {"turn": {"id": "native-turn"}}
                    raise AssertionError(method)

            supervisor.runtime = ImmediateRuntime()
            result = supervisor.dispatch(command["id"])
            self.assertEqual(result["status"], "submitted")
            self.assertEqual(registry.get_thread(thread["id"])["status"], "idle")
            self.assertTrue(Path(thread["workspace"]).is_dir())
            self.assertTrue((Path(thread["workspace"]) / ".aicenter-tmp").is_dir())

    def test_failed_resume_emits_persisted_command_status(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            thread = registry.create_thread(str(root / "workspaces" / "chats" / "old"), "code")
            registry.update_thread(thread["id"], codex_thread_id="native-thread")
            command = registry.create_command({"text": "retry", "thread_id": thread["id"]})
            supervisor = Supervisor(registry, root, "unused")
            emitted = []
            supervisor.broadcast = emitted.append

            class FailedRuntime:
                def request(self, method, _params):
                    raise ValueError(f"{method} unavailable")

            supervisor.runtime = FailedRuntime()
            result = supervisor.dispatch(command["id"])
            self.assertEqual(result["status"], "failed")
            self.assertTrue(Path(thread["workspace"]).is_dir())
            status_event = next(event for event in emitted if event.get("kind") == "command/status")
            self.assertEqual(status_event["payload"]["command"]["status"], "failed")
            self.assertEqual(status_event["payload"]["command"]["updated_at"], result["updated_at"])

    def test_permission_profile_denies_other_workspaces_and_model_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cwd = root / "workspaces" / "projects" / "one"
            cwd.mkdir(parents=True)
            profile = get_profile("code")
            params = profile.thread_params(str(cwd), root)
            self.assertEqual(params["permissions"], "aicenter_workspace")
            config = params["config"]
            filesystem = config["permissions"]["aicenter_workspace"]["filesystem"]
            self.assertEqual(filesystem[str(root.resolve() / "workspaces")], "deny")
            self.assertEqual(filesystem[str(cwd.resolve())], "write")
            self.assertEqual(config["shell_environment_policy"]["inherit"], "core")
            self.assertIn("DEEPSEEK_API_KEY", config["shell_environment_policy"]["exclude"])
            self.assertEqual(get_profile("survey").permission_config(str(cwd), root)["permissions"]["aicenter_workspace"]["filesystem"][str(cwd.resolve())], "read")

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

    def test_event_hub_replays_only_subscribed_thread(self):
        class RecordingSocket:
            def __init__(self):
                self.frames = []
            def gettimeout(self):
                return None
            def settimeout(self, _value):
                pass
            def sendall(self, frame):
                self.frames.append(frame)

        with tempfile.TemporaryDirectory() as temp:
            registry = Registry(Path(temp) / "registry.db")
            first = registry.create_thread("/tmp/one", "code")
            second = registry.create_thread("/tmp/two", "code")
            registry.append_event(first["id"], "first", {})
            missed = registry.append_event(first["id"], "second", {})
            hub = EventHub()
            sock = RecordingSocket()
            hub.add(sock)  # type: ignore[arg-type]
            hub.subscribe(sock, first["id"], 1, registry)  # type: ignore[arg-type]
            self.assertEqual(len(sock.frames), 1)
            hub.broadcast(missed)
            self.assertEqual(len(sock.frames), 1)
            hub.broadcast(registry.append_event(second["id"], "other", {}))
            self.assertEqual(len(sock.frames), 1)
            hub.broadcast(registry.append_event(first["id"], "third", {}))
            self.assertEqual(len(sock.frames), 2)

    def test_native_request_is_one_time_and_workspace_bounded(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = Registry(Path(temp) / "registry.db")
            thread = registry.create_thread(str(Path(temp) / "chat"), "code")
            request = registry.create_pending(thread["id"], "runtime-one", "7", "item/commandExecution/requestApproval", {"kind": "humanCommand", "cwd": thread["workspace"], "command": "pwd"})
            self.assertTrue(can_accept(request, thread))
            self.assertEqual(response_for(request, thread, "accept"), {"decision": "accept"})
            self.assertEqual(registry.claim_pending(request["id"], {"decision": "accept"}, "runtime-one")["status"], "submitted")
            self.assertIsNone(registry.claim_pending(request["id"], {"decision": "decline"}, "runtime-one"))
            ordinary = {**request, "params": {**request["params"], "kind": "command"}}
            self.assertFalse(can_accept(ordinary, thread))
            outside = {**request, "params": {"cwd": str(Path(temp).parent), "command": "pwd"}}
            with self.assertRaises(PermissionError):
                response_for(outside, thread, "accept")
            registry.expire_old_pending("runtime-two")
            self.assertEqual(registry.pending(request["id"])["status"], "expired")
            self.assertEqual(registry.request_list()[0]["status"], "expired")

    def test_request_projection_omits_secret_answers(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = Registry(Path(temp) / "registry.db")
            thread = registry.create_thread(str(Path(temp) / "chat"), "code")
            request = registry.create_pending(thread["id"], "runtime-one", "8", "item/tool/requestUserInput", {"questions": [{"id": "token", "question": "Token", "isSecret": True}]})
            submitted = registry.claim_pending(request["id"], {"answers": {"token": {"answers": ["secret-value"]}}}, "runtime-one")
            projection = request_view(submitted, thread)
            self.assertEqual(projection["decisionAction"], "answer")
            self.assertNotIn("decision", projection)
            self.assertNotIn("secret-value", json.dumps(projection))

    def test_gateway_rejects_cross_origin_commands_and_websockets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            supervisor = Supervisor(registry, root, "unused")
            gateway = Gateway(root, registry, supervisor, RemoteManager(registry, {}), root)
            server = gateway.serve("127.0.0.1", 0)
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
                connection.request("OPTIONS", "/api/v1/projects", headers={"Origin": "http://other.test"})
                self.assertEqual(connection.getresponse().status, 403)
                connection.request("POST", "/api/v1/projects", body='{"title":"Injected"}', headers={"Origin": "http://other.test", "Content-Type": "application/json"})
                self.assertEqual(connection.getresponse().status, 403)
                self.assertEqual(registry.list_projects(), [])
                connection.request("GET", "/api/v1/events/ws", headers={"Origin": "http://other.test", "Upgrade": "websocket", "Sec-WebSocket-Key": "dGVzdA=="})
                self.assertEqual(connection.getresponse().status, 403)
                connection.request("POST", "/api/v1/projects", body='{"title":"Allowed"}', headers={"Origin": f"http://127.0.0.1:{server.server_port}", "Content-Type": "application/json"})
                self.assertEqual(connection.getresponse().status, 201)
                self.assertEqual(len(registry.list_projects()), 1)
                connection.close()
            finally:
                server.shutdown()
                server.server_close()
                worker.join()
                registry.db.close()

    def test_preview_requires_native_target_within_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            page = workspace / "index.html"
            page.write_text("<p>preview</p>")
            self.assertEqual(item_target({"mcpAppResourceUri": page.as_uri()}, str(workspace)), ("file", str(page.resolve())))
            self.assertIsNone(item_target({"mcpAppResourceUri": (root / "private.html").as_uri()}, str(workspace)))
            self.assertIsNone(item_target({"mcpAppResourceUri": "javascript:alert(1)"}, str(workspace)))
            self.assertEqual(item_target({"mcpAppResourceUri": "https://example.test/preview"}, str(workspace)), ("url", "https://example.test/preview"))

    def test_unknown_reconcile_requires_native_message_id(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            thread = registry.create_thread(str(root / "chat"), "code")
            registry.update_thread(thread["id"], codex_thread_id="native")
            command = registry.create_command({"id": "cmd-reconcile", "text": "test", "thread_id": thread["id"], "status": "unknown"})
            supervisor = Supervisor(registry, root, "unused")

            class StubRuntime:
                def __init__(self, data):
                    self.data = data
                def request(self, _method, _params):
                    return {"data": self.data}

            supervisor.runtime = StubRuntime([])
            self.assertEqual(supervisor.reconcile(command["id"])["status"], "unknown")
            supervisor.runtime = StubRuntime([{"turnId": "turn-one", "item": {"type": "userMessage", "clientId": command["id"]}}])
            result = supervisor.reconcile(command["id"])
            self.assertEqual(result["status"], "submitted")
            self.assertEqual(result["native_turn_id"], "turn-one")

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
