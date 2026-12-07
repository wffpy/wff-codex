"""Trusted GitHub API operations with frozen per-run scope and durable accounting."""

from __future__ import annotations

import json
import hmac
import re
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable


OPERATIONS = {"comment_issue", "add_label", "create_pr", "review_pr", "merge_pr", "push_branch"}
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
REF = re.compile(r"[A-Za-z0-9_./-]{1,200}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")


class GitHubConnector:
    def __init__(self, registry: Any, path: Path, opener: Callable[..., Any] | None = None):
        self.registry = registry
        self.root = path.parent.resolve()
        self.config: dict[str, Any] = {}
        if path.exists():
            if path.stat().st_mode & 0o077:
                raise PermissionError("connector config must be owner-only")
            self.config = json.loads(path.read_text(encoding="utf-8"))
        self.opener = opener or urllib.request.urlopen
        self.api_base = str(self.config.get("api_base") or "https://api.github.com").rstrip("/")
        if not self.api_base.startswith("https://") and opener is None:
            raise ValueError("GitHub API must use HTTPS")

    def _credential(self, name: str, repository: str, operation: str) -> dict[str, Any]:
        credential = (self.config.get("credentials") or {}).get(name)
        if (not isinstance(credential, dict) or not credential.get("token") or
                repository not in credential.get("repositories", []) or
                operation not in credential.get("operations", [])):
            raise PermissionError("GitHub credential does not cover this repository and operation")
        return credential

    def _request(self, credential: dict[str, Any], method: str, path: str, body: Any = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.api_base + path, data=data, method=method, headers={
            "Authorization": "Bearer " + credential["token"], "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
        })
        with self.opener(request, timeout=20) as response:
            raw = response.read(1024 * 1024)
            return json.loads(raw) if raw else {}

    @staticmethod
    def _number(value: Any) -> int:
        number = int(value)
        if number <= 0:
            raise ValueError("pull or issue number must be positive")
        return number

    def execute(self, run: dict[str, Any], operation: str, parameters: dict[str, Any],
                operation_key: str) -> dict[str, Any]:
        definition = run["definition"]
        repository = definition.get("repository")
        if (not isinstance(repository, str) or not REPOSITORY.fullmatch(repository) or
                operation not in definition.get("allowed_operations", []) or operation not in OPERATIONS):
            raise PermissionError("operation is outside the frozen Automation scope")
        credential_ref = definition.get("credential_ref")
        credential = self._credential(credential_ref, repository, operation)
        if operation == "review_pr":
            developer_ref = (self.config.get("repositories") or {}).get(repository, {}).get("developer_credential_ref")
            developer = (self.config.get("credentials") or {}).get(developer_ref) or {}
            if not developer_ref or hmac.compare_digest(credential["token"], str(developer.get("token", ""))):
                raise PermissionError("review credential must be independent of development")
        path, body = ("", {}) if operation == "push_branch" else self._operation_request(repository, operation, parameters)
        record = self.registry.claim_connector_operation(run["id"], operation_key, operation, repository, parameters)
        if record["status"] != "accepted":
            return record
        self.registry.update_connector_operation(record["id"], "sent")
        if operation == "push_branch":
            try:
                result = self._push_branch(run, credential)
            except subprocess.TimeoutExpired:
                return self.registry.update_connector_operation(record["id"], "unknown", error="Git push timed out")
            except Exception as exc:
                return self.registry.update_connector_operation(record["id"], "unknown", error=str(exc))
            return self.registry.update_connector_operation(record["id"], "completed", result=result)
        method = "PUT" if operation == "merge_pr" else "POST"
        try:
            result = self._request(credential, method, path, body)
        except urllib.error.HTTPError as exc:
            status = "unknown" if exc.code >= 500 else "failed"
            return self.registry.update_connector_operation(record["id"], status, error=f"GitHub HTTP {exc.code}")
        except Exception as exc:
            return self.registry.update_connector_operation(record["id"], "unknown", error=str(exc))
        if operation == "review_pr" and parameters.get("verdict") == "APPROVE":
            self.registry.record_review(repository, self._number(parameters["number"]), parameters["head_sha"],
                                        run["id"], credential_ref, "approved")
        return self.registry.update_connector_operation(record["id"], "completed", result=result)

    def _operation_request(self, repository: str, operation: str,
                           parameters: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        prefix = f"/repos/{repository}"
        if operation == "comment_issue":
            number = self._number(parameters["number"])
            body = str(parameters["body"]).strip()
            if not body or len(body) > 10000:
                raise ValueError("comment body must contain 1-10000 characters")
            return f"{prefix}/issues/{number}/comments", {"body": body}
        if operation == "add_label":
            number = self._number(parameters["number"])
            label = str(parameters["label"])
            if not re.fullmatch(r"[A-Za-z0-9_.:/ -]{1,80}", label):
                raise ValueError("invalid label")
            return f"{prefix}/issues/{number}/labels", {"labels": [label]}
        if operation == "create_pr":
            head, base = str(parameters["head"]), str(parameters["base"])
            if not REF.fullmatch(head) or not REF.fullmatch(base):
                raise ValueError("invalid branch ref")
            return f"{prefix}/pulls", {"head": head, "base": base,
                                        "title": str(parameters["title"])[:200],
                                        "body": str(parameters.get("body", ""))[:10000]}
        if operation == "review_pr":
            number = self._number(parameters["number"])
            if not SHA.fullmatch(str(parameters["head_sha"])) or parameters.get("verdict") not in {"APPROVE", "REQUEST_CHANGES", "COMMENT"}:
                raise ValueError("invalid review commit or verdict")
            return f"{prefix}/pulls/{number}/reviews", {"commit_id": parameters["head_sha"],
                                                          "event": parameters["verdict"],
                                                          "body": str(parameters.get("body", ""))[:10000]}
        if operation == "merge_pr":
            number = self._number(parameters["number"])
            if not SHA.fullmatch(str(parameters["head_sha"])):
                raise ValueError("invalid merge commit")
            return f"{prefix}/pulls/{number}/merge", {"sha": parameters["head_sha"], "merge_method": "squash"}
        raise ValueError("unsupported connector operation")

    def read(self, credential_ref: str, repository: str, path: str) -> Any:
        credential = self._credential(credential_ref, repository, "read")
        if not path.startswith(f"/repos/{repository}/"):
            raise PermissionError("read path is outside the configured repository")
        return self._request(credential, "GET", path)

    def _git(self, workspace: Path, credential: dict[str, Any], *args: str) -> subprocess.CompletedProcess[str]:
        git_dir = self._git_dir(workspace)
        if not git_dir.is_dir():
            raise ValueError("trusted Git metadata is unavailable")
        with tempfile.TemporaryDirectory(prefix="aicenter-git-", dir=self.root) as temporary:
            helper = Path(temporary) / "askpass"
            token_file = Path(temporary) / "token"
            helper.write_text("#!/bin/sh\ncase \"$1\" in *Username*) printf '%s\\n' x-access-token;; *) cat \"$AICENTER_TOKEN_FILE\";; esac\n")
            helper.chmod(0o700)
            token_file.write_text(credential["token"])
            token_file.chmod(0o600)
            environment = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY") if key in os.environ}
            environment.update({"GIT_ASKPASS": str(helper), "AICENTER_TOKEN_FILE": str(token_file),
                                "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
                                "GIT_CONFIG_GLOBAL": os.devnull})
            return subprocess.run(["git", "--git-dir", str(git_dir), "--work-tree", str(workspace),
                                   "-c", "core.hooksPath=/dev/null", *args], env=environment, text=True,
                                  capture_output=True, timeout=60, check=False)

    def _git_dir(self, workspace: Path) -> Path:
        automation_root = self.root / "workspaces" / "automation"
        if workspace.name != "work" or not workspace.is_relative_to(automation_root):
            raise ValueError("Git workspace is outside Automation")
        return self.root / "codex" / "default" / "automation-git" / workspace.parent.name

    def _clone_url(self, repository: str) -> str:
        return f"https://github.com/{repository}.git"

    def prepare_workspace(self, run: dict[str, Any]) -> None:
        definition = run["definition"]
        repository = definition.get("repository")
        operation = definition.get("output_operation")
        if operation not in {"create_pr", "review_pr"}:
            return
        workspace = Path(run["workspace"]).resolve()
        if workspace.is_symlink() or not workspace.is_relative_to(self.root / "workspaces" / "automation"):
            raise ValueError("unsafe Automation workspace")
        checkout = self._git_dir(workspace)
        if checkout.is_symlink():
            raise ValueError("Automation checkout cannot be a symlink")
        if checkout.is_dir() and operation == "create_pr":
            return
        if not checkout.is_dir() and any(child.name != ".aicenter-tmp" for child in workspace.iterdir()):
            raise ValueError("Automation workspace has files but no Git checkout")
        credential = self._credential(definition["credential_ref"], repository, "read")
        settings = (self.config.get("repositories") or {}).get(repository) or {}
        base = str(settings.get("base_ref") or "main")
        if not REF.fullmatch(base):
            raise ValueError("invalid repository base ref")
        remote = self._clone_url(repository)
        if not checkout.is_dir():
            checkout.parent.mkdir(parents=True, exist_ok=True)
            initialized = subprocess.run(["git", "init", "--separate-git-dir", str(checkout), str(workspace)],
                                         capture_output=True, text=True, timeout=30, check=False)
            if initialized.returncode:
                raise RuntimeError("could not initialize trusted Automation checkout")
            for args in (("remote", "add", "origin", remote),):
                result = self._git(workspace, credential, *args)
                if result.returncode:
                    raise RuntimeError("could not initialize Automation checkout")
        event = definition.get("event") or {}
        review_number = event.get("number") if operation == "review_pr" else None
        ref = f"refs/pull/{self._number(review_number)}/head" if review_number else base
        result = self._git(workspace, credential, "fetch", "--depth=1", "origin", ref)
        if result.returncode:
            raise RuntimeError("could not fetch Automation base commit")
        branch = f"automation/{run['automation_id']}" if operation == "create_pr" else "review-snapshot"
        result = self._git(workspace, credential, "checkout", "-B", branch, "FETCH_HEAD")
        if result.returncode:
            raise RuntimeError("could not check out Automation base commit")

    def _push_branch(self, run: dict[str, Any], credential: dict[str, Any]) -> dict[str, Any]:
        workspace = Path(run["workspace"]).resolve()
        repository = run["definition"]["repository"]
        if not workspace.is_relative_to(self.root / "workspaces" / "automation") or not self._git_dir(workspace).is_dir():
            raise ValueError("Automation checkout is unavailable")
        branch = f"automation/{run['automation_id']}"
        steps = [("add", "-A"), ("-c", "user.name=AICenter", "-c", "user.email=aicenter@localhost", "commit", "-m", f"Automation {run['id']}"),
                 ("push", "-u", "origin", branch)]
        for args in steps:
            result = self._git(workspace, credential, *args)
            if result.returncode:
                raise RuntimeError("Git add, commit, or push failed")
        sha = self._git(workspace, credential, "rev-parse", "HEAD")
        if sha.returncode or not SHA.fullmatch(sha.stdout.strip()):
            raise RuntimeError("pushed commit could not be verified")
        return {"head": branch, "headSha": sha.stdout.strip(), "repository": repository}

    def merge_guard(self, run: dict[str, Any]) -> dict[str, Any]:
        definition = run["definition"]
        event = definition.get("event") or {}
        repository = definition.get("repository")
        number = self._number(event.get("number"))
        if event.get("repository") != repository:
            raise PermissionError("event repository differs from Automation scope")
        credential_ref = definition["credential_ref"]
        pull = self.read(credential_ref, repository, f"/repos/{repository}/pulls/{number}")
        if pull.get("state") != "open" or pull.get("draft") or pull.get("merged"):
            return {"merged": False, "reason": "pull request is not open and ready"}
        head_sha = pull.get("head", {}).get("sha")
        base_ref = pull.get("base", {}).get("ref")
        if not isinstance(head_sha, str) or not SHA.fullmatch(head_sha) or not isinstance(base_ref, str) or not REF.fullmatch(base_ref):
            raise ValueError("pull request head or base is unavailable")
        reviews = self.registry.matching_reviews(repository, number, head_sha)
        developer_ref = (self.config.get("repositories") or {}).get(repository, {}).get("developer_credential_ref")
        if not developer_ref or not any(review["verdict"] == "approved" and review["credential_ref"] != developer_ref for review in reviews):
            return {"merged": False, "reason": "independent review for current head is missing"}
        if self.registry.unknown_runs_for_pull(repository, number):
            return {"merged": False, "reason": "related Automation run has unknown outcome"}
        checks = self.read(credential_ref, repository, f"/repos/{repository}/commits/{head_sha}/check-runs")
        required = (self.config.get("repositories") or {}).get(repository, {}).get("required_checks", [])
        completed = {check["name"] for check in checks.get("check_runs", [])
                     if check.get("status") == "completed" and check.get("conclusion") == "success"}
        if not required or not set(required).issubset(completed):
            return {"merged": False, "reason": "required checks are missing or unsuccessful"}
        self.read(credential_ref, repository, f"/repos/{repository}/branches/{base_ref}/protection")
        current = self.read(credential_ref, repository, f"/repos/{repository}/pulls/{number}")
        if current.get("head", {}).get("sha") != head_sha:
            return {"merged": False, "reason": "pull request head changed"}
        operation = self.execute(run, "merge_pr", {"number": number, "head_sha": head_sha},
                                 f"merge:{repository}:{number}:{head_sha}")
        return {"merged": operation["status"] == "completed", "operationId": operation["id"],
                "operationStatus": operation["status"]}
