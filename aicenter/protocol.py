"""The App Server contract pinned by this AICenter build.

This manifest is intentionally explicit so an upgrade can be reviewed against
the generated schema instead of silently changing runtime assumptions.
"""

PROTOCOL = {
    "codexRevision": "3ce8141ab3590a1afb0e5845e2e1e90647f36910",
    "schema": "codex_app_server_protocol.v2",
    "handshake": ["initialize", "initialized"],
    "methods": [
        "thread/start", "thread/resume", "thread/read", "thread/turns/list",
        "thread/items/list", "thread/fork", "turn/start", "turn/steer",
        "turn/interrupt", "serverRequest/resolved",
    ],
    "serverRequests": [
        "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
        "item/tool/requestUserInput", "mcp_server/elicitation/request",
    ],
}
