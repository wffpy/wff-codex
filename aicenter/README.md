# AICenter

AICenter is an outer control plane for the Codex App Server.  It does not
patch Codex core: the runtime adapter uses the public JSON-RPC handshake and
`thread/start`, `thread/resume`, `turn/start`, `turn/steer`, `thread/read`, and
`thread/fork` methods.

## Run locally

```sh
python3 -m aicenter --root /srv/aicenter --host 127.0.0.1 --port 8787
```

`AICENTER_CODEX_BIN` selects the Codex executable.  The service creates
`registry.db` and `codex/default/` below the selected root. A project gets one
`workspaces/projects/<project_id>/` directory shared by its chats. A standalone
chat gets `workspaces/chats/<thread_id>/`. Existing chats keep their recorded
cwd. `remote-hosts.json` is optional and should be readable only by the
service account.

## HTTP API

- `POST /api/v1/commands`: frozen command submission with idempotency by `id`.
- `POST /api/v1/commands/{id}/disposition`: `reconcile`, `link`, or `abandon`
  for an `unknown` command.
- `GET /api/v1/threads`: thread projection and registry cursor.
- `GET /api/v1/threads/{id}`: thread metadata, Command history, and replay
  events. `?includeEvents=0` returns the event head without the full log.
- `GET /api/v1/threads/{id}/history?kind=items|turns`: paginated native history.
- `GET /api/v1/threads/{id}/events`: replay after a thread event cursor.
- `GET /api/v1/threads/{id}/preview?itemId=...`: a native item's validated
  preview target. The client cannot supply an arbitrary URL.
- `GET /api/v1/projects`, `POST /api/v1/projects`: project grouping for chats.
- `GET /api/v1/requests`, `POST /api/v1/requests/{id}/response`: native approval
  and input requests. The list includes resolution status but omits answer
  contents. Ordinary command requests cannot be accepted from the web UI
  because their approval may expand sandbox access; a workspace-bound managed
  `humanCommand` checkpoint can be accepted for that request only.
- `POST /api/v1/remote/operations` and `/approve`: registered-host operations.
- `POST /api/v1/threads/{id}/children`, `/cancel`: P5 parent/child lifecycle.
- `GET /api/v1/events/ws`: event stream carrying `streamEpoch` and `eventSeq`.

The browser at `/` is the online desktop/mobile surface. Local mode belongs to
`desktop/` and never uploads local history. Projects group chats in the sidebar;
their chats share a workspace while keeping separate Codex threads. A new chat
is a browser-only draft until its first message. The first command supplies a
default chat title and freezes its profile. Enter sends; Shift+Enter inserts a
newline. Refresh and chat switching read the native item history before replay.
Native `commandExecution` items expose `aggregatedOutput` on the pinned Codex
version, so the web card shows that combined output rather than inventing
separate stdout and stderr streams.

## Trusted Remote MCP

Run `python3 -m aicenter.remote_mcp` as a stdio MCP server from the trusted
runtime. It exposes only the fixed registered-host catalog. Observation tools
run automatically; change tools return an `operationId` in
`pending_approval` and can execute only after the Gateway approves that exact
operation record. The MCP process reads `remote-hosts.json` and never places
credentials in a workspace or command environment.

## Profiles

`code` permits the current workspace's writes and commands; `survey` is
read-only; `ops` adds registered remote operations. A managed native permission
profile denies other workspaces, Codex state, and unrestricted tool egress.
The client cannot override the permission configuration.

The current Gateway does not implement user login. Keep it bound to loopback
and use an authenticated SSH tunnel or an authenticated reverse proxy for
remote access. Browser writes and WebSocket subscriptions require a matching
`Origin`; CLI requests without an `Origin` remain available on the trusted
loopback endpoint.
