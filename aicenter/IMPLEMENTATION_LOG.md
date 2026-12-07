# AICenter Implementation Log

This control plane is implemented outside `codex-rs`; the Codex core tree has
no source changes. The protocol manifest pins revision
`3ce8141ab3590a1afb0e5845e2e1e90647f36910` and the v2 App Server handshake.

## P0: native integration and web chat

- Added `app_server.py` with loopback WebSocket transport, JSON-RPC request
  routing, `initialize`/`initialized`, native server-request capture, and
  approval response forwarding.
- Added `profiles.py` with server-owned `code`, `ops`, and `survey` policies.
  Client payloads cannot override cwd, sandbox, approval policy, reviewer, or
  model.
- Added `storage.py` for durable thread mappings, workspaces, pending requests,
  audit records, and stream events.
- Added `gateway.py` and `web/index.html` for REST, WebSocket events, history,
  approvals, and browser chat.
- Added recovery checks using `thread/resume` and effective cwd validation.

## P1: compile and run

- Commands use native `turn/start` and `turn/steer`, with workspace-write or
  read-only `sandboxPolicy` objects matching the locked schema.
- Supervisor limits concurrent turn submissions, serializes commands per thread,
  and persists native turn ids and command output/status events.
- Deployment documentation includes systemd hardening and backup boundaries.

## P2: registered remote hosts

- `remote.py` separates fixed observation operations from changes, keeps host
  configuration outside workspaces, validates paths/packages/services, records
  `operation_id`, and marks uncertain execution as `unknown`.
- `remote_mcp.py` exposes the same fixed catalog over trusted stdio MCP. Change
  tools remain `pending_approval` until the exact operation is approved.

## P3: supervisor and command accounting

- SQLite command idempotency returns the original record; conflicting frozen
  content returns HTTP 409.
- `unknown` supports only `reconcile`, `link`, or `abandon` dispositions.
- Thread and workspace mappings are persisted before native RPC submission, so
  unavailable runtimes still leave auditable business records.

## P4: multi-device state and voice

- Added `desktop.py` to keep online and local thread selections/cursors separate.
  Local history is not uploaded to the Registry.
- Added voice records and separate transcription/submission endpoints. Empty or
  failed transcription creates no command; submission freezes the final text and
  associates `related_voice_id`.
- Browser WebSocket events carry `streamEpoch` and `eventSeq`.

## P5: parent and child tasks

- Added child thread relationships, native `thread/fork` integration, result
  status tracking, and parent cancellation through `turn/interrupt` with an
  unresolved list when native termination cannot be confirmed.

## Verification

- Local: five Python unit tests pass; all AICenter Python modules compile.
- Remote: deployed to `/srv/aicenter/app`, Gateway health endpoint and browser
  root verified on `47.97.87.180`.
- Remote target does not currently contain a `codex` executable. Therefore the
  deployment smoke command correctly ends in `failed` before native RPC with
  `app-server runtime is unavailable`; its `attempts` remains zero because
  `turn/start` was never sent. A real model/tool turn, approval, and native
  history recovery require installing the pinned Codex binary and model
  credentials on that host. Existing preflight-failed commands remain terminal
  audit records; submit a new Command ID after repairing the runtime.
