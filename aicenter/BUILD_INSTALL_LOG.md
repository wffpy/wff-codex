# Build and Installation Log

Date: 2026-12-06 (Asia/Shanghai)

## Source commit and upload

- Local commit: `17f81f0 feat: add AICenter Codex control plane`.
- Local AICenter tests passed before upload.
- The server checkout was `/home/workspace/wff-codex`.
- The checkout already contained the locked Codex source at
  `3ce8141ab3590a1afb0e5845e2e1e90647f36910`.
- Only the committed `aicenter/` tree was archived into the server checkout;
  the server Git metadata and original source history were preserved.

## Server preflight

- Host: Ubuntu 22.04.5, Linux 5.15, `x86_64`.
- Memory: 7.3 GiB total, no swap.
- Disk: 40 GiB root filesystem, about 26 GiB available at preflight.
- Initially missing: `rustc`, `cargo`, `bwrap`, `pkg-config`.

## Dependencies

Installed with apt:

```text
build-essential pkg-config libssl-dev libsqlite3-dev bubblewrap
ca-certificates curl git aria2
```

Rustup was attempted with the source-required `1.99.1` toolchain. The first
command had a quoting typo (`--proto==https`); the corrected installer then
downloaded slowly and timed out while recovering a partial toolchain. The
official Rust 1.99.1 manifest was downloaded with `aria2`, and the required
`rustc`, `rust-std`, and `cargo` archives were downloaded and checked against
the manifest SHA-256 values. A standalone toolchain was assembled at
`/opt/rust-1.99.1`:

```text
rustc 1.99.1 (58cf8f9c3 2026-10-13)
cargo 1.99.1 (5f94df478 2026-08-27)
```

## Source build result

Attempted command:

```bash
cd /home/workspace/wff-codex/codex-rs
PATH=/opt/rust-1.99.1/bin:$PATH \
RUSTC=/opt/rust-1.99.1/bin/rustc \
CARGO=/opt/rust-1.99.1/bin/cargo \
/opt/rust-1.99.1/bin/cargo build --locked --release -p codex-cli --bin codex
```

The source build did not complete. Cargo reached the locked `rusty_v8`
dependency and attempted to fetch Chromium submodules. The server cannot
route to `chromium.googlesource.com`; the exact failure was:

```text
failed to fetch submodule third_party/abseil-cpp
Network is unreachable
```

An offline retry confirmed that the cached `rusty_v8` checkout is incomplete:
17 Chromium submodules are missing. No source changes were made to disable
V8 or weaken the build.

Build output is retained at `/srv/aicenter-codex-build.log`.

## Runtime installation fallback

The official GitHub release `rust-v0.174.0` was used only as a runtime
fallback because source compilation was blocked by the unavailable Chromium
host. The Linux x86_64 package was downloaded and verified with the official
`codex-package_SHA256SUMS` file:

```text
c354d08714521549f1b7f68de00c1eceab1672ef621f421e803ba056a7a51013
```

Installed files:

```text
/usr/local/lib/codex-package-v0.174.0/
/usr/local/bin/codex
/usr/local/bin/codex-code-mode-host
/usr/local/bin/codex-exec-server
```

Verification:

```text
codex-cli 0.174.0
codex app-server --help  # succeeds
```

This binary is a verified official release and is not claimed to be a local
build of the checked-out source revision.

## AICenter runtime verification

The first runtime attempt reported `invalid websocket accept`. The Gateway's
WebSocket client compared a lower-cased response header with a case-sensitive
expected string. That was fixed in `aicenter/ws.py`; SQLite read locking was
also tightened after a concurrent test exposed an intermittent interface
error. Local AICenter tests then passed five consecutive runs.

The final AICenter tree must be re-committed and re-uploaded before restarting
the remote Gateway. The current runtime package and source-build logs remain
on the server for audit.

## Final runtime fix

After installing the release package, the health check reached `runtime=true`
but a real command timed out in `thread/start`. A direct App Server diagnostic
worked. The cause was a race in Registry event sequence allocation: concurrent
native notifications could allocate the same `event_seq`, raise a SQLite
unique constraint error, and terminate the Runtime reader thread. Event
allocation and insertion are now one locked transaction, with a concurrent
20-event regression test.

The server had several diagnostic App Server processes sharing the default
Codex state directory during repeated verification. They were cleaned up by
exact command-line match, leaving one Gateway and one App Server process. A
fresh direct Supervisor and standalone HTTP Gateway test then reached
`submitted` with a native turn id. The final remote public smoke call was not
executed because the SSH command approval window expired; it is not treated as
an application result.

The App Server release can take several minutes on first startup while it
opens and migrates persistent `CODEX_HOME` databases. Runtime initialization
therefore waits up to 300 seconds; a timeout cleans up the child process and
health reports `runtime=false` instead of presenting a stale runtime.

The WebSocket transport also restores blocking mode after the 10-second
handshake timeout. Without this, an idle healthy App Server caused the reader
thread to exit exactly 10 seconds after connection, making later
`thread/start` calls appear to time out.

Final verification on 2026-12-07:

- Direct DeepSeek Responses request: HTTP 200, `deepseek-flash`, output `READY`.
- REST command: `submitted`, native turn id assigned, effective provider
  `deepseek` and model `deepseek-flash`.
- Browser page: WebSocket showed `已连接`; the rendered transcript showed
  `thread started · deepseek/deepseek-flash`, `command ... · submitted`,
  `助手: READY`, and `turn completed`.
- The first browser run exposed that the Gateway process did not inherit
  `DEEPSEEK_API_KEY`; AICenter now loads `/etc/aicenter/deepseek.env` at
  startup, while preserving an existing process environment value.

Startup no longer resumes every historical thread concurrently. Historical
threads are resumed on demand when their next command targets them; this keeps
old or corrupted sessions from blocking a fresh App Server runtime.
