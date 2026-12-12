---
name: codex-environment
description: Use in Codex for approval-sensitive shell commands, sandbox-related IPC hangs, or native subagent model selection.
---

# Codex Environment

## Shell approvals

- Workspace write access does not imply write access to `.git` or permission to use sockets.
- Run each approval-sensitive operation in its own shell call (e.g. run `git add` and `git commit` separately), even when an existing approval prefix covers it. Commands permitted inside the sandbox can be grouped.
- Retry sandbox-blocked operations individually through the approval flow.
- If approval-sensitive steps must share one shell call, request approval for the entire call and explain why they must run together and what the call affects.

## Socket and IPC hangs

- Bound event-loop and subprocess checks with a timeout and clean up child processes.
- Reproduce the failing socket operation with the same descriptor setup: in the sandbox, a Unix `socketpair()` may succeed while `send()` returns `EPERM` and stalls event-loop wakeups, and loopback TCP/UDP may be blocked.
- When evidence points to the sandbox, rerun the same bounded check outside it through the approval flow and compare results.

## Native subagent models

Unless the user specifies otherwise, use `list_agent_models` to pick the latest available model in the preferred family and set `model` and `reasoning_effort` together when overriding `spawn_agent` defaults. Fall back to session defaults if the preferred settings are unavailable.

| Task | Model | Reasoning effort |
| --- | --- | --- |
| General work | Astra | `high` |
| Simple, low-risk lookups, formatting, or mechanical edits | Luna, then Sol | `high` |
