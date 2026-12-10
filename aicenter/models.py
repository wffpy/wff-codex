"""Per-user model providers, encrypted secrets, and process environment isolation."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .storage import Registry


MODEL_ENV_KEYS = ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")
TIERS = ("tier_planner", "tier_coder_bulk", "tier_fast_iot", "tier_reviewer")
DEFAULT_CHAT_TIER = "tier_planner"
SECRET_REF = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
CONFIG_KEY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ENV_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def scrub_process_model_env() -> None:
    for key in MODEL_ENV_KEYS:
        os.environ.pop(key, None)


def runtime_environment(model_env: dict[str, str] | None) -> dict[str, str]:
    """Copy the process environment. A dict, even empty, removes inherited model keys first."""
    env = os.environ.copy()
    if model_env is None:
        return env
    for key in list(env):
        if key in MODEL_ENV_KEYS or key.startswith("AICENTER_MODEL_"):
            env.pop(key, None)
    env.update(model_env)
    return env


def _checked_base_url(url: str, resolve: Callable[[str], list[str]] | None = None) -> tuple[str, list[ipaddress.IPv4Address | ipaddress.IPv6Address]]:
    parsed = urlsplit(url.strip())
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not host or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("model base_url must be https and must not include credentials")
    blocked = {"localhost", "metadata.google.internal", "0.0.0.0", "::1"}
    if host.lower() in blocked or host.startswith("127.") or host.startswith("0."):
        raise ValueError("model base_url must not target a local or metadata address")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        if resolve is None:
            try:
                infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
            except socket.gaierror as exc:
                raise ValueError("model base_url could not be resolved") from exc
            addresses = [ipaddress.ip_address(item[4][0]) for item in infos]
        else:
            addresses = [ipaddress.ip_address(item) for item in resolve(host)]
    if not addresses or any(not ip.is_global for ip in addresses):
        raise ValueError("model base_url must not target a private or local address")
    return url.strip(), addresses


def validate_model_base_url(url: str, resolve: Callable[[str], list[str]] | None = None) -> str:
    checked, _addresses = _checked_base_url(url, resolve)
    return checked


def models_endpoint(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if urlsplit(base).path.rstrip("/").endswith("/models"):
        return base
    return base + "/models"


def parse_model_list(payload: Any, limit: int = 500) -> tuple[list[str], bool]:
    if isinstance(payload, dict):
        data = payload.get("data", payload.get("models"))
    elif isinstance(payload, list):
        data = payload
    else:
        raise ValueError("model list response was not understood")
    if not isinstance(data, list):
        raise ValueError("model list response was not understood")
    names: list[str] = []
    seen: set[str] = set()
    truncated = False
    for item in data:
        if len(names) >= limit:
            truncated = True
            break
        if isinstance(item, str):
            model = item.strip()
        elif isinstance(item, dict):
            model = str(item.get("id") or item.get("name") or "").strip()
        else:
            continue
        if not model or model in seen or len(model) > 120 or any(char in model for char in "\r\n"):
            continue
        seen.add(model)
        names.append(model)
    names.sort()
    return names, truncated


def _fetch_model_list(url: str, secret: str, addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address]) -> tuple[int, bytes]:
    """GET the model list from an address already accepted by the base URL check. Do not follow redirects."""
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    port = parsed.port or 443
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    context = ssl.create_default_context()
    sock = socket.create_connection((str(addresses[0]), port), timeout=12)
    try:
        secure = context.wrap_socket(sock, server_hostname=host)
    except Exception:
        sock.close()
        raise
    connection = http.client.HTTPSConnection(host, port, timeout=12, context=context)
    connection.sock = secure
    try:
        connection.request("GET", path, headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"})
        response = connection.getresponse()
        return response.status, response.read(1_000_001)
    finally:
        connection.close()


def list_remote_models(base_url: str, secret: Any, resolve: Callable[[str], list[str]] | None = None, fetch: Callable[[str, str, list[Any]], tuple[int, bytes]] | None = None) -> dict[str, Any]:
    """Ask one endpoint which model names it advertises. This does not store the secret."""
    checked, addresses = _checked_base_url(str(base_url), resolve)
    _check_secret(secret)
    url = models_endpoint(checked)
    try:
        status, body = (fetch or _fetch_model_list)(url, secret, addresses)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("model list could not be reached") from exc
    if len(body) > 1_000_000:
        raise ValueError("model list response is too large")
    if status in {301, 302, 303, 307, 308}:
        raise ValueError("model list must not redirect")
    if status in {401, 403}:
        raise ValueError("model list was rejected")
    if status != 200:
        raise ValueError(f"model list request failed with status {status}")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("model list response was not understood") from exc
    names, truncated = parse_model_list(payload)
    return {"models": names, "truncated": truncated}


def _simple_toml(text: str) -> dict[str, Any]:
    """Read the flat assignments and dotted tables used by the service config."""
    data: dict[str, Any] = {}
    current = data
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            current = data
            for part in line[1:-1].split("."):
                current = current.setdefault(part, {})
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        current[key.strip()] = _toml_value(value.strip())
    return data


def _toml_value(value: str) -> Any:
    if value in {"true", "false"}:
        return value == "true"
    if value.startswith('"') and value.endswith('"'):
        return json.loads(value)
    return value


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


def sync_provider_config(codex_home: Path, provider: dict[str, Any]) -> None:
    """Write the provider definition without its secret. Existing unrelated settings stay."""
    config_key = provider["config_key"]
    if not CONFIG_KEY.fullmatch(config_key) or not ENV_KEY.fullmatch(provider["env_key"]):
        raise ValueError("model provider config key is invalid")
    codex_home.mkdir(parents=True, exist_ok=True)
    path = codex_home / "config.toml"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    block = "\n".join((
        f"[model_providers.{config_key}]",
        f"name = {_toml_string(provider['display_name'])}",
        f"base_url = {_toml_string(provider['base_url'])}",
        f"env_key = {_toml_string(provider['env_key'])}",
        "requires_openai_auth = false",
        'wire_api = "responses"',
        "",
    ))
    text = _replace_table(text, f"model_providers.{config_key}", block)
    if not re.search(r"(?m)^model_provider\s*=", text):
        text = f"model_provider = {_toml_string(config_key)}\n" + text
    if not re.search(r"(?m)^model\s*=", text):
        text = f"model = {_toml_string(provider['model'])}\n" + text
    path.write_text(text, encoding="utf-8")


def remove_provider_config(codex_home: Path, config_key: str) -> None:
    if not CONFIG_KEY.fullmatch(config_key):
        raise ValueError("model provider config key is invalid")
    path = codex_home / "config.toml"
    if not path.exists():
        return
    path.write_text(_replace_table(path.read_text(encoding="utf-8"), f"model_providers.{config_key}", ""), encoding="utf-8")


def _replace_table(text: str, table: str, block: str) -> str:
    lines = text.splitlines()
    start = end = None
    header = f"[{table}]"
    for index, line in enumerate(lines):
        stripped = line.strip()
        if start is None and stripped == header:
            start = index
            continue
        if start is not None and stripped.startswith("[") and stripped.endswith("]"):
            end = index
            break
    if start is None:
        suffix = text
        if suffix and not suffix.endswith("\n"):
            suffix += "\n"
        return suffix + ("\n" if suffix else "") + block
    end = len(lines) if end is None else end
    kept = lines[:start] + lines[end:]
    merged = "\n".join(kept).strip()
    return (merged + "\n\n" if merged else "") + block


def public_provider(provider: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": provider["id"],
        "display_name": provider["display_name"],
        "base_url": provider["base_url"],
        "model": provider["model"],
        "configured": True,
    }


def _config_key(display_name: str, used: set[str]) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", display_name).strip("-").lower()[:32] or "provider"
    candidate = slug
    number = 2
    while candidate in used:
        candidate = f"{slug}-{number}"
        number += 1
    return candidate


def save_user_provider(registry: Registry, store: "SecretStore", user_id: str, body: dict[str, Any], provider_id: str | None = None, resolve: Callable[[str], list[str]] | None = None) -> dict[str, Any]:
    display_name = str(body.get("display_name", "")).strip()
    model = str(body.get("model", "")).strip()
    base_url = validate_model_base_url(str(body.get("base_url", "")), resolve)
    if not display_name or len(display_name) > 80:
        raise ValueError("display_name must contain 1 to 80 characters")
    if not model or len(model) > 120 or any(char in model for char in "\r\n"):
        raise ValueError("model name must contain 1 to 120 characters")
    secret = body.get("secret")
    existing = registry.get_model_provider(user_id, provider_id) if provider_id else None
    if provider_id and not existing:
        raise ValueError("model provider not found")
    if existing:
        secret_ref = existing["secret_ref"]
        env_key = existing["env_key"]
        config_key = existing["config_key"]
        if secret is not None:
            _check_secret(secret)
            store.put(user_id, secret_ref, secret)
    else:
        _check_secret(secret)
        provider_id = str(uuid.uuid4())
        secret_ref = str(uuid.uuid4())
        used = {row["config_key"] for row in registry.list_model_providers(user_id)}
        config_key = _config_key(display_name, used)
        env_key = "AICENTER_MODEL_" + provider_id.replace("-", "")[:12].upper()
        store.put(user_id, secret_ref, secret)
    saved = registry.save_model_provider(user_id, provider_id, display_name, base_url, model, config_key, env_key, secret_ref)
    sync_provider_config(store.root / "users" / user_id / "codex-home", saved)
    return public_provider(saved)


def save_selected_models(registry: Registry, store: "SecretStore", user_id: str, body: dict[str, Any], resolve: Callable[[str], list[str]] | None = None) -> dict[str, Any]:
    """Store the models the user checked. The same address and secret are copied onto each new row."""
    base_url = validate_model_base_url(str(body.get("base_url", "")), resolve)
    _check_secret(body.get("secret"))
    selected = body.get("models")
    if not isinstance(selected, list) or not selected:
        raise ValueError("select at least one model")
    if len(selected) > 100:
        raise ValueError("select at most 100 models at a time")
    remark = str(body.get("display_name", "")).strip()
    if len(remark) > 80:
        raise ValueError("display_name must contain 1 to 80 characters")
    chosen: list[str] = []
    for item in selected:
        model = str(item).strip()
        if not model or model in chosen:
            continue
        if len(model) > 120 or any(char in model for char in "\r\n"):
            raise ValueError("model name must contain 1 to 120 characters")
        chosen.append(model)
    if not chosen:
        raise ValueError("select at least one model")
    existing = {(row["base_url"], row["model"]) for row in registry.list_model_providers(user_id)}
    added: list[dict[str, Any]] = []
    skipped: list[str] = []
    for model in chosen:
        if (base_url, model) in existing:
            skipped.append(model)
            continue
        added.append(save_user_provider(registry, store, user_id, {
            "display_name": remark or model,
            "base_url": base_url,
            "model": model,
            "secret": body.get("secret"),
        }, resolve=resolve))
        existing.add((base_url, model))
    if not added and not skipped:
        raise ValueError("select at least one model")
    return {"added": added, "skipped": skipped}


def delete_user_provider(registry: Registry, store: "SecretStore", user_id: str, provider_id: str) -> dict[str, Any]:
    removed = registry.delete_model_provider(user_id, provider_id)
    if not removed:
        raise ValueError("model provider not found")
    store.delete(user_id, removed["secret_ref"])
    remove_provider_config(store.root / "users" / user_id / "codex-home", removed["config_key"])
    return public_provider(removed)


def _check_secret(secret: Any) -> None:
    if not isinstance(secret, str) or not (8 <= len(secret) <= 4096):
        raise ValueError("secret must contain 8 to 4096 characters")


def save_user_tiers(registry: Registry, user_id: str, body: dict[str, Any]) -> dict[str, Any]:
    incoming = body.get("tiers")
    if not isinstance(incoming, dict):
        raise ValueError("tiers must be an object")
    tiers: dict[str, dict[str, str | None]] = {}
    for tier in TIERS:
        choice = incoming.get(tier)
        if not isinstance(choice, dict) or not choice.get("primary_provider_id"):
            raise ValueError(f"{tier} requires a primary_provider_id")
        primary = str(choice["primary_provider_id"])
        fallback = choice.get("fallback_provider_id")
        fallback_id = str(fallback) if fallback else None
        if not registry.get_model_provider(user_id, primary) or (fallback_id and not registry.get_model_provider(user_id, fallback_id)):
            raise ValueError("model provider not found")
        tiers[tier] = {"primary_provider_id": primary, "fallback_provider_id": fallback_id}
    return registry.set_user_tiers(user_id, tiers)


def model_process_env(registry: Registry, store: "SecretStore", user_id: str) -> dict[str, str]:
    env: dict[str, str] = {}
    home = store.root / "users" / user_id / "codex-home"
    for provider in registry.list_model_providers(user_id):
        sync_provider_config(home, provider)
        env[provider["env_key"]] = store.read(user_id, provider["secret_ref"])
    return env


def read_env_file(path: Path) -> dict[str, str]:
    """Read a service env file into a local mapping. Does not touch the process environment."""
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key and key.isidentifier():
            values[key] = value.strip().strip("'\"")
    return values


def migrate_service_model(registry: Registry, store: "SecretStore", root: Path, env_file: Path | None = None) -> bool:
    """Copy the single-user service model into the initial admin once. Never logs the secret."""
    users = registry.list_users()
    admins = [user for user in users if user.get("role") == "admin"]
    if not admins:
        return False
    owner = min(admins, key=lambda user: user.get("created_at") or 0)
    if registry.list_model_providers(owner["id"]):
        return True
    config_path = root / "codex" / "default" / "config.toml"
    if not config_path.is_file():
        return False
    data = _simple_toml(config_path.read_text(encoding="utf-8"))
    config_key = str(data.get("model_provider") or "")
    provider = (data.get("model_providers") or {}).get(config_key) or {}
    model = str(data.get("model") or "")
    base_url = str(provider.get("base_url") or "")
    env_key = str(provider.get("env_key") or "")
    file_values = read_env_file(env_file) if env_file else {}
    secret = file_values.get(env_key) or os.environ.get(env_key, "")
    if not CONFIG_KEY.fullmatch(config_key) or not ENV_KEY.fullmatch(env_key) or not model or not secret:
        return False
    try:
        validate_model_base_url(base_url)
    except ValueError:
        return False
    provider_id = str(uuid.uuid4())
    secret_ref = str(uuid.uuid4())
    store.put(owner["id"], secret_ref, secret)
    saved = registry.save_model_provider(
        owner["id"], provider_id, str(provider.get("name") or config_key), base_url, model, config_key, env_key, secret_ref,
    )
    registry.set_user_tiers(owner["id"], {tier: {"primary_provider_id": provider_id, "fallback_provider_id": None} for tier in TIERS})
    sync_provider_config(store.root / "users" / owner["id"] / "codex-home", saved)
    registry.audit("user", owner["id"], "model_migrated", {"config_key": config_key, "model": model})
    return True


class SecretStore:
    def __init__(self, root: Path, key_path: Path):
        self.root = root
        self._key = self._load_key(key_path)

    @staticmethod
    def _load_key(path: Path) -> bytes:
        if path.is_file():
            data = path.read_bytes()
            if len(data) != 32:
                raise ValueError("model master key must be 32 bytes")
            return data
        path.parent.mkdir(parents=True, exist_ok=True)
        data = secrets.token_bytes(32)
        path.write_bytes(data)
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return data

    def put(self, user_id: str, secret_ref: str, plaintext: str) -> None:
        if not SECRET_REF.fullmatch(secret_ref):
            raise ValueError("invalid secret ref")
        directory = self.root / "users" / user_id / "secrets"
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        nonce = secrets.token_bytes(12)
        blob = nonce + AESGCM(self._key).encrypt(nonce, plaintext.encode(), user_id.encode())
        path = directory / f"{secret_ref}.enc"
        path.write_bytes(blob)
        try:
            path.chmod(0o600)
        except OSError:
            pass

    def delete(self, user_id: str, secret_ref: str) -> None:
        if not SECRET_REF.fullmatch(secret_ref):
            raise ValueError("invalid secret ref")
        path = self.root / "users" / user_id / "secrets" / f"{secret_ref}.enc"
        if path.exists():
            path.unlink()

    def read(self, user_id: str, secret_ref: str) -> str:
        if not SECRET_REF.fullmatch(secret_ref):
            raise ValueError("invalid secret ref")
        path = self.root / "users" / user_id / "secrets" / f"{secret_ref}.enc"
        blob = path.read_bytes()
        return AESGCM(self._key).decrypt(blob[:12], blob[12:], user_id.encode()).decode()
