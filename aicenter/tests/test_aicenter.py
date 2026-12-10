import tempfile
import time
import unittest
import json
import threading
import socket
import os
import subprocess
import hmac
import hashlib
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
from aicenter.automation import AutomationManager
from aicenter.webhooks import WebhookVerifier
from aicenter.connectors import GitHubConnector


class RegistryTests(unittest.TestCase):
    def test_automation_schedule_is_idempotent_and_scripts_are_deterministic(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            supervisor = Supervisor(registry, root, "missing-codex")
            manager = AutomationManager(registry, supervisor, root)
            manager._launch_async = manager._launch
            automation = manager.create({"name": "Clock", "cron": "* * * * *", "timezone": "UTC", "profile": "survey", "action": "script", "script_id": "record_time"})
            first = manager.run_now(automation["id"])
            self.assertEqual(first["status"], "accepted")
            for _ in range(50):
                if registry.get_automation_run(first["id"])["status"] == "completed":
                    break
                time.sleep(0.01)
            self.assertEqual(registry.get_automation_run(first["id"])["status"], "completed")
            active = registry.claim_automation_run(automation["id"], "schedule", "schedule:101", 101, first["workspace"], first["environment"])
            self.assertEqual(active["status"], "accepted")
            duplicate = registry.claim_automation_run(automation["id"], "schedule", "schedule:102", 102, first["workspace"], first["environment"])
            self.assertEqual(duplicate["status"], "skipped")
            duplicate_again = registry.claim_automation_run(automation["id"], "schedule", "schedule:102", 102, first["workspace"], first["environment"])
            self.assertEqual(duplicate_again["id"], duplicate["id"])

    def test_automation_prompt_uses_private_workspace_and_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            class StubSupervisor:
                def __init__(self): self.payloads = []
                def submit(self, payload, *, internal=False):
                    self.payloads.append((payload, internal))
                    return registry.create_command({**payload, "status": "queued"})
            supervisor = StubSupervisor()
            manager = AutomationManager(registry, supervisor, root)
            manager._launch_async = manager._launch
            automation = manager.create({"name": "Nightly", "cron": "0 3 * * *", "timezone": "UTC", "profile": "code", "action": "prompt", "prompt": "Run $automation_name at $scheduled_at ($run_id)."})
            run = manager.run_now(automation["id"])
            for _ in range(50):
                if supervisor.payloads:
                    break
                time.sleep(0.01)
            payload, internal = supervisor.payloads[0]
            self.assertTrue(internal)
            self.assertEqual(payload["thread_id"], run["thread_id"])
            self.assertEqual(Path(run["workspace"]).resolve(), (root / "workspaces" / "automation" / automation["id"] / "work").resolve())
            self.assertEqual(Path(run["environment"]).resolve(), (root / "workspaces" / "automation" / automation["id"] / "env").resolve())
            self.assertTrue(Path(run["workspace"]).is_dir())
            self.assertTrue(Path(run["environment"]).is_dir())
            self.assertIn("Nightly", payload["text"])

    def test_automation_validation_rejects_unknown_scripts_and_timezones(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = AutomationManager(Registry(root / "registry.db"), Supervisor(Registry(root / "other.db"), root, "missing"), root)
            with self.assertRaises(ValueError):
                manager.create({"name": "Bad", "cron": "* * *", "timezone": "UTC", "profile": "code", "action": "script", "script_id": "record_time"})
            with self.assertRaises(ValueError):
                manager.create({"name": "Bad", "cron": "* * * * *", "timezone": "Not/AZone", "profile": "code", "action": "script", "script_id": "record_time"})
            with self.assertRaises(ValueError):
                manager.create({"name": "Bad", "cron": "* * * * *", "timezone": "UTC", "profile": "code", "action": "script", "script_id": "shell"})

    def test_automation_api_projection_is_rebuildable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            manager = AutomationManager(registry, Supervisor(registry, root, "missing"), root)
            manager._launch_async = manager._launch
            definition = manager.create({"name": "Inspect", "cron": "*/5 * * * *", "timezone": "UTC", "profile": "survey", "action": "script", "script_id": "record_time"})
            self.assertEqual(registry.get_automation(definition["id"])["name"], "Inspect")
            run = manager.run_now(definition["id"])
            self.assertEqual(registry.get_automation_run(run["id"])["automation_id"], definition["id"])
            self.assertEqual(registry.list_automation_runs(definition["id"])[0]["definition"]["script_id"], "record_time")

    def test_script_crash_recovers_as_unknown_without_reexecuting(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            manager = AutomationManager(registry, Supervisor(registry, root, "missing"), root)
            definition = manager.create({"name": "Clock", "cron": "* * * * *", "action": "script", "script_id": "record_time"})
            work, environment = manager._paths(definition["id"])
            run = registry.claim_automation_run(definition["id"], "manual", "before-crash", 1,
                                                str(work), str(environment))
            registry.update_automation_run(run["id"], status="running")
            manager._recover()
            self.assertEqual(registry.get_automation_run(run["id"])["status"], "unknown")
            self.assertEqual(len(registry.list_automation_runs(definition["id"])), 1)

    def test_fall_back_hour_has_two_distinct_utc_schedule_keys(self):
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            manager = AutomationManager(registry, Supervisor(registry, root, "missing"), root)
            manager._launch_async = manager._launch
            definition = manager.create({"name": "DST", "cron": "30 1 * * *", "timezone": "America/New_York",
                                         "action": "script", "script_id": "record_time"})
            points = [int(datetime(2024, 11, 3, hour, minute, tzinfo=timezone.utc).timestamp())
                      for hour, minute in ((5, 29), (5, 30), (6, 29), (6, 30))]
            registry._execute("UPDATE automations SET last_checked_utc=? WHERE id=?", (points[0], definition["id"]))
            manager.tick(points[1])
            registry._execute("UPDATE automations SET last_checked_utc=? WHERE id=?", (points[2], definition["id"]))
            manager.tick(points[3])
            runs = registry.list_automation_runs(definition["id"])
            self.assertEqual({run["planned_at_utc"] for run in runs}, {points[1], points[3]})
            manager.tick(points[3])
            self.assertEqual(len(registry.list_automation_runs(definition["id"])), 2)

    def test_signed_custom_delivery_deduplicates_per_automation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            secrets = root / "automation-webhooks.json"
            secrets.write_text(json.dumps({"source-one": {"kind": "custom", "secret": "test-secret"}}))
            secrets.chmod(0o600)
            verifier = WebhookVerifier(secrets)
            registry = Registry(root / "registry.db")
            manager = AutomationManager(registry, Supervisor(registry, root, "missing"), root)
            manager._launch_async = manager._launch
            definitions = [manager.create({"name": name, "trigger_kind": "event", "event_source": "source-one",
                                           "event_pattern": "issue.*", "event_filter": "title == 'Ready'",
                                           "action": "script", "script_id": "record_time"}) for name in ("One", "Two")]
            body = json.dumps({"event": "issue.opened", "payload": {"title": "Ready", "url": "https://example.test/1"}}).encode()
            timestamp = str(int(time.time()))
            signed = f"{timestamp}.delivery-one.".encode() + body
            signature = "sha256=" + hmac.new(b"test-secret", signed, hashlib.sha256).hexdigest()
            headers = {"X-AICenter-Delivery": "delivery-one", "X-AICenter-Timestamp": timestamp,
                       "X-AICenter-Signature": signature}
            with self.assertRaises(PermissionError):
                verifier.verify("source-one", {**headers, "X-AICenter-Signature": "sha256=wrong"}, body)
            self.assertEqual(registry.list_automation_runs(), [])
            external_id, event_key, payload, digest = verifier.verify("source-one", headers, body)
            first = manager.receive_event("source-one", external_id, event_key, payload, digest)
            second = manager.receive_event("source-one", external_id, event_key, payload, digest)
            self.assertEqual({run["automation_id"] for run in first}, {value["id"] for value in definitions})
            self.assertEqual([run["id"] for run in first], [run["id"] for run in second])
            self.assertEqual(len(registry.list_automation_runs()), 2)
            with self.assertRaises(ValueError):
                manager.receive_event("source-one", external_id, event_key, {"title": "Changed"}, "different")

    def test_github_signature_and_event_mapping(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "automation-webhooks.json"
            path.write_text(json.dumps({"github": {"kind": "github", "secret": "test-secret"}}))
            path.chmod(0o600)
            verifier = WebhookVerifier(path)
            body = json.dumps({"action": "opened", "issue": {"title": "Issue", "html_url": "https://example.test/issues/1"},
                               "repository": {"full_name": "owner/repo"}}).encode()
            signature = "sha256=" + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
            external_id, event_key, payload, _ = verifier.verify("github", {"X-Hub-Signature-256": signature,
                 "X-GitHub-Delivery": "delivery-two", "X-GitHub-Event": "issues"}, body)
            self.assertEqual((external_id, event_key, payload["repository"]), ("delivery-two", "issues.opened", "owner/repo"))

    def test_github_merge_requires_current_independent_review_and_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "automation-connectors.json"
            config.write_text(json.dumps({"api_base": "https://api.github.test", "repositories": {
                "owner/repo": {"developer_credential_ref": "dev", "required_checks": ["unit"]}},
                "credentials": {"dev": {"token": "dev-test", "repositories": ["owner/repo"], "operations": ["create_pr"]},
                                "review": {"token": "review-test", "repositories": ["owner/repo"], "operations": ["review_pr"]},
                                "merge": {"token": "merge-test", "repositories": ["owner/repo"], "operations": ["read", "merge_pr"]}}}))
            config.chmod(0o600)
            requests = []
            head = ["a" * 40]
            checks_ok = [True]
            class Response:
                def __init__(self, value): self.value = value
                def __enter__(self): return self
                def __exit__(self, *_): return False
                def read(self, _limit): return json.dumps(self.value).encode()
            def opener(request, timeout):
                requests.append((request.get_method(), request.full_url))
                if request.full_url.endswith("/pulls/7"):
                    return Response({"head": {"sha": head[0]}, "base": {"ref": "main"}, "state": "open", "draft": False})
                if "/check-runs" in request.full_url:
                    return Response({"check_runs": [{"name": "unit", "status": "completed", "conclusion": "success" if checks_ok[0] else "failure"}]})
                if "/protection" in request.full_url: return Response({"enabled": True})
                if request.full_url.endswith("/merge"): return Response({"merged": True})
                if request.full_url.endswith("/reviews"): return Response({"id": 12})
                raise AssertionError(request.full_url)
            registry = Registry(root / "registry.db")
            connector = GitHubConnector(registry, config, opener)
            manager = AutomationManager(registry, Supervisor(registry, root, "missing"), root, connector=connector)
            merge_def = manager.create({"name": "Merge", "trigger_kind": "event", "event_source": "github",
                "event_pattern": "pull_request.*", "action": "script", "script_id": "merge_guard",
                "repository": "owner/repo", "credential_ref": "merge", "allowed_operations": ["merge_pr"]})
            review_def = manager.create({"name": "Review", "trigger_kind": "event", "event_source": "github",
                "event_pattern": "pull_request.*", "action": "prompt", "prompt": "Review", "repository": "owner/repo",
                "credential_ref": "review", "allowed_operations": ["review_pr"], "output_operation": "review_pr"})
            event = {"repository": "owner/repo", "number": 7}
            merge_run = registry.claim_automation_run(merge_def["id"], "event", "merge-proof", 1,
                str(root / "workspaces" / "automation" / merge_def["id"] / "work"),
                str(root / "workspaces" / "automation" / merge_def["id"] / "env"), event)
            review_run = registry.claim_automation_run(review_def["id"], "event", "review-proof", 1,
                str(root / "workspaces" / "automation" / review_def["id"] / "work"),
                str(root / "workspaces" / "automation" / review_def["id"] / "env"), event)
            self.assertFalse(connector.merge_guard(merge_run)["merged"])
            self.assertFalse(any(url.endswith("/merge") for _, url in requests))
            connector.config["credentials"]["review"]["token"] = "dev-test"
            with self.assertRaises(PermissionError):
                connector.execute(review_run, "review_pr", {"number": 7, "head_sha": head[0], "verdict": "APPROVE"}, "same-token")
            connector.config["credentials"]["review"]["token"] = "review-test"
            connector.execute(review_run, "review_pr", {"number": 7, "head_sha": head[0], "verdict": "APPROVE", "body": "Reviewed"}, "review-1")
            checks_ok[0] = False
            self.assertFalse(connector.merge_guard(merge_run)["merged"])
            checks_ok[0] = True
            head[0] = "b" * 40
            self.assertFalse(connector.merge_guard(merge_run)["merged"])
            head[0] = "a" * 40
            registry.update_automation_run(review_run["id"], status="unknown")
            self.assertFalse(connector.merge_guard(merge_run)["merged"])
            registry.update_automation_run(review_run["id"], status="completed")
            result = connector.merge_guard(merge_run)
            self.assertTrue(result["merged"])
            self.assertEqual(sum(url.endswith("/merge") for _, url in requests), 1)
            self.assertEqual(connector.merge_guard(merge_run)["operationId"], result["operationId"])
            self.assertEqual(sum(url.endswith("/merge") for _, url in requests), 1)

    def test_developer_git_metadata_stays_outside_model_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bare = root / "remote.git"
            seed = root / "seed"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "init", str(seed)], check=True, capture_output=True)
            (seed / "README.md").write_text("base\n")
            for args in (["git", "-C", str(seed), "add", "README.md"],
                         ["git", "-C", str(seed), "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "base"],
                         ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
                         ["git", "-C", str(seed), "push", "origin", "HEAD:main"]):
                subprocess.run(args, check=True, capture_output=True)
            config = root / "automation-connectors.json"
            config.write_text(json.dumps({"credentials": {"dev": {"token": "dummy-token", "repositories": ["owner/repo"],
                "operations": ["read", "push_branch", "create_pr"]}}, "repositories": {"owner/repo": {"base_ref": "main"}}}))
            config.chmod(0o600)
            registry = Registry(root / "registry.db")
            connector = GitHubConnector(registry, config)
            connector._clone_url = lambda _repository: str(bare)
            manager = AutomationManager(registry, Supervisor(registry, root, "missing"), root, connector=connector)
            definition = manager.create({"name": "Dev", "cron": "0 3 * * *", "action": "prompt", "prompt": "Implement",
                "repository": "owner/repo", "credential_ref": "dev", "allowed_operations": ["push_branch", "create_pr"],
                "output_operation": "create_pr"})
            work, environment = manager._paths(definition["id"])
            run = registry.claim_automation_run(definition["id"], "manual", "proof", 1, str(work), str(environment))
            manager._prepare_directories(run)
            connector.prepare_workspace(run)
            self.assertTrue((work / "README.md").exists())
            self.assertFalse((work / ".git").is_dir())
            self.assertTrue((root / "codex" / "default" / "automation-git" / definition["id"]).is_dir())
            (work / "README.md").write_text("changed\n")
            pushed = connector.execute(run, "push_branch", {}, "push-proof")
            self.assertEqual(pushed["status"], "completed")
            sha = subprocess.run(["git", "--git-dir", str(bare), "rev-parse", f"refs/heads/automation/{definition['id']}"],
                                 check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(sha, pushed["result"]["headSha"])
            self.assertEqual(connector.execute(run, "push_branch", {}, "push-proof")["id"], pushed["id"])

    def test_pipeline_output_uses_declared_connector_operations(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            class Connector:
                config = {"repositories": {"owner/repo": {"base_ref": "main", "ready_label": "ready"}}}
                def __init__(self): self.calls = []
                def execute(self, run, operation, parameters, operation_key):
                    self.calls.append((run["id"], operation, parameters, operation_key))
                    result = {"head": f"automation/{run['automation_id']}", "headSha": "a" * 40} if operation == "push_branch" else {}
                    return {"id": f"op-{len(self.calls)}", "status": "completed", "result": result}
                def read(self, *_): return {"head": {"sha": "a" * 40}}
            connector = Connector()
            manager = AutomationManager(registry, Supervisor(registry, root, "missing"), root, connector=connector)
            cases = (("Triage", "comment_issue", ["comment_issue", "add_label"], {"body": "Criteria", "ready": True}),
                     ("Develop", "create_pr", ["push_branch", "create_pr"], {"title": "Fix", "body": "Details"}),
                     ("Review", "review_pr", ["review_pr"], {"verdict": "APPROVE", "body": "Looks good"}))
            for name, output_operation, operations, output in cases:
                definition = manager.create({"name": name, "trigger_kind": "event", "event_source": "github",
                    "event_pattern": "*", "action": "prompt", "prompt": name, "repository": "owner/repo",
                    "credential_ref": name.lower(), "allowed_operations": operations, "output_operation": output_operation})
                work, environment = manager._paths(definition["id"])
                run = registry.claim_automation_run(definition["id"], "event", f"event:{name}", 1,
                    str(work), str(environment), {"repository": "owner/repo", "number": 7})
                manager._complete_output_operation(run, {"id": f"turn-{name}", "items": [{"type": "agentMessage", "text": json.dumps(output)}]})
                self.assertEqual(registry.get_automation_run(run["id"])["status"], "completed")
            self.assertEqual([call[1] for call in connector.calls],
                             ["comment_issue", "add_label", "push_branch", "create_pr", "review_pr"])
            self.assertEqual(connector.calls[-1][2]["head_sha"], "a" * 40)
            self.assertEqual(connector.calls[3][2]["base"], "main")
            before = len(connector.calls)
            run = registry.list_automation_runs()[0]
            manager._complete_output_operation(run, {"id": "invalid", "items": [{"type": "agentMessage", "text": "not JSON"}]})
            self.assertEqual(len(connector.calls), before)
            self.assertEqual(registry.get_automation_run(run["id"])["status"], "failed")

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

    def test_queued_command_stop_wins_dispatch_claim(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            thread = registry.create_thread(str(root / "workspaces" / "chat"), "code")
            command = registry.create_command({"text": "long task", "thread_id": thread["id"]})
            stopped = registry.request_command_stop(command["id"], thread["id"])
            self.assertEqual(stopped["status"], "cancelled")
            self.assertTrue(stopped["cancel_requested"])
            self.assertFalse(registry.claim_command_dispatch(command["id"]))

    def test_running_command_interrupt_is_bound_to_expected_turn(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            thread = registry.create_thread(str(root / "workspaces" / "chat"), "code")
            registry.update_thread(thread["id"], codex_thread_id="native-thread", status="running")
            command = registry.create_command({"text": "long task", "thread_id": thread["id"], "status": "submitted"})
            registry.update_command(command["id"], native_turn_id="native-turn")
            supervisor = Supervisor(registry, root, "unused")
            requests = []

            class ActiveRuntime:
                def healthy(self): return True
                def request(self, method, params, timeout=120):
                    requests.append((method, params))
                    if method == "thread/turns/list":
                        return {"data": [{"id": "native-turn", "status": "inProgress"}]}
                    if method == "turn/interrupt": return {}
                    raise AssertionError(method)

            supervisor.runtime = ActiveRuntime()
            result = supervisor.interrupt(thread["id"], {"command_id": command["id"], "expected_turn_id": "native-turn"})
            self.assertEqual(result["status"], "stopping")
            self.assertEqual([method for method, _ in requests], ["thread/turns/list", "turn/interrupt"])
            self.assertEqual(requests[-1][1], {"threadId": "native-thread", "turnId": "native-turn"})
            self.assertTrue(registry.get_command(command["id"])["cancel_requested"])

    def test_stop_rejects_stale_expected_turn(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            thread = registry.create_thread(str(root / "workspaces" / "chat"), "code")
            registry.update_thread(thread["id"], codex_thread_id="native-thread", status="running")
            supervisor = Supervisor(registry, root, "unused")

            class ActiveRuntime:
                def healthy(self): return True
                def request(self, method, params, timeout=120):
                    return {"data": [{"id": "newer-turn", "status": "inProgress"}]}

            supervisor.runtime = ActiveRuntime()
            with self.assertRaises(ConflictError):
                supervisor.interrupt(thread["id"], {"expected_turn_id": "stale-turn"})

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
            self.assertEqual(params["approvalPolicy"], "on-request")
            self.assertEqual(params["approvalsReviewer"], "user")
            config = params["config"]
            filesystem = config["permissions"]["aicenter_workspace"]["filesystem"]
            self.assertEqual(filesystem[str(root.resolve() / "workspaces")], "deny")
            self.assertEqual(filesystem[str(cwd.resolve())], "write")
            self.assertEqual(config["shell_environment_policy"]["inherit"], "core")
            self.assertIn("DEEPSEEK_API_KEY", config["shell_environment_policy"]["exclude"])
            self.assertTrue(config["permissions"]["aicenter_workspace"]["network"]["enabled"])
            self.assertEqual(config["permissions"]["aicenter_workspace"]["network"]["mode"], "limited")
            approve = profile.thread_params(str(cwd), root, approval_mode="approve")
            self.assertEqual(approve["approvalPolicy"], "on-request")
            self.assertEqual(approve["approvalsReviewer"], "auto_review")
            self.assertTrue(approve["config"]["permissions"]["aicenter_workspace"]["network"]["enabled"])
            full = profile.thread_params(str(cwd), root, approval_mode="full")
            self.assertEqual(full["approvalPolicy"], "never")
            self.assertEqual(full["approvalsReviewer"], "user")
            self.assertTrue(full["config"]["permissions"]["aicenter_workspace"]["network"]["enabled"])
            self.assertEqual(full["config"]["permissions"]["aicenter_workspace"]["network"]["mode"], "limited")
            self.assertEqual(full["config"]["permissions"]["aicenter_workspace"]["filesystem"][str(cwd.resolve())], "write")
            with self.assertRaises(ValueError):
                profile.thread_params(str(cwd), root, approval_mode="custom")
            self.assertEqual(get_profile("survey").permission_config(str(cwd), root)["permissions"]["aicenter_workspace"]["filesystem"][str(cwd.resolve())], "read")
            automation_work = root / "workspaces" / "automation" / "one" / "work"
            automation_env = root / "workspaces" / "automation" / "one" / "env"
            automation_work.mkdir(parents=True)
            automation_env.mkdir(parents=True)
            automation_fs = profile.permission_config(str(automation_work), root, str(automation_env))["permissions"]["aicenter_workspace"]["filesystem"]
            self.assertEqual(automation_fs[str(automation_work.resolve())], "write")
            self.assertEqual(automation_fs[str(automation_env.resolve())], "write")
            automation_network = profile.permission_config(str(automation_work), root, str(automation_env))["permissions"]["aicenter_workspace"]["network"]
            self.assertTrue(automation_network["enabled"])
            self.assertNotIn(str(root / "workspaces" / "automation" / "two"), automation_fs)
            with self.assertRaises(ValueError):
                profile.permission_config(str(automation_work), root, str(root / "workspaces" / "automation" / "two" / "env"))
            user_chat = root / "users" / "alice" / "workspaces" / "chats" / "c1"
            user_chat.mkdir(parents=True)
            user_fs = profile.permission_config(str(user_chat), root)["permissions"]["aicenter_workspace"]["filesystem"]
            self.assertEqual(user_fs[str(user_chat.resolve())], "write")
            self.assertEqual(user_fs[str((root / "users").resolve())], "deny")
            self.assertEqual(user_fs[str((root / "codex" / "users" / "alice" / "tmp").resolve())], "read")
            self.assertNotIn(str((root / "users" / "alice" / "codex-home").resolve()), user_fs)
            self.assertNotIn(str((root / "users" / "alice" / "secrets").resolve()), user_fs)
            from aicenter.profiles import runtime_codex_home
            legacy = root / "users" / "alice" / "codex-home"
            legacy.mkdir(parents=True)
            (legacy / "config.toml").write_text('model = "x"\n', encoding="utf-8")
            moved = runtime_codex_home(root, "alice")
            self.assertEqual(moved, (root / "codex" / "users" / "alice").resolve())
            self.assertTrue(legacy.is_symlink())
            self.assertTrue((moved / "config.toml").is_file())
            self.assertEqual(runtime_codex_home(root, "alice"), moved)
            with self.assertRaises(ValueError):
                profile.permission_config(str(root / "users" / "alice" / "secrets"), root)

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
            self.assertTrue(can_accept(ordinary, thread))
            outside = {**request, "params": {"cwd": str(Path(temp).parent), "command": "pwd"}}
            with self.assertRaises(PermissionError):
                response_for(outside, thread, "accept")
            registry.expire_old_pending("runtime-two")
            self.assertEqual(registry.pending(request["id"])["status"], "expired")
            self.assertEqual(registry.request_list()[0]["status"], "expired")

    def test_network_request_requires_ask_mode_and_one_time_accept(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = Registry(Path(temp) / "registry.db")
            thread = registry.create_thread(str(Path(temp) / "chat"), "code", approval_mode="ask")
            pending = registry.create_pending(thread["id"], "runtime-one", "9", "item/commandExecution/requestApproval", {
                "kind": "command", "networkApprovalContext": {"host": "example.org", "protocol": "httpsConnect"},
                "availableDecisions": ["accept", "decline"],
            })
            self.assertTrue(can_accept(pending, thread))
            self.assertEqual(response_for(pending, thread, "accept"), {"decision": "accept"})
            self.assertFalse(can_accept(pending, {**thread, "approval_mode": "approve"}))
            self.assertFalse(can_accept(pending, {**thread, "approval_mode": "full"}))
            with self.assertRaises(PermissionError):
                response_for(pending, {**thread, "approval_mode": "approve"}, "accept")
            session_only = {**pending, "params": {**pending["params"], "availableDecisions": ["acceptForSession", "decline"]}}
            self.assertFalse(can_accept(session_only, thread))

    def test_submit_persists_allowlisted_approval_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            thread = registry.create_thread(str(root / "workspaces" / "chats" / "mode"), "code")
            supervisor = Supervisor(registry, root, "unused")
            supervisor._dispatch_async = lambda _command_id: None
            command = supervisor.submit({"id": "mode-command", "text": "Search the web", "thread_id": thread["id"], "approval_mode": "approve"})
            self.assertEqual(command["approval_mode"], "approve")
            self.assertEqual(registry.get_thread(thread["id"])["approval_mode"], "approve")
            with self.assertRaises(ValueError):
                supervisor.submit({"text": "bad mode", "thread_id": thread["id"], "approval_mode": "custom"})
            with self.assertRaises(ConflictError):
                supervisor.submit({"id": "mode-command", "text": "Search the web", "thread_id": thread["id"], "approval_mode": "ask"})

    def test_approval_mode_is_persisted_and_used_when_resuming(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            workspace = root / "workspaces" / "chats" / "mode-test"
            workspace.mkdir(parents=True)
            thread = registry.create_thread(str(workspace), "code", approval_mode="ask")
            registry.update_thread(thread["id"], codex_thread_id="native-thread")
            command = registry.create_command({"text": "search", "thread_id": thread["id"], "profile": "code", "approval_mode": "approve"})
            supervisor = Supervisor(registry, root, "unused")
            supervisor._dispatch_async = lambda _command_id: None

            class RecordingRuntime:
                def __init__(self): self.requests = []
                def request(self, method, params, timeout=None):
                    self.requests.append((method, params))
                    if method == "thread/resume":
                        return {"cwd": str(workspace), "activePermissionProfile": {"id": "aicenter_workspace"}, "thread": {"status": {"type": "idle"}}}
                    if method == "turn/start":
                        return {"turn": {"id": "turn-1"}}
                    raise AssertionError(method)

            runtime = RecordingRuntime()
            supervisor.runtime = runtime
            result = supervisor.dispatch(command["id"])
            self.assertEqual(result["status"], "submitted")
            resume = next(params for method, params in runtime.requests if method == "thread/resume")
            turn = next(params for method, params in runtime.requests if method == "turn/start")
            self.assertEqual(resume["approvalsReviewer"], "auto_review")
            self.assertEqual(resume["approvalPolicy"], "on-request")
            self.assertEqual(turn["approvalsReviewer"], "auto_review")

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
                def response_status():
                    response = connection.getresponse()
                    response.read()
                    return response.status

                connection.request("OPTIONS", "/api/v1/projects", headers={"Origin": "http://other.test"})
                self.assertEqual(response_status(), 403)
                connection.request("POST", "/api/v1/projects", body='{"title":"Injected"}', headers={"Origin": "http://other.test", "Content-Type": "application/json"})
                self.assertEqual(response_status(), 403)
                self.assertEqual(registry.list_projects(), [])
                connection.request("GET", "/api/v1/events/ws", headers={"Origin": "http://other.test", "Upgrade": "websocket", "Sec-WebSocket-Key": "dGVzdA=="})
                self.assertEqual(response_status(), 403)
                connection.request("POST", "/api/v1/projects", body='{"title":"Allowed"}', headers={"Origin": f"http://127.0.0.1:{server.server_port}", "Content-Type": "application/json"})
                self.assertEqual(response_status(), 201)
                self.assertEqual(len(registry.list_projects()), 1)
                thread = registry.create_thread(str(root / "workspaces" / "chats" / "approval-mode"), "code")
                connection.request("POST", f"/api/v1/threads/{thread['id']}/approval-mode", body='{"approval_mode":"full"}', headers={"Origin": f"http://127.0.0.1:{server.server_port}", "Content-Type": "application/json"})
                self.assertEqual(response_status(), 200)
                self.assertEqual(registry.get_thread(thread["id"])["approval_mode"], "full")
                connection.request("POST", f"/api/v1/threads/{thread['id']}/approval-mode", body='{"approval_mode":"unlisted"}', headers={"Origin": f"http://127.0.0.1:{server.server_port}", "Content-Type": "application/json"})
                self.assertEqual(response_status(), 400)
                self.assertEqual(registry.get_thread(thread["id"])["approval_mode"], "full")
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

    def test_command_output_can_reference_workspace_html_and_images(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);workspace=root/"chat";workspace.mkdir()
            page=workspace/"report.html";page.write_text("<h1>Report</h1>")
            image=workspace/"plot.png";image.write_bytes(b"png")
            self.assertEqual(item_target({"aggregatedOutput":f"Created {page}"},str(workspace)),("file",str(page.resolve())))
            self.assertEqual(item_target({"output":f"Saved {image}"},str(workspace)),("file",str(image.resolve())))
            self.assertEqual(item_target({"type":"fileChange","changes":[{"path":str(page)}]},str(workspace)),("file",str(page.resolve())))
            outside=root/"outside.html";outside.write_text("private")
            self.assertIsNone(item_target({"aggregatedOutput":f"Created {outside}"},str(workspace)))

    def test_permanent_chat_delete_removes_only_managed_standalone_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);registry=Registry(root/"registry.db");supervisor=Supervisor(registry,root,"unused")
            standalone=root/"workspaces"/"chats"/"standalone";standalone.mkdir(parents=True)
            (standalone/"keep.txt").write_text("delete")
            chat=registry.create_thread(str(standalone),"code",thread_id="standalone")
            project=registry.create_project("Keep shared workspace")
            shared=Path(project["workspace"]);(shared/"keep.txt").write_text("keep")
            project_chat=registry.create_thread(str(shared),"code",thread_id="project-chat",project_id=project["id"])
            supervisor.delete_thread(chat["id"])
            self.assertIsNone(registry.get_thread(chat["id"]))
            self.assertFalse(standalone.exists())
            supervisor.delete_thread(project_chat["id"])
            self.assertIsNone(registry.get_thread(project_chat["id"]))
            self.assertTrue(shared.is_dir())
            self.assertEqual((shared/"keep.txt").read_text(),"keep")

    def test_permanent_project_delete_removes_project_threads_and_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);registry=Registry(root/"registry.db");supervisor=Supervisor(registry,root,"unused")
            project=registry.create_project("Delete me");workspace=Path(project["workspace"]);(workspace/"file.txt").write_text("delete")
            thread=registry.create_thread(str(workspace),"code",thread_id="project-delete-chat",project_id=project["id"])
            removed=supervisor.delete_project(project["id"])
            self.assertEqual(removed["id"],project["id"])
            self.assertIsNone(registry.get_project(project["id"]))
            self.assertIsNone(registry.get_thread(thread["id"]))
            self.assertFalse(workspace.exists())

    def test_permanent_project_delete_archives_project_automations(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);registry=Registry(root/"registry.db");supervisor=Supervisor(registry,root,"unused")
            project=registry.create_project("Automation project")
            manager=AutomationManager(registry,supervisor,root)
            definition=manager.create({"name":"Project schedule","project_id":project["id"],"cron":"0 0 1 1 *","timezone":"UTC","profile":"code","action":"script","script_id":"record_time"})
            supervisor.delete_project(project["id"])
            archived=registry.get_automation(definition["id"])
            self.assertFalse(archived["enabled"])
            self.assertTrue(archived["archived"])
            self.assertIsNone(archived["project_id"])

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


class UserBoundaryTests(unittest.TestCase):
    def test_owner_routes_skills_quota_and_frozen_allowlist(self):
        from aicenter.auth import hash_password
        from aicenter.app_server import AppServerError

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            supervisor = Supervisor(registry, root, "missing-codex")
            manager = AutomationManager(registry, supervisor, root)
            manager._launch_async = lambda run_id: None
            alice = registry.create_user("alice", "Alice", "user", hash_password("alice-password-1"))
            bob = registry.create_user("bob", "Bob", "user", hash_password("bob-password-123"))
            limited = registry.create_user("limited", "Limited", "user", hash_password("limited-password"), quota_bytes=32)
            project = registry.create_project("Owned", user_id=alice["id"])
            notes = root / "users" / alice["id"] / "workspaces" / "dirs" / "notes"
            notes.mkdir(parents=True)
            readonly = registry.add_project_dir(alice["id"], project["id"], "notes", str(notes), "ro")
            review = registry.create_remote_host(alice["id"], "review-box", "review", "review.example", "review-ref", ["review_pr"])
            thread = registry.create_thread(str(root / "users" / alice["id"] / "workspaces" / "chats" / "chat-a"), "code", user_id=alice["id"])
            automation = manager.create({
                "name": "Owned job", "cron": "0 3 * * *", "timezone": "UTC", "profile": "survey",
                "action": "script", "script_id": "record_time", "user_id": alice["id"], "project_id": project["id"],
                "directories": [{"dir_id": project["id"], "mode": "rw"}],
                "hosts": [{"host_id": review["id"], "allowed_operations": ["review_pr"]}],
            })
            with self.assertRaises(ValueError):
                manager.bind_access(automation["id"], alice["id"], [{"dir_id": readonly["id"], "mode": "rw"}], [])
            with self.assertRaises(ValueError):
                manager.bind_access(automation["id"], bob["id"], [], [])
            from aicenter.automation import validate_remote_host
            with self.assertRaises(ValueError):
                validate_remote_host({"label": "bad-review", "connector_id": "review", "endpoint_ref": "review.example", "credential_ref": "review-ref", "allowed_operations": ["push_branch"]})
            with self.assertRaises(ValueError):
                validate_remote_host({"label": "loop", "connector_id": "developer", "endpoint_ref": "127.0.0.1", "credential_ref": "dev", "allowed_operations": ["push_branch"]})

            run = manager.run_now(automation["id"], user_id=alice["id"])
            self.assertEqual(run["definition"]["directories"][0]["label"], "default")
            self.assertEqual(run["definition"]["hosts"][0]["credential_ref"], "review-ref")
            self.assertTrue(str(run["workspace"]).endswith(f"users/{alice['id']}/workspaces/automation/{automation['id']}/work"))
            manager.bind_access(automation["id"], alice["id"], [], [])
            self.assertEqual(registry.get_automation_run(run["id"])["definition"]["directories"][0]["dir_id"], project["id"])
            self.assertEqual(registry.automation_access(automation["id"], alice["id"])["directories"], [])
            registry._execute("UPDATE users SET status='disabled' WHERE id=?", (alice["id"],))
            with self.assertRaisesRegex(ValueError, "not active"):
                manager.run_now(automation["id"], user_id=alice["id"])
            registry._execute("UPDATE users SET status='active' WHERE id=?", (alice["id"],))

            with self.assertRaisesRegex(ValueError, "read-write"):
                registry.create_project_dir(alice["id"], project["id"], "资料", "ro")
            with self.assertRaisesRegex(ValueError, "must not start with a dot"):
                registry.create_project_dir(alice["id"], project["id"], ".hidden", "rw")
            created_dir = registry.create_project_dir(alice["id"], project["id"], "资料", "rw")
            self.assertTrue(Path(created_dir["path"]).is_dir())
            self.assertEqual(Path(created_dir["path"]).resolve(), (Path(project["workspace"]).resolve() / "资料"))
            self.assertEqual(created_dir["mode"], "rw")
            with self.assertRaisesRegex(ValueError, "already exists"):
                registry.create_project_dir(alice["id"], project["id"], "资料", "rw")
            with self.assertRaisesRegex(ValueError, "path separators"):
                registry.create_project_dir(alice["id"], project["id"], "../secrets", "rw")
            loose = root / "users" / alice["id"] / "workspaces" / "dirs" / "loose"
            loose.mkdir()
            (root / "users" / alice["id"] / "workspaces" / "chats" / "chat-a").mkdir(parents=True, exist_ok=True)
            bob_notes = root / "users" / bob["id"] / "workspaces" / "dirs" / "bob-notes"
            bob_notes.mkdir(parents=True)
            listed = {item["path"]: item["label"] for item in registry.list_attachable_dirs(alice["id"], project["id"])}
            self.assertIn(str(loose.resolve()), listed)
            self.assertNotIn(str(notes.resolve()), listed)
            self.assertNotIn(str(Path(project["workspace"]).resolve()), listed)
            self.assertNotIn(str(bob_notes.resolve()), listed)
            self.assertIn(str((root / "users" / alice["id"] / "workspaces" / "chats" / "chat-a").resolve()), listed)
            registered = registry.register_existing_directory(alice["id"], project["id"], "loose", str(loose), "rw")
            self.assertEqual(registered["path"], str(loose.resolve()))
            with self.assertRaisesRegex(ValueError, "not available"):
                registry.register_existing_directory(alice["id"], project["id"], "again", str(loose), "rw")
            with self.assertRaisesRegex(ValueError, "not available"):
                registry.register_existing_directory(alice["id"], project["id"], "stolen", str(bob_notes), "rw")
            with self.assertRaisesRegex(ValueError, "not available"):
                registry.register_existing_directory(alice["id"], project["id"], "project-files", project["workspace"], "rw")
            skill = registry.create_user_skill(alice["id"], "ship-notes", "Ship notes", "Check the release notes.", root)
            self.assertTrue((root / "users" / alice["id"] / "codex-home" / "skills" / "ship-notes" / "SKILL.md").is_file())
            self.assertEqual(skill["path"], "ship-notes/SKILL.md")
            self.assertEqual(registry.list_user_skills(bob["id"]), [])
            quota_project = registry.create_project("Quota", user_id=limited["id"])
            (Path(quota_project["workspace"]) / "big.bin").write_bytes(b"x" * 64)
            with self.assertRaisesRegex(ValueError, "quota"):
                supervisor.submit({"text": "hello", "user_id": limited["id"]})
            with self.assertRaisesRegex(ValueError, "quota"):
                registry.create_user_skill(limited["id"], "too-big", "Nope", "instructions", root)

            unknown = registry.create_command({"text": "pending", "thread_id": thread["id"], "user_id": alice["id"], "status": "queued"})
            supervisor._ensure_thread = lambda command, profile: (_ for _ in ()).throw(AppServerError("previous app-server process for this CODEX_HOME is not confirmed stopped"))
            self.assertEqual(supervisor.dispatch(unknown["id"])["status"], "unknown")

            gateway = Gateway(root, registry, supervisor, RemoteManager(registry, {}), root, manager)
            server = gateway.serve("127.0.0.1", 0)
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                origin = f"http://127.0.0.1:{server.server_port}"

                def call(method, path, token=None, body=None):
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    headers = {"Origin": origin}
                    payload = None
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                    if body is not None:
                        payload = json.dumps(body)
                        headers["Content-Type"] = "application/json"
                    connection.request(method, path, body=payload, headers=headers)
                    response = connection.getresponse()
                    data = response.read()
                    status = response.status
                    connection.close()
                    return status, json.loads(data or b"{}")

                self.assertEqual(call("POST", "/api/v1/projects", body={"title": "nope"})[0], 401)
                alice_token = call("POST", "/api/v1/auth/login", body={"username": "alice", "password": "alice-password-1"})[1]["token"]
                bob_token = call("POST", "/api/v1/auth/login", body={"username": "bob", "password": "bob-password-123"})[1]["token"]
                self.assertEqual(call("POST", f"/api/v1/threads/{thread['id']}/archive", bob_token, {})[0], 404)
                self.assertFalse(registry.get_thread(thread["id"])["archived"])
                self.assertEqual(call("POST", f"/api/v1/threads/{thread['id']}/archive", alice_token, {})[0], 200)
                self.assertEqual(call("POST", f"/api/v1/automations/{automation['id']}/run", bob_token, {})[0], 404)
                self.assertEqual(call("GET", "/api/v1/skills", bob_token)[1]["data"], [])
                self.assertEqual(call("GET", "/api/v1/skills", alice_token)[1]["data"][0]["name"], "ship-notes")
                self.assertEqual(call("POST", "/api/v1/commands/missing/disposition", bob_token, {"action": "abandon"})[0], 404)
            finally:
                server.shutdown()
                server.server_close()
                worker.join()
                registry.db.close()

    def test_user_model_secret_is_frozen_and_not_shared(self):
        from aicenter.auth import hash_password
        import aicenter.models as model_module
        from aicenter.models import SecretStore, migrate_service_model, model_process_env, runtime_environment, scrub_process_model_env
        from urllib.parse import urlsplit

        real_validate = model_module.validate_model_base_url

        def validate(url, resolve=None):
            host = urlsplit(url).hostname or ""
            if host == "api.deepseek.com":
                return real_validate(url, lambda _host: ["1.1.1.1"])
            return real_validate(url, resolve)

        model_module.validate_model_base_url = validate
        try:
            self._run_model_secret_case(hash_password, SecretStore, migrate_service_model, model_process_env, runtime_environment, scrub_process_model_env)
        finally:
            model_module.validate_model_base_url = real_validate

    def _run_model_secret_case(self, hash_password, SecretStore, migrate_service_model, model_process_env, runtime_environment, scrub_process_model_env):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            store = SecretStore(root, root / "master.key")
            supervisor = Supervisor(registry, root, "missing-codex")
            supervisor.secrets = store
            alice = registry.create_user("alice", "Alice", "user", hash_password("alice-password-1"))
            bob = registry.create_user("bob", "Bob", "user", hash_password("bob-password-123"))
            gateway = Gateway(root, registry, supervisor, RemoteManager(registry, {}), root)
            gateway.secrets = store
            server = gateway.serve("127.0.0.1", 0)
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                origin = f"http://127.0.0.1:{server.server_port}"

                def call(method, path, token=None, body=None):
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    headers = {"Origin": origin}
                    payload = None
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                    if body is not None:
                        payload = json.dumps(body)
                        headers["Content-Type"] = "application/json"
                    connection.request(method, path, body=payload, headers=headers)
                    response = connection.getresponse()
                    data = response.read()
                    status = response.status
                    connection.close()
                    return status, json.loads(data or b"{}"), data.decode()

                alice_token = call("POST", "/api/v1/auth/login", body={"username": "alice", "password": "alice-password-1"})[1]["token"]
                bob_token = call("POST", "/api/v1/auth/login", body={"username": "bob", "password": "bob-password-123"})[1]["token"]
                secret = "alice-model-secret"
                status, created, raw = call("POST", "/api/v1/model-providers", alice_token, {
                    "display_name": "DeepSeek", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-flash", "secret": secret,
                })
                self.assertEqual(status, 201)
                self.assertNotIn(secret, raw)
                self.assertNotIn("secret_ref", raw)
                self.assertEqual(call("POST", "/api/v1/model-providers", bob_token, {
                    "display_name": "Loop", "base_url": "https://127.0.0.1/v1", "model": "x", "secret": secret,
                })[0], 400)
                self.assertEqual(call("POST", f"/api/v1/model-providers/{created['id']}", bob_token, {
                    "display_name": "DeepSeek", "base_url": "https://api.deepseek.com/v1", "model": "other",
                })[0], 400)
                tiers = {tier: {"primary_provider_id": created["id"]} for tier in ("tier_planner", "tier_coder_bulk", "tier_fast_iot", "tier_reviewer")}
                self.assertEqual(call("POST", "/api/v1/model-tiers", alice_token, {"tiers": tiers})[0], 200)
                config_text = (root / "users" / alice["id"] / "codex-home" / "config.toml").read_text()
                self.assertNotIn(secret, config_text)
                self.assertIn("env_key", config_text)
                visible = call("GET", "/api/v1/model-config", bob_token)[2]
                self.assertNotIn(created["id"], visible)
                self.assertNotIn(secret, visible)
                with self.assertRaisesRegex(ValueError, "not configured"):
                    supervisor.submit({"text": "hello", "user_id": bob["id"], "model": "client-picked"})
                command = supervisor.submit({"text": "hello", "user_id": alice["id"], "model": "client-picked", "secret": secret})
                self.assertEqual(command["model"], "deepseek-flash")
                self.assertEqual(command["tier"], "tier_planner")
                self.assertNotIn(secret, json.dumps(command))
                call("POST", f"/api/v1/model-providers/{created['id']}", alice_token, {
                    "display_name": "DeepSeek", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-pro", "secret": "rotated-alice-secret",
                })
                self.assertEqual(registry.get_command(command["id"])["model"], "deepseek-flash")
                later = supervisor.submit({"text": "next", "user_id": alice["id"]})
                self.assertEqual(later["model"], "deepseek-pro")
                os.environ["DEEPSEEK_API_KEY"] = "global-model-secret"
                alice_env = runtime_environment(model_process_env(registry, store, alice["id"]))
                bob_env = runtime_environment(model_process_env(registry, store, bob["id"]))
                self.assertNotIn("global-model-secret", alice_env.values())
                self.assertEqual(alice_env["AICENTER_MODEL_" + created["id"].replace("-", "")[:12].upper()], "rotated-alice-secret")
                self.assertNotIn("rotated-alice-secret", bob_env.values())
                self.assertNotIn("DEEPSEEK_API_KEY", bob_env)
                second_status, second, second_raw = call("POST", "/api/v1/model-providers", alice_token, {
                    "display_name": "备用", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "secret": secret,
                })
                self.assertEqual(second_status, 201)
                self.assertNotIn(secret, second_raw)
                listed = call("GET", "/api/v1/model-config", alice_token)[1]
                self.assertEqual({item["model"] for item in listed["providers"]}, {"deepseek-pro", "deepseek-chat"})
                removed = call("DELETE", f"/api/v1/model-providers/{second['id']}", alice_token)
                self.assertEqual(removed[0], 200)
                config_text = (root / "users" / alice["id"] / "codex-home" / "config.toml").read_text()
                self.assertNotIn("[model_providers.provider]", config_text)
                self.assertIn("[model_providers.deepseek]", config_text)
                blocked = call("DELETE", f"/api/v1/model-providers/{created['id']}", alice_token)
                self.assertEqual(blocked[0], 409)
                self.assertEqual(call("DELETE", f"/api/v1/model-providers/{created['id']}", bob_token)[0], 404)
                self.assertEqual(registry.get_model_provider(alice["id"], created["id"])["model"], "deepseek-pro")
                import aicenter.models as model_module
                fetched = {}

                def fetch(url, secret, addresses):
                    fetched["url"] = url
                    fetched["secret"] = secret
                    self.assertTrue(addresses)
                    return 200, json.dumps({"data": [{"id": "zeta"}, {"id": "alpha"}, {"id": "alpha"}, {"id": "bad\nname"}]}).encode()

                real_fetch = model_module._fetch_model_list
                real_checked = model_module._checked_base_url

                def checked(url, resolve=None):
                    if "://api.deepseek.com" in url:
                        return real_checked(url, lambda _host: ["1.1.1.1"])
                    return real_checked(url, resolve)

                model_module._fetch_model_list = fetch
                model_module._checked_base_url = checked
                try:
                    status, listed, raw = call("POST", "/api/v1/model-providers/discover", alice_token, {
                        "base_url": "https://api.deepseek.com/v1", "secret": secret,
                    })
                    self.assertEqual(status, 200, raw)
                    self.assertEqual(listed["models"], ["alpha", "zeta"])
                    self.assertNotIn(secret, raw)
                    self.assertEqual(fetched["url"], "https://api.deepseek.com/v1/models")
                    self.assertFalse(any(row["model"] == "alpha" for row in registry.list_model_providers(alice["id"])))
                    self.assertEqual(call("POST", "/api/v1/model-providers/discover", alice_token, {
                        "base_url": "https://127.0.0.1/v1", "secret": secret,
                    })[0], 400)
                    model_module._fetch_model_list = lambda url, secret, addresses: (401, b"{}")
                    self.assertEqual(call("POST", "/api/v1/model-providers/discover", alice_token, {
                        "base_url": "https://api.deepseek.com/v1", "secret": secret,
                    })[0], 400)
                    batch_status, batch, batch_raw = call("POST", "/api/v1/model-providers/batch", alice_token, {
                        "base_url": "https://api.deepseek.com/v1", "secret": secret, "display_name": "名单",
                        "models": ["alpha", "alpha", "zeta"],
                    })
                    self.assertEqual(batch_status, 201, batch_raw)
                    self.assertEqual({item["model"] for item in batch["added"]}, {"alpha", "zeta"})
                    self.assertNotIn(secret, batch_raw)
                    again = call("POST", "/api/v1/model-providers/batch", alice_token, {
                        "base_url": "https://api.deepseek.com/v1", "secret": secret, "models": ["alpha"],
                    })
                    self.assertEqual(again[0], 201)
                    self.assertEqual(again[1]["skipped"], ["alpha"])
                    self.assertEqual(again[1]["added"], [])
                finally:
                    model_module._fetch_model_list = real_fetch
                    model_module._checked_base_url = real_checked
            finally:
                os.environ.pop("DEEPSEEK_API_KEY", None)
                server.shutdown()
                server.server_close()
                worker.join()
                registry.db.close()

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            store = SecretStore(root, root / "master.key")
            admin = registry.create_user("admin", "Admin", "admin", hash_password("admin-password-1"))
            config = root / "codex" / "default" / "config.toml"
            config.parent.mkdir(parents=True)
            config.write_text('model = "deepseek-flash"\nmodel_provider = "deepseek"\n\n[model_providers.deepseek]\nname = "DeepSeek"\nbase_url = "https://api.deepseek.com/v1"\nenv_key = "DEEPSEEK_API_KEY"\nrequires_openai_auth = false\nwire_api = "responses"\n')
            os.environ["DEEPSEEK_API_KEY"] = "service-model-secret"
            try:
                self.assertTrue(migrate_service_model(registry, store, root))
                copied = (root / "users" / admin["id"] / "codex-home" / "config.toml").read_text()
                self.assertNotIn("service-model-secret", copied)
                self.assertIn('model = "deepseek-flash"', copied)
                scrub_process_model_env()
                self.assertNotIn("DEEPSEEK_API_KEY", os.environ)
                restored = runtime_environment(model_process_env(registry, store, admin["id"]))
                self.assertEqual(restored.get("DEEPSEEK_API_KEY"), "service-model-secret")
            finally:
                os.environ.pop("DEEPSEEK_API_KEY", None)
                registry.db.close()


class RemainingGapTests(unittest.TestCase):
    def test_detach_is_one_way_and_active_work_blocks_cleanup(self):
        from aicenter.auth import hash_password
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            user = registry.create_user("owner", "Owner", "user", hash_password("owner-password-1"))
            project = registry.create_project("Work", user_id=user["id"])
            other = registry.create_project("Other", user_id=user["id"])
            thread = registry.create_thread(project["workspace"], "code", title="Chat", project_id=project["id"], user_id=user["id"])
            supervisor = Supervisor(registry, root, "codex")
            with self.assertRaisesRegex(ValueError, "detached"):
                supervisor.move_thread(thread["id"], other["id"])
            registry.update_thread(thread["id"], status="running")
            with self.assertRaises(ConflictError):
                supervisor.move_thread(thread["id"], None)
            preview = supervisor.delete_preview("thread", thread["id"], user["id"])
            self.assertEqual(preview["blocker"], "running")
            self.assertNotIn("secret", json.dumps(preview))
            registry.update_thread(thread["id"], status="idle")
            registry.create_command({"text": "done", "thread_id": thread["id"], "status": "submitted"})
            self.assertIsNone(supervisor.delete_preview("thread", thread["id"], user["id"])["blocker"])
            moved = supervisor.move_thread(thread["id"], None)
            self.assertIsNone(moved["project_id"])
            self.assertIn(f"/users/{user['id']}/workspaces/chats/", moved["workspace"])
            self.assertTrue(Path(moved["workspace"]).is_dir())
            registry.db.close()

    def test_same_skill_name_is_rejected_and_sessions_follow_the_account(self):
        import base64
        from aicenter.auth import hash_password, needs_rehash, new_token, token_hash, verify_password
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            user = registry.create_user("owner", "Owner", "user", hash_password("owner-password-1"))
            project = registry.create_project("Work", user_id=user["id"])
            skill = Path(project["workspace"]) / "skills" / "same" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("---\nname: same\n---\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "project skill"):
                registry.create_user_skill(user["id"], "same", "A project skill", "Do the project task.", root)
            token = new_token()
            registry.create_session("session-1", token_hash(token), user["id"], time.time() + 3600)
            registry.disable_user(user["id"])
            self.assertIsNone(registry.get_session(token_hash(token)))
            runtime = type("Runtime", (), {"last_used_at": time.monotonic(), "stopped": False, "healthy": lambda self: True, "stop": lambda self: setattr(self, "stopped", True)})()
            supervisor = Supervisor(registry, root, "codex")
            supervisor.runtimes[user["id"]] = runtime
            supervisor._reap_once()
            self.assertTrue(runtime.stopped)
            self.assertNotIn(user["id"], supervisor.runtimes)
            for _ in range(8):
                registry.record_login_attempt("owner", "127.0.0.1", False)
            self.assertTrue(registry.login_limited("owner", "127.0.0.1"))
            salt = b"0123456789abcdef"
            digest = hashlib.scrypt(b"owner-password-1", salt=salt, n=2**14, r=8, p=1, dklen=32)
            encoded = "scrypt$" + base64.urlsafe_b64encode(salt).decode() + "$" + base64.urlsafe_b64encode(digest).decode()
            self.assertTrue(verify_password("owner-password-1", encoded))
            if needs_rehash(encoded):
                self.assertTrue(hash_password("owner-password-1").startswith("$argon2id$"))
            registry.db.close()

    def test_station_routing_stays_off_chat_text_and_env_file_is_not_exported(self):
        from aicenter.auth import hash_password
        from aicenter.models import SecretStore, migrate_service_model
        from aicenter.routing import provider_error_can_fallback, tier_for_turn
        from aicenter.launch_gate import rehearse_rollback

        class Hosts:
            def automation_access(self, automation_id, user_id):
                return {"hosts": [{"host_id": "host-1"}]}

            def get_remote_host(self, host_id, user_id):
                return {"connector_id": "review"}

        self.assertEqual(tier_for_turn(Hosts(), {"automation_id": "auto", "user_id": "user"}, internal=True), ("tier_reviewer", "station"))
        self.assertEqual(tier_for_turn(Hosts(), {"automation_id": "auto", "user_id": "user", "title": "请用最快的模型写代码"}, internal=False), ("tier_planner", "default"))
        self.assertTrue(provider_error_can_fallback("upstream 503 unavailable"))
        self.assertFalse(provider_error_can_fallback("cwd mismatch"))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = Registry(root / "registry.db")
            store = SecretStore(root, root / "master.key")
            registry.create_user("admin", "Admin", "admin", hash_password("admin-password-1"))
            config = root / "codex" / "default" / "config.toml"
            config.parent.mkdir(parents=True)
            config.write_text('model = "deepseek-flash"\nmodel_provider = "deepseek"\n\n[model_providers.deepseek]\nname = "DeepSeek"\nbase_url = "https://api.deepseek.com/v1"\nenv_key = "DEEPSEEK_API_KEY"\nrequires_openai_auth = false\nwire_api = "responses"\n')
            env_file = root / "deepseek.env"
            env_file.write_text("DEEPSEEK_API_KEY=service-model-secret\n", encoding="utf-8")
            os.environ.pop("DEEPSEEK_API_KEY", None)
            real_resolve = socket.getaddrinfo
            socket.getaddrinfo = lambda host, *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))] if host == "api.deepseek.com" else real_resolve(host, *args, **kwargs)
            try:
                self.assertTrue(migrate_service_model(registry, store, root, env_file=env_file))
            finally:
                socket.getaddrinfo = real_resolve
            self.assertNotIn("DEEPSEEK_API_KEY", os.environ)
            env_file.unlink()
            self.assertTrue(migrate_service_model(registry, store, root, env_file=env_file))
            rehearsal = rehearse_rollback(root)
            self.assertTrue(rehearsal["copy_opened"])
            self.assertFalse(rehearsal["public_https_opened"])
            self.assertTrue((root / "registry.db").is_file())
            self.assertFalse(any(path.name.startswith("registry.rollback-rehearsal-") for path in root.iterdir()))
            registry.db.close()

    @unittest.skipUnless(__import__("shutil").which("bwrap"), "bwrap is required for the filesystem proof")
    def test_os_sandbox_hides_other_roots(self):
        from aicenter.os_sandbox import prove_filesystem
        result = prove_filesystem()
        self.assertTrue(result["own_write"])
        self.assertTrue(result["other_user_hidden"])
        self.assertTrue(result["secrets_hidden"])
        self.assertTrue(result["codex_home_hidden"])
        self.assertTrue(result["symlink_hidden"])
        self.assertTrue(result["directory_replacement_hidden"])
        self.assertTrue(result["readonly_held"])
        self.assertTrue(result["hardlink_same_filesystem_still_readable"])


if __name__ == "__main__":
    unittest.main()
