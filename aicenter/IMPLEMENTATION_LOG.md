# AICenter Implementation Log

## 2026-12-09: attach screenshots to web chat input

- Added image selection, clipboard paste, and drag-and-drop to the web composer,
  with removable previews and support for PNG, JPEG, and WebP attachments.
- The Gateway validates image signatures and size/count limits, stores uploads
  under the chat workspace, and persists attachment metadata with each Command.
- Codex app-server turns now receive workspace-backed `localImage` inputs; image
  references remain visible in queued messages and after chat reload.

## 2026-12-09: resolve relative Markdown images inside chat workspaces

- Markdown image paths such as `![plot](cosine_plot.png)` now resolve through
  the selected chat's workspace asset endpoint instead of the web server root.
- Keep remote HTTP(S) and allowed raster data images working; normalize local
  path segments and reject paths that escape the workspace.
- Confirmed the reported PNG exists in its chat workspace and the asset endpoint
  returns it successfully; the previous root-relative request returned 404.

## 2026-12-09: match Codex pinned and unread chat indicators in Mac app

- Added a dedicated `Pinned` section at the top of the Mac app sidebar. Pinned
  chats are removed from their Project or standalone Chat section to prevent
  duplicate rows; they remain assigned to their original Project.
- Moved the unread indicator to the trailing edge of each chat row and made
  unread chat titles semibold, matching Codex's sidebar treatment.
- Applied the same behavior to the web sidebar after confirming the reported
  screenshots came from the web app: pinned chats now have a global section,
  and unread rows show a trailing blue dot in addition to semibold text.

## 2026-12-09: recognize bare bracket-delimited LaTeX blocks

- Markdown rendering now normalizes standalone square-bracket blocks that
  contain LaTeX commands such as `\\sum_` or `\\frac{}` into display math
  blocks before KaTeX runs. The block is kept in one HTML text node so the
  Markdown hard-break renderer does not split the math delimiters. Ordinary
  Markdown reference/link brackets are left unchanged.

## 2026-12-09: rich output and project/chat actions

- AICenter runs a `codex app-server` child process and connects to it over a
  loopback WebSocket JSON-RPC channel; it does not use a separate
  `codex-server` HTTP service.
- Markdown replies now render raster images and LaTeX via locally served
  KaTeX assets. Generated HTML and image files inside a chat workspace can be
  previewed inline; HTML runs in a sandboxed iframe with network connections
  disabled.
- Added project and chat context menus for rename, pin, unread state, project
  moves, branch chat, archive/unarchive, and link copy. Removing a project
  keeps chats as standalone chats; the separate permanent-delete action removes
  the project workspace and chats.
- Permanent chat deletion removes its native thread, AICenter history, and
  standalone managed workspace. Deleting one chat in a project preserves the
  shared project files. Running and Automation chats cannot be permanently
  deleted from these menus.
- Added regression coverage for generated-file preview validation and
  permanent chat/project workspace deletion. All 43 AICenter tests pass.

## 2026-12-08: simplify composer permission controls

- Replaced the Chinese inline permission explanations with compact English
  `Profile` and approval selectors. The selected Profile exposes its scope in
  an English tooltip; approval choices expose their behavior the same way.
- Kept Full access confirmation and clarified that it applies to future turns
  and retains the current chat workspace boundary.

## 2026-12-08: per-chat approval modes and network approval UI

- Added persistent `approval_mode` fields to threads and commands, with a
  migration defaulting existing rows to `ask`. Commands freeze the selected
  mode, and `thread/start`, `thread/resume`, and `turn/start` receive its
  server-owned approval policy and reviewer.
- Added an immediate per-thread approval-mode endpoint so composer selections
  survive refresh and chat switching. Existing in-flight turns keep their
  original mode; the saved selection applies on the next turn. New browser
  chats default to `approve` to avoid routine user prompts.
- Added composer choices for Ask for approval, Approve for me, and Full access
  within the existing workspace boundary. Full access asks for confirmation.
- Network approval cards show the requested host and can submit only the
  one-time `accept` decision in Ask mode; session and persistent decisions are
  not exposed.
- Added regression coverage for mode allowlisting, persistence, resume policy,
  one-time network approval response shaping, and limited network configuration
  for interactive and Automation workspaces. All 40 AICenter tests pass.
- Interactive chats and Automation workspaces enable the managed proxy in
  `limited` mode: GET, HEAD, and OPTIONS are allowed. A server smoke test
  confirmed that Ask mode pauses on a network command and a single acceptance
  allows the requested GET without saving a persistent rule. Automation runs
  use Ask by default, pause for approval at an unapproved destination, and do
  not currently expose auto-review mode.

## 2026-12-08: stop the current chat task

- The composer shows a dashed circle and stop square while submitting, queued,
  or running. Stop intent during the HTTP submission is applied once the
  Command is accepted. Completed/idle tasks return to the send arrow.
- Added a thread-specific interrupt endpoint with optional turn/Command identity
  checks. Native execution uses `turn/interrupt`; confirmation comes from the
  native terminal notification. Queued Command cancellation and dispatch claim
  share atomic Registry transitions to avoid sending a cancelled input.
- Native active turn identity is included when opening a running chat, so stop
  remains available after refresh and chat switching.
- Regression coverage verifies queued cancellation wins the dispatch claim,
  running interruption is bound to its expected native turn, and a stale turn
  id cannot interrupt a newer turn.
- End-to-end staging verification started two isolated 300-second `sleep`
  turns, clicked the dashed stop control, observed “本轮任务已停止”, and
  confirmed both native history records ended with status `interrupted`.

## 2026-12-08: manual approval options

- Ordinary native command prompts now expose one-time manual acceptance when
  Codex offers `accept`, cwd is within the thread workspace, and no additional
  permission/network expansion is requested. The UI explains possible execution
  outside the sandbox and never submits session or persistent approval rules.
- Rejection follows native available decisions, including cancel-only prompts.
- Replayed requests reuse their runtime/native request identity; native resolved
  notifications update pending records and refresh browser request lists.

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

## A0: Automation schedules

- Added `automation.py` with five-field cron and IANA timezone validation,
  UTC-minute scheduling, a data-root scheduler lock, persisted trigger keys,
  overlap skipping, safe restart recovery, and a deterministic `record_time`
  script.
- Added Registry tables for immutable Automation definitions and run records.
  Prompt runs receive dedicated thread and Command ids and use
  `workspaces/automation/<automation_id>/{work,env}`; normal web Commands cannot
  append to an Automation thread.
- Added Gateway endpoints for definitions, run-now, enable/disable, logical
  archive, and run inspection. A0 deliberately does not physically delete
  shared workspaces, accept webhooks, or claim cross-process scheduling leases.
- Local verification: 27 Python tests pass with `croniter==6.0.0`; the browser
  JavaScript check and whitespace check pass.

## A1-A3: events and GitHub pipeline

- A1: Added owner-only webhook source configuration, raw-body HMAC validation,
  bounded payloads and replay window, JMESPath event filters, and delivery/run
  deduplication. A signed staging delivery was accepted once, repeated delivery
  returned the same run, and invalid signatures returned 403.
- A2: Added GitHub issue/PR webhook normalization and a scoped connector for
  comments, labels, branch pushes, PR creation, review, and merge. Each write
  persists an operation record before sending; sent/unknown writes are not
  retried. Credentials remain in the service root, outside Codex workspaces.
- A3: Prompt stages consume strict JSON output. The development stage uses
  trusted Git metadata outside the model workspace and pushes its own branch.
  Review evidence is bound to the PR head commit and reviewer credential.
  `merge_guard` checks independent review, current head, required checks,
  protected base branch, and unknown runs before merging.
- Local verification covers 34 Python tests, simulated connector responses and a
  temporary local Git remote. Live GitHub writes and a complete four-stage
  run await a target repository, webhook configuration, and distinct scoped
  credentials. Jira, Bitbucket, and Azure DevOps adapters are still pending.

## 2026-12-09: Multi-user U0/U1 foundation

- Added local user and session records, password hashing, bearer/Cookie login,
  logout, and server-side CLI commands to create/list/disable accounts. The
  first created account can claim existing unowned single-user records.
- Gateway business REST and WebSocket entry points now require an active
  session; static Web assets and `/healthz` remain reachable so the browser
  can show the login dialog. Request bodies cannot choose `user_id`.
- Added owner columns to threads, commands, projects, and Automations, and
  owner-filtered thread/project list queries. Model routing remains the current
  server configuration for this first Web verification phase; Mac is not yet
  migrated to the new login/session protocol.
- Verification: Python compilation, browser JavaScript syntax check, CLI
  creation of an admin and ordinary user, and unauthenticated WebSocket
  rejection passed. Full owner filtering of every legacy route and per-user
  App Server process isolation remain U1/U2 work.
- Server staging created `admin` and `regular` accounts. Direct REST smoke
  reached the new code after restarting the Gateway: unauthenticated business
  access returned 401, admin saw the 14 claimed legacy chats, and regular saw
  zero chats. Fixed the public static page path so unauthenticated browsers
  receive the login form instead of a JSON 401 response; browser login at
  `18787` now reaches the authenticated Web shell. Mac remains unchanged until
  the Web session contract is stable.
- Follow-up owner review: per-user Runtime instances now lazy-start from
  `user_id`, use `users/<user_id>/codex-home`, and route native events/turns to
  the matching user process. Gateway thread/project/automation detail and
  mutation paths received additional owner checks; Automation definitions now
  carry owner identity. Swift `GatewayClient` exposes the same login endpoint,
  but Mac UI/session persistence is not yet migrated.
- U1/U2 Web smoke on 18787 after the owner/runtime deployment: `admin` sees 14
  claimed legacy chats, `regular` sees 0, regular access to an admin thread
  returns 404, and regular Automation list is empty. Local Python compile,
  Swift build, and Gateway/Mac gateway regression tests pass.
- Remaining plan gaps: full owner checks for every legacy route and event,
  AutomationDir/RemoteHost allowlist storage and execution, quota enforcement,
  per-user runtime idle/unknown lifecycle, filesystem sandbox enforcement,
  user-secret storage/migration, and Mac login UI/keychain persistence. These
  are not counted as complete by the Web smoke.

## 2026-12-09: Web and Mac composer Add tools

- Removed the obsolete Attach 如流 item. Added Files and folders, persistent
  per-chat Goal, Plan mode, Record a skill, Sketch, and Documents/PDF/
  Spreadsheets task modes to both the Web and Mac composers.
- Added bounded file attachment decoding and workspace persistence. Image
  attachments continue through the native local-image input; other files are
  referenced from the chat workspace for the model to inspect.
- Goal operations use the Codex app-server `thread/goal/get`, `set`, and `clear`
  requests. Plan mode is stored on the AICenter chat and sent as the native
  `collaborationMode: plan` setting on turns. Skill recording writes a validated
  `.agents/skills/<name>/SKILL.md` file into that chat's workspace.
- Sketch creates an image attachment. Documents, PDF, and Spreadsheets modes
  add scoped instructions to the next request and retain the normal workspace
  file output path.
- Matched the Web composer frame, input height, and round action buttons to the
  Mac composer. The Web Add menu disables Goal and Record a skill until a chat
  is selected and refreshes Plan mode from the selected chat.
- Verification: `swift build` and release packaging passed; the app bundle's
  ad-hoc signature and plist validated. Local `python3 -m compileall`, local
  `node --check`, remote source/runtime `compileall`, and `git diff --check`
  passed. The remote host has no Node.js binary.
- Deployed the Web/API source to `/home/workspace/wff-codex` and the runtime
  application tree, then restarted the Gateway on port 8787. `/healthz` reports
  `runtime: true`. The forwarded `http://127.0.0.1:18787/` showed the new menu;
  Goal and skill forms, Sketch canvas, task-mode badge/clear, and the absence of
  Attach 如流 were confirmed in the browser.
- The packaged Mac app opened against the same Gateway. Its Add menu showed all
  requested actions, and Files and folders opened the native multi-select
  picker. The picker was closed without selecting or uploading a local file;
  desktop automation timed out during that dismissal, so further native menu
  interaction was not verified. No model turn was sent for the document task
  modes.
