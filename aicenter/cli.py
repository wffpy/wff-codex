"""Gateway CLI for operators and scripts."""

from __future__ import annotations

import argparse
import json
import urllib.request


def request(base: str, method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as response:
        return json.load(response)


def main() -> None:
    parser = argparse.ArgumentParser(prog="aicenter")
    parser.add_argument("--url", default="http://127.0.0.1:8787")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("threads")
    send = sub.add_parser("send")
    send.add_argument("text")
    send.add_argument("--thread")
    send.add_argument("--profile", default="code", choices=["code", "ops", "survey"])
    args = parser.parse_args()
    if args.command == "threads":
        result = request(args.url, "GET", "/api/v1/threads")
    else:
        result = request(args.url, "POST", "/api/v1/commands", {"text": args.text, "thread_id": args.thread, "profile": args.profile, "source": "cli"})
    print(json.dumps(result, ensure_ascii=False, indent=2))
