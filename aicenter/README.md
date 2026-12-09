# AICenter

AICenter is an outer control plane for the Codex App Server.  It does not
patch Codex core: the runtime adapter uses the public JSON-RPC handshake and
`thread/start`, `thread/resume`, `turn/start`, `turn/steer`, `thread/read`, and
`thread/fork` methods.

The Gateway launches the `codex app-server` executable as a child process and
connects over a loopback WebSocket JSON-RPC channel. This is the Codex App
Server protocol, not a separate `codex-server` HTTP service.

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
- `GET /api/v1/automations`, `POST /api/v1/automations`: A0 schedule definitions.
- `GET /api/v1/automations/{id}`, `POST /api/v1/automations/{id}/run|enabled|archive`: inspect, trigger once, enable/disable, or logically archive an Automation.
- `GET /api/v1/automation-runs/{id}`: inspect a persisted run.
- `GET /api/v1/requests`, `POST /api/v1/requests/{id}/response`: native approval
  and input requests. The list includes resolution status but omits answer
  contents. Native command requests with a workspace-bound cwd may be manually
  accepted once when Codex offers `accept`. This may execute outside the
  sandbox; the card explains that scope. No session or persistent approval
  rule is submitted. Native cancel-only prompts receive `cancel` on rejection.
- `POST /api/v1/remote/operations` and `/approve`: registered-host operations.
- `POST /api/v1/threads/{id}/children`, `/cancel`: P5 parent/child lifecycle.
- `POST /api/v1/threads/{id}/interrupt`: stop only this chat's current turn,
  optionally bound to `expected_turn_id` and `command_id`. Queued Commands are
  cancelled atomically before native submission; commands already being sent
  persist a stop request and interrupt when their native turn ID becomes known.
  An interrupt acknowledgement does not mean execution has stopped; the native
  terminal event confirms that outcome.
- `GET /api/v1/events/ws`: event stream carrying `streamEpoch` and `eventSeq`.

The composer shows a dashed stop control while a chat is submitting, queued, or
running. Clicking it interrupts that chat's current turn; the next input can
still be queued separately with Enter.

The browser at `/` is the online desktop/mobile surface. Local mode belongs to
`desktop/` and never uploads local history. Projects group chats in the sidebar;
their chats share a workspace while keeping separate Codex threads. A new chat
is a browser-only draft until its first message. The first command supplies a
default chat title and freezes its profile. Enter sends; Shift+Enter inserts a
newline. Refresh and chat switching read the native item history before replay.
While a message is queued or running, the send arrow becomes a dashed circle
with a stop square. Clicking stops that task; the button waits for native
completion before returning to send mode. Enter can still queue the next input.
Native `commandExecution` items expose `aggregatedOutput` on the pinned Codex
version, so the web card shows that combined output rather than inventing
separate stdout and stderr streams.

Completed Markdown supports tables, code, raster images, and LaTeX math through
locally served KaTeX assets. Generated HTML and image files in a chat workspace
have inline previews; HTML runs in a sandboxed iframe with network connections
disabled. Project and chat menus provide rename, pin, archive, move, and branch
actions. Project removal keeps its chats and moves them to the standalone list.
Permanent chat or project-workspace deletion requires explicit confirmation and
cannot be undone.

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

Chats store an `approval_mode` (`ask`, `approve`, or `full`) per thread as soon
as the composer selection changes; it applies to the next turn. New browser
chats default to `approve`, while existing threads keep their saved mode.
`ask` uses the user reviewer, `approve` uses Codex `auto_review`, and `full`
disables command approval prompts while retaining the selected profile's
workspace boundary. Interactive chats enable
the Codex managed proxy in `limited` mode, which permits HTTP GET, HEAD, and
OPTIONS methods. Automation runs use the user reviewer by default and may pause
for approval at a new destination. A user can approve the specific pending
request once from the chat or Automation run; Automations do not currently
expose an auto-review approval mode.

The current Gateway does not implement user login. Keep it bound to loopback
and use an authenticated SSH tunnel or an authenticated reverse proxy for
remote access. Browser writes and WebSocket subscriptions require a matching
`Origin`; CLI requests without an `Origin` remain available on the trusted
loopback endpoint.

## Automation A0

The scheduler uses `croniter==6.0.0` and the Python standard library timezone
database. It accepts five-field cron expressions and IANA timezones. A schedule
is persisted before dispatch, with a unique `(automation_id, version,
trigger_key)` key. Prompt runs use a dedicated thread and the Automation's
`workspaces/automation/<automation_id>/{work,env}` paths; script runs are
limited to the registered deterministic `record_time` script. The scheduler
holds a data-root lock, skips overlapping runs, and recovers only safe accepted
runs after restart. Automation deletion is logical archive in A0; work and
environment directories are retained until a separately verified process
cleanup feature exists.

## Signed Events And GitHub Pipeline

Set `automation-webhooks.json` and `automation-connectors.json` in the service
data root from the example files and keep both owner-only (`chmod 600`). Never
place live tokens in the checkout or Automation workspace. A custom webhook
uses `X-AICenter-Delivery`, `X-AICenter-Timestamp`, and
`X-AICenter-Signature: sha256=<HMAC-SHA256(timestamp.delivery.body)>`; the
timestamp must be within five minutes. GitHub uses `X-Hub-Signature-256`,
`X-GitHub-Delivery`, and `X-GitHub-Event` with its standard raw-body signature.
Delivery IDs are persisted before matching event Automations; a repeated
delivery returns its prior run IDs. Event filters use JMESPath.

GitHub Automations freeze a repository, credential reference, and allowed
operation list. Prompt output actions require one JSON object; connector writes
are recorded before sending and uncertain results are never retried. A
development action pushes a dedicated branch before opening a PR. Trusted Git
metadata lives outside model-readable workspaces; Git hooks and inherited
global/system config are disabled. A review action records approval for the
current head commit. The `merge_guard` script checks that independent review,
required checks, protected base branch, and unchanged head commit all match
before issuing a commit-bound merge request. This pipeline requires separate
server-side development, review, and merge credentials to run against a live
repository. The current Gateway remains loopback-only; a public webhook entry
requires an authenticated, rate-limited reverse proxy.
