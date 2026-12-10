---
name: codex-subagent
description: Use only when the user explicitly asks to delegate work to Codex, manage an existing delegated Codex session, or invokes the codex-subagent skill.
disable-model-invocation: true
---

# Codex subagent

Use the actual Codex CLI as the subagent. An instruction such as “Use Codex to review this patch” authorizes that delegation. Keep ownership of the overall task and verify Codex's results before reporting them.

## Run from any shell-capable harness

Check `codex --version` and `codex login status`. Use an already configured, writable Codex home. If the home is read-only, use an existing private, authenticated `CODEX_HOME` authorized for the task or report the blocker. Keep credentials in their configured home.

The controller needs Python 3.8+, a local Unix socket, and a host that keeps the App Server alive between calls. Use the [managed CLI fallback](references/protocol.md#one-turn-at-a-time-with-codex-exec) when the host only keeps managed jobs alive. Use the [direct protocol](references/protocol.md#app-server-over-a-persistent-transport) if the host provides a persistent App Server transport.

Resolve `ctl` from this skill's directory. Choose a short, writable `state_parent` whose contents persist across tool calls. Create a separate private state directory for each delegation.

```sh
ctl=/absolute/path/to/codex-subagent/scripts/codex_subagent.py
state_parent=$PWD
state=$(mktemp -d "$state_parent/codex-agent.XXXXXX") || exit 1
python3 "$ctl" "$state" start --cwd "$PWD" 'Review the parser changes and report findings with file paths.'
```

Give Codex the objective, relevant file paths or inputs, and the expected result. For a multiline prompt, pass `-` as the prompt and supply text on stdin. When the user specifies a model or reasoning effort, pass `--model ID` or `--effort VALUE` on `start`. The controller checks explicit choices before sending the prompt. The receipt's `configuration` shows the model, provider, and reasoning effort reported by the App Server.

The defaults are `--sandbox read-only` and `--approval-policy never`. Use `--sandbox workspace-write` for authorized edits. On explicit user direction, use `--approval-policy on-request` for human approval or `--approve-for-me` for Codex automatic review with `workspace-write`. Use `--sandbox danger-full-access` only when the user explicitly authorizes disabling the child sandbox for the thread. Host enforcement still applies. The start and attach receipts report the settings under `permissions`.

| Action | Arguments after `python3 "$ctl" "$state"` |
| --- | --- |
| Check current status and recent progress | `status` |
| Wait for the turn returned by `start` or `send` | `wait --turn "$turn" --timeout 45` |
| Answer a pending approval with the user's decision | `approve "$approval_id" allow` or `approve "$approval_id" deny` |
| List recent turns | `history --limit 5` |
| Read selected messages from one turn | `history --turn "$turn" --type agentMessage --query 'parser'` |
| Read full text of selected messages | `history --turn "$turn" --type agentMessage --full` |
| Start a follow-up in the same thread when idle | `send 'Check the edge case in the previous finding.'` |
| Add a message to the running turn | `steer "$turn" 'Focus on malformed input first.'` |
| Stop the running turn | `interrupt "$turn"` |
| Reopen the saved thread after the controller goes offline | `attach` |
| Shut down the idle controller and keep the saved thread | `close` |

## Compact context or invoke a skill

- Run `commands` to see which terminal commands have corresponding controller actions. Use `models`, `mcp`, `usage`, and `rate-limits` to query the model catalog, the thread's MCP inventory, account token activity, and account quota respectively. Use `rename NAME` to rename the thread. Read the [RPC reference](references/protocol.md#programmatic-command-discovery) for raw App Server method discovery and additional terminal command equivalents.
- Run `review --uncommitted`, `review --base BRANCH`, or `review --commit SHA` to start a native review of the requested target while idle. Wait on the returned turn ID and read the result with `history --turn "$turn" --type exitedReviewMode --full`.
- Run `context` to read the latest App Server context sample without sending a prompt. It reports the sampled turn ID, used tokens, model context window, and their percentage. A null sample means the controller has no usable reading yet. The percentage includes the context prefix and can differ from interactive `/status`.
- Run `compact` when the thread is idle. Wait on the returned turn ID and look for a `contextCompaction` item with `history --turn "$turn" --type contextCompaction`. Read `context` after the next model update for a post-compaction sample. `send '/compact'` is a model prompt on this connection. In the interactive CLI, use `/compact` directly.
- Run `skills` to find exact enabled names. When the user asks to invoke a skill, pass a repeatable `--skill NAME` to `start` or `send`. The controller resolves the skill in the child workspace and sends an explicit skill input on the new turn. For example, use `send --skill release-check 'Review the release checklist.'`. A literal `$release-check` marker can also appear inline in prompt text. Use single quotes or a quoted heredoc to preserve literal dollar signs. To guarantee native injection after an active turn, wait for it to finish and use `send --skill NAME`. Interactive Codex also offers `/skills` and the `$` picker.

Delegate only the authorized inputs and carry over the task's constraints. The local controller sends model-visible input to Codex's configured model provider. For an excerpt-only task, pass the excerpt and restrict the workspace and tools to the authorized data. A file-write policy alone does not control reads or provider traffic.

If `wait` returns `reason: approval-required`, read `pendingApprovals`. Show the user the exact action, working directory or target, and requested access. For file diffs, use `history --turn "$turn" --type fileChange --full`. Pass the user's decision with that request's `id`, then wait on the same turn again. Command and file approvals apply to the current request. A denial can cancel the turn if cancellation is the only offered rejection. A permissions grant applies to the current turn and covers the access listed in the request. After cancellation or reconnect, use only IDs currently returned by `status`. Report unsupported interactive requests as blockers when they are necessary to the task.

`start` and `send` return without waiting for the model to finish. After `start`, run `status` in a separate tool call to confirm the controller survived before starting independent work. Keep the state path, Codex home, `threadId`, `turn.id`, latest confirmed status, and expected output paths in the parent session's notes or compaction summary. Use the latest `turn.id` for `steer` or `interrupt`. If steering races with completion, read `status` again and use `send` if the instruction still applies. After interrupting, confirm that `status` shows `interrupted` before starting a follow-up. An interruption leaves earlier file edits and other completed actions in place.

Once independent work is finished, run `wait` for the saved turn ID. `--timeout` takes positive whole seconds and defaults to 45. For a longer wait such as `--timeout 600`, use a managed background job if the host's foreground timeout is shorter. A timeout returns `timedOut: true` and leaves the turn running. Wait again as needed. Treat only `turn.status: completed` as a normal finish and inspect terminal errors, `interrupted`, or `unknown` before deciding what to do. After completion, retrieve the full response with `history --turn "$turn" --type agentMessage --full` and verify the resulting deliverables.

`history` pages newest first. Pass `nextCursor` back with the same scope and filters to inspect older records, even when the current filtered page is empty. `--type` is repeatable and defaults to user and agent messages for a selected turn. Previews are bounded and `--query` searches the selected text before truncation. Use `--full` for a narrow selection. The history is a record of persisted turns and items. Filtering this output only changes what the parent reads. Codex carries its own context forward and may compact older turns.

Use one controller per thread. If the controller goes offline, inspect `broker.log` and use `attach` with the same state directory and Codex home. A post-reconnect status of `unknown` means history recorded a turn in progress and the server resumed idle. Check `status`, `history`, and the workspace before deciding whether the original thread needs another prompt. If the host cannot keep the controller alive, use CLI resume with the original `threadId` from the receipt or `thread.json` for work that can proceed without human approvals. Work requiring human review needs a persistent App Server connection. Before ending the parent task, collect the final result and close the idle controller, unless the user wants Codex to keep running.
