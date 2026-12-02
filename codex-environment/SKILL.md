---
name: codex-environment
description: Use when working in Codex and handling sandbox-sensitive commands, diagnosing permission errors or IPC hangs, or selecting a model for an authorized native subagent.
---

# Codex Environment

Use the current session's permission profile and tool schema. Apply the relevant guidance when running shell commands or configuring an authorized native `spawn_agent` call.

## Sandbox permissions and command calls

- Check which paths are writable and which operations require approval. Workspace writes, Git metadata writes, temporary files, and socket operations can have different permissions.
- Give each approval-sensitive operation its own shell tool call, including when an existing approval prefix covers it. Check the result before running dependent commands. For example, when authorized to stage and commit `notes.md`, run `git add -- notes.md`, `git commit --only -m "docs: update notes" -- notes.md`, and `git status --short` in three calls. Commands that are all permitted inside the sandbox can be grouped.
- When the sandbox blocks a required operation, retry that operation on its own through the session's approval flow. With `exec_command`, use `sandbox_permissions: "require_escalated"` and a `justification` specific to the operation.
- If an approval-sensitive operation genuinely needs to run in a compound shell call, request approval for the entire call. Label the justification as a special case and explain why the steps must run together, what each step does, and what the call affects. Splitting remains the default for commands joined by shell operators, newlines, or a wrapper script.

## Socket and IPC hangs

Use a finite timeout for event loop and subprocess checks, and clean up child processes started by the check. Loopback TCP and UDP traffic and local IPC can be restricted. For example, a Unix `socketpair()` may open successfully while `send()` returns `EPERM` and stalls an event loop wakeup. Reproduce the socket operation and descriptor setup the failing code uses. When evidence points to the sandbox, use the session's approval flow to rerun the same bounded check outside it and compare the results.

## Native subagent model selection

Honor explicit user choices for model and reasoning effort. Check the live `spawn_agent` schema for supported settings and model IDs. Resolve any conflict between a requested override and the required fork mode before dispatching.

- With `fork_turns: "all"`, inherit the parent's model and reasoning effort by leaving both overrides unset.
- With `fork_turns: "none"`, put the objective, inputs, constraints, and expected deliverable in the task message. Set `model` and `reasoning_effort` together using the following defaults when supported. Use the session's supported defaults when the preferred settings are unavailable.

| Task | Preferred model | Reasoning effort |
| --- | --- | --- |
| General work | Latest available Sol model | `high` |
| Simple, low-risk work such as a narrow lookup, formatting, or a mechanical documentation edit | Latest available Luna model if suitable, otherwise Sol | `high` |
