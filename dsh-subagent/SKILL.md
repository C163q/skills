---
name: dsh-subagent
description: Delegate work to DeepSeek Harness (dsh), follow the Session, and verify its result. Use only on explicit user request.
disable-model-invocation: true
---

# DeepSeek Harness subagent

Use the actual `dsh` CLI for the requested delegation. DeepSeek Harness users invoke this skill with `/dsh-subagent`. Keep the overall task in the parent agent and verify the delegated result.

## Set the scope

Use `dsh`, a configured provider credential, Python 3.9+, and a POSIX host that permits loopback HTTP and a persistent background process. The control service is local. The selected provider processes model-visible inputs and may receive auxiliary requests. Carry over the task's restrictions on tools, files, and provider traffic. For an excerpt-only task, pass the excerpt and restrict the delegated workspace and tools to the authorized data. The read-only file policy alone does not prevent reads or network access.

## Start and submit

Resolve `ctl` from this skill's directory and set `work` to the authorized workspace. Use an authorized, configured `DSH_HOME`. A dedicated home avoids changing a shared default model when selecting an explicit route. Keep the state directory, DSH home, and owned process handle for follow-ups.

Choose a writable `state_parent` whose contents persist across tool calls. Create a separate private state directory for each delegation.

```sh
ctl=/absolute/path/to/dsh-subagent/scripts/dsh_subagent.py
work=$PWD
state_parent=$work
state=$(mktemp -d "$state_parent/dsh-agent.XXXXXX") || exit 1
umask 077
DSH_PERMISSION_MODE=read-only dsh web --host 127.0.0.1 --port 0 --no-open \
  </dev/null >"$state/web.log" 2>&1 &
dsh_pid=$!
attempt=0
until grep -q '^dsh web: http://127\.0\.0\.1:' "$state/web.log"; do
  kill -0 "$dsh_pid" 2>/dev/null && [ "$attempt" -lt 30 ] || exit 1
  sleep 1
  attempt=$((attempt + 1))
done
python3 "$ctl" "$state" start --cwd "$work" 'Review the parser and report findings with file paths.'
```

If the host reaps shell background jobs, run the server command in its managed background process facility and retain that handle. If startup fails, inspect diagnostics without printing the startup URL, which contains the owner token. `EPERM` at launch or on the client can mean the host sandbox blocks loopback. Use the host's permitted loopback and provider access for both processes. See the [protocol reference](references/protocol.md) when the task limits provider or ancillary requests.

Omit model flags to use the profile default. For DeepSeek V4.1 Flash on the official dsh route, put `--provider deepseek-official --model deepseek-flash` before the prompt. Check the configured endpoint if the user specifies who must receive the request. Use `workspace-write` on a fresh server and Session when authorized edits are required. Use `-` as the prompt to read it from stdin.

Pass `--permission-preset NAME` to select a dsh preset before submitting the first prompt. For supervised edits, use `workspace-write` and connect the owner Web UI to the same server before submitting. Use `danger-full-access` only with explicit authorization for full child access. The experimental `auto` preset requires the Auto review integration in the Web profile and uses full child access with review. Host enforcement still applies.

## Follow the requested work

`start` and `send` return admission receipts. Keep the state path, DSH home, `sessionId`, `requestId`, latest confirmed status, and expected output paths in the parent session's notes or compaction summary. Work on independent steps while dsh runs, then wait for that request. `--timeout` takes positive whole seconds and defaults to 45. For a longer wait such as `--timeout 600`, use a managed background job if the host's foreground timeout is shorter. A timeout leaves the turn running. If `wait` reports `input-required`, handle the concrete approval or question in an authorized dsh client attached to that server, or tell the user what is blocking progress. The Python controller does not answer interactive requests. After a normal completion, retrieve the full same-turn answer and verify it against the original task.

| Action | Arguments after `python3 "$ctl" "$state"` |
| --- | --- |
| Check state and recent progress | `status` |
| Wait for a particular prompt and read its full completed answer | `wait --request-id "$request_id" --timeout 45 --full` |
| Browse messages | `history --limit 5` |
| Inspect the actual model route or audit tool calls | `history --kind route --kind tool --full` |
| Recover an unconfirmed explicit selection while idle | `select-model --provider deepseek-official --model deepseek-flash` |
| Select an authorized permission preset while idle | `select-permissions workspace-write` |
| Follow up when idle | `send 'Check malformed input too.'` |
| Insert an instruction at the next step of a running turn | `steer "$turn" 'Prioritize malformed input.'` |
| Cancel the running turn | `interrupt "$turn"` |
| Reconnect to the saved Session after a restart | `attach` |

## Compact context or invoke a skill

- Run `commands` to list the host slash commands registered for this Session, including argument hints. To run one, pass the full line as a single argument, for example `command '/acp'`. Put the slash at the beginning. The controller calls the host command endpoint and returns its `commandId` and result. A handler error exits nonzero with its JSON result. Use `history --kind command` to check admitted operations after a timeout. Host commands can have side effects or launch model work, depending on the command.
- Run `context` to read dsh's context-pressure projection. It uses the projected input tokens for the next request when available and the last provider-reported input tokens otherwise. It also reports the window and a heuristic breakdown. A null value means the measurement is unavailable.
- Run `compact` when the Session is idle. It invokes the host's native `/compact` with no arguments and waits for the command result. Inspect `result.kind` and `result.text`. On an error or timeout, inspect `history --kind command --kind compaction --full` before retrying. Some providers manage compression themselves and reject manual compaction. The Web composer also supports `/compact` directly. A `send '/compact'` call submits a regular prompt.
- Run `skills` to list skills available for explicit invocation, including user-only skills. Send `/skill-name` as a whitespace-delimited token in a direct user prompt. For example, put `/release-check /style-guide` on the first line and the task on the next line using stdin. The Session accepts those tokens elsewhere in the prompt too. Keep punctuation away from the token. Check `history --kind skill` for a record of the skills the host injected.

Only `reason: completed` reports a normal turn end. Use the returned answer, or check history if the result has no text. Other terminal outcomes include `aborted`, `error`, and `max-tokens`. After uncertain prompt submission, check `wait` or `history --kind inbox --query "$request_id"`. Reuse the original ID with `--request-id` only for the same submission. If `start` created the Session but model selection failed, run `select-model` and then `send` the original prompt. The controller blocks submissions while an explicit selection is unconfirmed.

`pendingInput` tells you whether a pending interaction is an approval or a question. Use the owner Web UI for the details and to accept or deny the exact request. After an answer, wait again with the original request ID. If a permission preset selection failed or changed in the UI, check `status` and confirm the intended preset with `select-permissions` while the Session is idle before submitting again.

Use `turn.number` from `status` for `steer` and `interrupt`. A turn can finish between the local check and server admission. Check history to confirm which turn received the message or whether the target turn ended as `aborted`. Cancellation preserves pending inbox entries and completed edits.

History pages are chronological within backward windows. To page back, pass `--before` with `nextBeforeSeq` and `--through` with `throughSeq`, even when filters hide all displayed rows. Filtering affects only the parent view. dsh restores and compacts its own model context.

Stop the owned server after collecting the result unless the user wants it to keep running. To restart, reuse the DSH home and state directory, overwrite `web.log` with the new startup log, then call `attach`. Cold history is readable and the next `send` resumes the Session.
