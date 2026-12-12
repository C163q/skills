---
name: dsh-environment
description: Use in DeepSeek Harness (DSH) for approval-sensitive shell commands, temporary files shared across tool calls, or sandbox-related IPC failures.
---

# DSH Environment

## Shell approvals

- Run each approval-sensitive operation in its own shell call (e.g. run `git add` and `git commit` separately), even when an existing approval prefix covers it. Commands permitted inside the sandbox can be grouped.
- Retry sandbox-blocked operations individually through the approval flow.
- If approval-sensitive steps must share one shell call, request approval for the entire call and explain why they must run together and what the call affects.

## Temporary files and IPC

In DSH's Linux bwrap `workspace-write` sandbox, each shell call gets a fresh `/tmp`, even while previous background commands are still running.

- **Single-call scratch files**: create and consume them in the same shell call.
- **Cross-call artifacts**: use a unique temporary directory inside the workspace (e.g. `mktemp -d "$PWD/.dsh-tmp.XXXXXXXX"`), retain its actual path across calls, and clean it up afterward. Keep approval-sensitive operations separate.
- **IPC failures and hangs**: check whether Unix sockets, PID files, or readiness markers live under a private `/tmp`. Use a shared workspace path for cross-call IPC and bound diagnostic checks with a timeout.
