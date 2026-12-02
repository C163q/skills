---
name: codex-subagent
description: Use only when the user explicitly asks to delegate work to Codex, manage an existing delegated Codex session, or invokes the codex-subagent skill.
disable-model-invocation: true
---

# Codex subagent

Use the actual Codex CLI as the subagent. An instruction such as “Use Codex to review this patch” authorizes that delegation. Keep ownership of the overall task and verify Codex's results before reporting them.

## Run from any shell-capable harness

Check `codex --version` and `codex login status`. The controller uses a signed-in Codex CLI, Python 3.8+, and a local Unix socket. It starts a private Codex App Server with a persistent thread and keeps the connection open between shell calls. The host must let that background process continue running. Use the [protocol or CLI fallback](references/protocol.md) if the host already provides a persistent transport or cannot run the controller.

Resolve `ctl` from this skill's directory and use a private directory for each delegation. Keep its path and the returned `threadId` in the parent session's state.

```sh
ctl=/absolute/path/to/codex-subagent/scripts/codex_subagent.py
state=$(mktemp -d /tmp/codex-agent.XXXXXX)
python3 "$ctl" "$state" start --cwd "$PWD" 'Review the parser changes and report findings with file paths.'
```

Give Codex the objective, relevant file paths or inputs, and the expected result. Use `--sandbox workspace-write` when editing is part of the delegated task. The default is read-only. A headless run uses `approvalPolicy: never` and retains the host's permissions. For a multiline prompt, pass `-` as the prompt and supply text on stdin.

| Action | Arguments after `python3 "$ctl" "$state"` |
| --- | --- |
| Check current status and recent progress | `status` |
| Wait for the turn returned by `start` or `send` | `wait --turn "$turn" --timeout 45` |
| List recent turns | `history --limit 5` |
| Read selected messages from one turn | `history --turn "$turn" --type agentMessage --query 'parser'` |
| Read full text of selected messages | `history --turn "$turn" --type agentMessage --full` |
| Start a follow-up in the same thread when idle | `send 'Check the edge case in the previous finding.'` |
| Add a message to the running turn | `steer "$turn" 'Focus on malformed input first.'` |
| Stop the running turn | `interrupt "$turn"` |
| Reopen the saved thread after the controller goes offline | `attach` |
| Shut down the idle controller and keep the saved thread | `close` |

Delegate only the authorized inputs and carry over the task's constraints. The local controller sends model-visible input to Codex's configured model provider. For an excerpt-only task, pass the excerpt and restrict the workspace and tools to the authorized data. A file-write policy alone does not control reads or provider traffic. If a required interactive action cannot be handled by this controller, identify the blocker for the user.

`start` and `send` return without waiting for the model to finish. Work on independent steps and call `status` at natural checkpoints. Use the latest `turn.id` for `steer` or `interrupt`. If steering races with completion, read `status` again and use `send` if the instruction still applies. After interrupting, confirm that `status` shows `interrupted` before starting a follow-up. An interruption leaves earlier file edits and other completed actions in place.

Save `turn.id` from the receipt. Once independent work is finished, run `wait` for that ID. A timeout returns `timedOut: true` and leaves the turn running. Wait again as needed. Treat only `turn.status: completed` as a normal finish and inspect terminal errors, `interrupted`, or `unknown` before deciding what to do. Retrieve the full response with `history --turn "$turn" --type agentMessage --limit 1 --full`, then check it against the requested deliverable before reporting success.

`history` pages newest first. Pass `nextCursor` back with the same scope and filters to inspect older records, even when the current filtered page is empty. `--type` is repeatable and defaults to user and agent messages for a selected turn. Previews are bounded and `--query` searches the selected text before truncation. Use `--full` for a narrow selection. The history is a record of persisted turns and items. Filtering this output only changes what the parent reads. Codex carries its own context forward and may compact older turns.

Use one controller per thread. If the controller exits, inspect `broker.log` and use `attach` with the same state directory and Codex home. A post-reconnect status of `unknown` means history recorded a turn in progress and the server resumed idle. Read `status` and `history` before retrying an uncertain operation. Before ending the parent task, collect the final result and close the idle controller, unless the user wants Codex to keep running.
