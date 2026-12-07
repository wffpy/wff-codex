# AICenter

AICenter is an outer control plane for the Codex App Server.  It does not
patch Codex core: the runtime adapter uses the public JSON-RPC handshake and
`thread/start`, `thread/resume`, `turn/start`, `turn/steer`, `thread/read`, and
`thread/fork` methods.

## Run locally

```sh
python3 -m aicenter --root /srv/aicenter --host 0.0.0.0 --port 8787
```

`AICENTER_CODEX_BIN` selects the Codex executable.  The service creates
`registry.db`, `codex/default/`, and one workspace per AICenter thread below
the selected root.  `remote-hosts.json` is optional and should be readable only
by the service account.

## HTTP API

- `POST /api/v1/commands`: frozen command submission with idempotency by `id`.
- `POST /api/v1/commands/{id}/disposition`: `reconcile`, `link`, or `abandon`
  for an `unknown` command.
- `GET /api/v1/threads`: thread projection and registry cursor.
- `GET /api/v1/threads/{id}`: the thread's Command history, native history,
  and replay events for restoring the browser after switching or refreshing.
- `GET /api/v1/projects`, `POST /api/v1/projects`: project grouping for chats.
- `GET /api/v1/requests`, `POST /api/v1/requests/{id}/resolve`: native approval
  and input requests.
- `POST /api/v1/remote/operations` and `/approve`: registered-host operations.
- `POST /api/v1/threads/{id}/children`, `/cancel`: P5 parent/child lifecycle.
- `GET /api/v1/events/ws`: event stream carrying `streamEpoch` and `eventSeq`.

The browser at `/` is the online desktop/mobile surface.  Its mode selector
keeps online/local state separate; local mode is intentionally an extension
point for the host desktop app and never uploads local history.
Projects group chats in the sidebar; every chat keeps its own workspace and
Codex thread. The first command supplies a default chat title. Enter sends;
Shift+Enter inserts a newline.

## Trusted Remote MCP

Run `python3 -m aicenter.remote_mcp` as a stdio MCP server from the trusted
runtime. It exposes only the fixed registered-host catalog. Observation tools
run automatically; change tools return an `operationId` in
`pending_approval` and can execute only after the Gateway approves that exact
operation record. The MCP process reads `remote-hosts.json` and never places
credentials in a workspace or command environment.

## Profiles

`code` maps to workspace-write and on-request approvals; `survey` maps to
read-only and no approvals; `ops` enables registered remote operations.  The
client cannot override these fields.
