"""Gateway CLI for operators and scripts."""

from __future__ import annotations

import argparse
import json
import urllib.request
import getpass
import os
import time
from pathlib import Path

from .auth import hash_password, public_user
from .storage import Registry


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
    users = sub.add_parser("users")
    user_sub = users.add_subparsers(dest="users_command", required=True)
    create = user_sub.add_parser("create")
    create.add_argument("username")
    create.add_argument("--display-name", default="")
    create.add_argument("--role", choices=["admin", "user"], default="user")
    create.add_argument("--password")
    create.add_argument("--quota-bytes", type=int, default=0)
    user_sub.add_parser("list")
    disable = user_sub.add_parser("disable")
    disable.add_argument("username")
    sub.add_parser("rollback-rehearse")
    parser.add_argument("--root", default=os.environ.get("AICENTER_ROOT", ".aicenter"))
    send = sub.add_parser("send")
    send.add_argument("text")
    send.add_argument("--thread")
    send.add_argument("--profile", default="code", choices=["code", "ops", "survey"])
    args = parser.parse_args()
    if args.command == "users":
        registry = Registry(Path(args.root).resolve() / "registry.db")
        if args.users_command == "create":
            password = args.password or getpass.getpass("Password: ")
            user = registry.create_user(args.username, args.display_name or args.username, args.role, hash_password(password), args.quota_bytes)
            if not registry.list_users() or len(registry.list_users()) == 1:
                registry.claim_unowned(user["id"])
            print(json.dumps(public_user(user), ensure_ascii=False, indent=2))
        elif args.users_command == "list":
            print(json.dumps(registry.list_users(), ensure_ascii=False, indent=2))
        else:
            user = registry.get_user_by_username(args.username)
            if not user: raise SystemExit("user not found")
            registry.disable_user(user["id"])
            print(json.dumps({"disabled": user["username"], "sessions_revoked": True}, ensure_ascii=False))
        return
    if args.command == "rollback-rehearse":
        from .launch_gate import rehearse_rollback
        print(json.dumps(rehearse_rollback(Path(args.root).resolve()), ensure_ascii=False))
        return
    elif args.command == "threads":
        result = request(args.url, "GET", "/api/v1/threads")
    else:
        result = request(args.url, "POST", "/api/v1/commands", {"text": args.text, "thread_id": args.thread, "profile": args.profile, "source": "cli"})
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
