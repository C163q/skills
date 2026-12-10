---
name: antigravity-subagent
description: Use only when the user explicitly asks to delegate work to Antigravity (agy), manage an existing delegated Antigravity session, or invokes the antigravity-subagent skill.
disable-model-invocation: true
---

# Antigravity subagent

Use the actual Antigravity CLI (`agy`) as the subagent. Only delegate when the user explicitly requests Antigravity (for example, "Use Antigravity to review this patch"). Keep ownership of the overall task and verify Antigravity's results before reporting them.

## Run from any shell-capable harness

Check `agy --version` and `agy models` to confirm the CLI is installed and signed in. The controller uses `agy acp --stdio`, Python 3.8+, and a local Unix socket. It runs a private Antigravity ACP server with a persistent session and keeps the connection open between shell calls. The host must let that background process continue running. Use the [protocol or CLI fallback](references/protocol.md) if the host already provides a persistent transport or cannot run the controller.

Resolve `ctl` from this skill's directory. Choose a short, writable `state_parent` whose contents persist across tool calls. Create a separate private `0700` state directory for each delegation.

```sh
ctl=/absolute/path/to/antigravity-subagent/scripts/antigravity_subagent.py
state_parent=$PWD
state=$(mktemp -d "$state_parent/agy-agent.XXXXXX") || exit 1
python3 "$ctl" "$state" start --cwd "$PWD" 'Review the parser changes and report findings with file paths.'
```

Give Antigravity the objective, relevant file paths or inputs, and the expected output. The default is `--mode plan` with terminal sandboxing enabled and permission requests denied by the controller. Plan mode gives the agent read-only guidance. Pass `--mode accept-edits` or `--mode auto` for authorized edits. Use `--approval-policy ask` to surface permission requests for the user, including requests left for human review in `auto` mode. The native `--dangerously-skip-permissions` flag requests unattended approval and requires explicit authorization. Use `--no-sandbox` only when the user explicitly authorizes omitting agy's terminal sandbox flag. Host enforcement still applies.

Optional flags on `start` include `--model <id>` (from `agy models`), `--effort <low|medium|high|xhigh>`, and repeatable `--add-dir <path>`. For a multiline prompt, pass `-` as the prompt and supply text on stdin.

| Action | Arguments after `python3 "$ctl" "$state"` |
| --- | --- |
| Check current status and recent progress | `status` |
| Wait for the turn returned by `start` or `send` | `wait --turn "$turn" --timeout 45` |
| Answer a pending approval with the user's decision | `approve "$approval_id" allow` or `approve "$approval_id" deny` |
| List turns (newest first) | `history --limit 5` |
| Read selected items from one turn (or `all`) | `history --turn "$turn" --type assistant --query 'parser'` |
| Read full untruncated text of selected items | `history --turn "$turn" --type assistant --full` |
| Start a follow-up in the same session when idle | `send 'Check the edge case in the previous finding.'` |
| Inject a message into the running turn | `steer "$turn" 'Focus on malformed input first.'` |
| Cancel the running turn | `interrupt "$turn"` |
| Reopen the saved session after the controller exits | `attach` |
| Shut down the idle controller and keep the saved session | `close` |

## Compact context or invoke a skill

- Run `commands` to list the slash commands and skills advertised by this ACP session. A null list means the first catalog update has yet to arrive. Run `command '/compact'` or another advertised command when idle, then wait on the returned turn. The controller rejects unadvertised names before sending a prompt.
- For independent CLI commands, use `agy --output-format stream-json -p=/help` and read `command.data.commands` from the `command_result` event. Call those commands in a separate one-shot CLI process. For account quota, use `agy usage --json`. The streaming stdin mode rejects CLI-handled commands such as `/usage`. The ACP catalog and print help describe distinct invocation paths.
- Run `context` to read the latest ACP usage update without sending a prompt. It reports used tokens, the window, and their percentage. A null sample means no reading has arrived. Interactive `agy` offers a detailed `/context` panel. Through ACP, `send '/context'` submits a regular prompt.
- After `command '/compact'` completes, check `history --turn "$turn" --type checkpoint` for a saved checkpoint. In headless CLI mode, use `agy --conversation "$session" --sandbox -p='/compact'` when no controller is using that conversation.
- Invoke an installed skill with `/skill-name` at the beginning of the prompt. For more than one, put the names on the first line separated by spaces and start the task on the next line. Use stdin for a multiline prompt. A single name also accepts the task after a space on the same line. A name after ordinary prose or followed by attached punctuation can reach the model as ordinary text. In interactive `agy`, type `/` to search for commands and skills, or run `/skills` to browse skills.

Delegate only the authorized inputs and carry over the task's constraints. The local controller sends model-visible input to Antigravity's configured model provider. For an excerpt-only task, pass the excerpt and restrict the workspace and tools to the authorized data. A file-write policy alone does not control reads or provider traffic. If a required interactive action cannot be handled by this controller, identify the blocker for the user.

If `wait` returns `reason: approval-required`, show the user the requested action and target from `pendingApprovals`. Answer using that request's `id` and the user's decision, then continue waiting for the same turn. Manual answers select one-time ACP options. If agy offers no one-time approval, the controller rejects `allow`. Use current IDs from `status` after cancellation or reconnect.

`start` and `send` return immediately without waiting for the turn to finish. Work on independent steps and call `status` at natural checkpoints to inspect live tool calls, plans, and streaming output tails. Use the latest `turn.id` for `steer` or `interrupt`. `steer` injects a message into the active turn without cancelling in-flight tools; if it races with turn completion, read `status` again and use `send` if the instruction still applies. After `interrupt`, confirm `status` shows `cancelled` before calling `send`. Cancellation leaves earlier file edits and completed actions in place.

Keep the state path, `sessionId`, `turn.id`, latest confirmed status, and expected output paths in the parent session's notes or compaction summary. Once independent work is finished, run `wait` for that turn ID. `--timeout` takes positive whole seconds and defaults to 45. For a longer wait such as `--timeout 600`, use a managed background job if the host's foreground timeout is shorter. A timeout returns `timedOut: true` and leaves the turn running. Wait again as needed. Treat only `turn.status: completed` as a normal finish and inspect terminal errors, `cancelled`, or `unknown` before deciding what to do. Retrieve the full response with `history --turn "$turn" --type assistant --limit 1 --full`, then check it against the requested deliverable before reporting success.

`history` reads Antigravity's persisted transcript (`transcript_full.jsonl`, falling back to `transcript.jsonl`) and works both while the controller is running and after `close`. It pages newest first; pass `nextCursor` back with the same scope and filters to inspect older entries. `--turn` accepts a turn number or `all`. `--type` is repeatable (`user`, `assistant`, `thinking`, `tool_call`, `tool_result`, `system`) and defaults to `user` and `assistant`. `--query` searches full untruncated text before preview truncation; reserve `--full` for narrow selections. Filtering only changes what the parent reads; Antigravity carries its own server-side context forward.

Use one controller per session. If the controller exits, inspect `broker.log` and run `attach` with the same state directory to resume via `session/resume` and reapply saved mode, model, and effort. A post-attach status of `unknown` means the previous run ended while a turn was in progress; inspect `status` and `history` before retrying. Before ending the parent task, collect the final result and run `close` on the idle controller, unless the user wants Antigravity to keep running.
