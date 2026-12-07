# Deployment checklist

The service is designed to sit behind a TLS reverse proxy.  Keep the App
Server WebSocket on loopback; browsers should only reach the Gateway.

1. Create a dedicated `aicenter` user and `/srv/aicenter` with mode `0700`.
2. Install the Codex binary and verify `codex app-server --listen ws://127.0.0.1:PORT` locally.
3. Copy `remote-hosts.example.json` to `/srv/aicenter/remote-hosts.json`, replace
   the placeholder host, and restrict it to mode `0600`.  SSH keys belong in the
   service user's key store, never in workspaces or command payloads.
4. Install `aicenter.service.example` as a systemd unit, then run
   `systemctl enable --now aicenter`.
5. Put an authenticated TLS reverse proxy in front of `127.0.0.1:8787` and
   proxy WebSocket upgrades for `/api/v1/events/ws`.
6. Back up `registry.db`, `codex/`, and `workspaces/` together.  They are the
   Registry, Codex session state, and task workspaces respectively.

The unit uses `ProtectSystem=strict`, `ProtectHome=true`, and a dedicated
write root.  Tighten network egress and resource limits at the host or
container layer when the target Linux App Server does not expose those limits
through its native permission profile.
