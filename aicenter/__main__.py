"""Run the AICenter Gateway."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from .gateway import Gateway
from .automation import AutomationManager
from .connectors import GitHubConnector
from .remote import RemoteManager
from .storage import Registry
from .supervisor import Supervisor
from .models import SecretStore, migrate_service_model, scrub_process_model_env
from .protocol import PROTOCOL


def _load_environment_file(path: Path) -> None:
    """Load service-owned non-exported credentials before App Server spawn."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and key.isidentifier():
            os.environ.setdefault(key, value)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m aicenter")
    parser.add_argument("--root", default=os.environ.get("AICENTER_ROOT", ".aicenter"))
    parser.add_argument("--host", default=os.environ.get("AICENTER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("AICENTER_PORT", "8787")))
    parser.add_argument("--codex-bin", default=os.environ.get("AICENTER_CODEX_BIN", "codex"))
    parser.add_argument("--max-turns", type=int, default=int(os.environ.get("AICENTER_MAX_TURNS", "4")))
    args = parser.parse_args()
    root = Path(args.root).resolve()
    env_file = Path(os.environ.get("AICENTER_ENV_FILE", "/etc/aicenter/deepseek.env"))
    registry = Registry(root / "registry.db")
    supervisor = Supervisor(registry, root, args.codex_bin, args.max_turns)
    remote_hosts = {}
    hosts_file = root / "remote-hosts.json"
    if hosts_file.exists():
        import json
        remote_hosts = json.loads(hosts_file.read_text())
    remote = RemoteManager(registry, remote_hosts)
    connector = GitHubConnector(registry, root / "automation-connectors.json")
    automations = AutomationManager(registry, supervisor, root, connector=connector)
    gateway = Gateway(root, registry, supervisor, remote, Path(__file__).parent / "web", automations)
    secrets = SecretStore(root, Path(os.environ.get("AICENTER_SECRET_KEY_FILE", "/etc/aicenter/model-master.key")))
    supervisor.secrets = secrets
    gateway.secrets = secrets
    if migrate_service_model(registry, secrets, root, env_file=env_file):
        scrub_process_model_env()
    automations.broadcast = gateway.events.broadcast
    supervisor.start()
    automations.start()
    server = gateway.serve(args.host, args.port)
    print(f"AICenter listening on http://{args.host}:{args.port} ({PROTOCOL['codexRevision']})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        automations.stop()
        supervisor.stop()


if __name__ == "__main__":
    main()
