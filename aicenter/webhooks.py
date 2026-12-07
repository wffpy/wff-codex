"""Verify signed event deliveries before they enter Automation."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any


MAX_BODY = 256 * 1024
MAX_AGE_SECONDS = 300


class WebhookVerifier:
    def __init__(self, path: Path):
        self.sources: dict[str, Any] = {}
        if path.exists():
            if path.stat().st_mode & 0o077:
                raise PermissionError("webhook secret file must be owner-only")
            self.sources = json.loads(path.read_text(encoding="utf-8"))

    def verify(self, source: str, headers: Any, body: bytes) -> tuple[str, str, dict[str, Any], str]:
        if not body or len(body) > MAX_BODY:
            raise ValueError("webhook body is empty or too large")
        config = self.sources.get(source)
        if not isinstance(config, dict) or not config.get("secret"):
            raise PermissionError("unknown webhook source")
        digest = hashlib.sha256(body).hexdigest()
        secret = config["secret"].encode()
        if config.get("kind") == "github":
            signature = headers.get("X-Hub-Signature-256", "")
            expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise PermissionError("invalid webhook signature")
            external_id = headers.get("X-GitHub-Delivery", "")
            event_name = headers.get("X-GitHub-Event", "")
            data = json.loads(body)
            action = data.get("action", "")
            event_key = f"{event_name}.{action}" if action else event_name
            subject = data.get("issue") or data.get("pull_request") or next(iter(data.get("pull_requests") or []), {})
            payload = {"title": subject.get("title", ""), "url": subject.get("html_url", ""),
                       "action": action, "number": data.get("number") or subject.get("number"),
                       "repository": (data.get("repository") or {}).get("full_name", ""),
                       "sender": (data.get("sender") or {}).get("login", ""),
                       "label": (data.get("label") or {}).get("name", ""),
                       "review_state": (data.get("review") or {}).get("state", ""),
                       "head_sha": subject.get("head", {}).get("sha", "")}
        elif config.get("kind") == "custom":
            external_id = headers.get("X-AICenter-Delivery", "")
            timestamp = headers.get("X-AICenter-Timestamp", "")
            if not timestamp.isdigit() or abs(time.time() - int(timestamp)) > MAX_AGE_SECONDS:
                raise PermissionError("webhook timestamp is outside replay window")
            signature = headers.get("X-AICenter-Signature", "")
            signed = f"{timestamp}.{external_id}.".encode() + body
            expected = "sha256=" + hmac.new(secret, signed, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise PermissionError("invalid webhook signature")
            data = json.loads(body)
            event_key = data.get("event", "")
            payload = data.get("payload") or {}
        else:
            raise ValueError("unsupported webhook source kind")
        if not external_id or len(external_id) > 128 or not isinstance(event_key, str) or not event_key or len(event_key) > 100:
            raise ValueError("delivery id and event name are required")
        if not isinstance(payload, dict):
            raise ValueError("webhook payload must be an object")
        return external_id, event_key, payload, digest
