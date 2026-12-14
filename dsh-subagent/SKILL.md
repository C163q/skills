---
name: dsh-subagent
description: Delegate work to DeepSeek Harness (dsh), follow the Session, and verify its result. Use only on explicit user request.
disable-model-invocation: true
---

# DeepSeek Harness subagent

Delegate the requested task to the `dsh` CLI (invoked in dsh as `/dsh-subagent`).

## Start the controller

Prerequisites: `dsh`, configured provider credentials, Python 3.9+, and a POSIX host permitting loopback HTTP and a persistent background process.

`DSH_PERMISSION_MODE=read-only` restricts file writes, not reads or provider traffic: the configured provider receives model-visible inputs and may receive auxiliary requests ([suppressing auxiliary requests](references/protocol.md#suppressing-auxiliary-requests)). Keep unrelated data outside the delegated workspace and enforce read or network limits with host controls.

Resolve `ctl` from this skill's directory. Use a dedicated `DSH_HOME` when selecting an explicit model so `selectModel` does not overwrite a shared default. Create `state` in a writable, persistent private `0700` directory **outside** the delegated workspace (`web.log` and `session.json` contain the local owner token and cookie).

```sh
ctl=/absolute/path/to/dsh-subagent/scripts/dsh_subagent.py
work=$PWD
state_parent=${TMPDIR:-/tmp}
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
python3 "$ctl" "$state" start --cwd "$work" --permission-preset read-only 'Review the parser and report findings with file paths.'
```

- If the host reaps shell background jobs, launch `dsh web` in its managed background job facility and keep that handle.
- On startup failure, inspect `$state/web.log` without printing the `dsh web:` URL (it contains the owner token). `EPERM` on the server or client usually means the host sandbox blocks loopback.
- Pass `-` as the prompt to read multiline input from stdin. Omit model flags for the profile default, or pass `--provider PROVIDER --model MODEL` together before the prompt. Check the configured endpoint when the user specifies who must receive the request.

## Choose permissions

Once the Web server is ready, run `python3 "$ctl" "$state" permissions` to see its live `options` and `defaultPreset`, even before `start`. Pass an option's `value` to `start --permission-preset NAME` or `select-permissions NAME` on an idle live Session. Omission at startup inherits the Web profile. An explicit selection is checked before the first prompt and subsequent submissions. Check `permissionPreset` in the receipt or `status`.

| Task | Standard Web preset | Approval behavior |
| --- | --- | --- |
| Review or planning | `read-only` | Restricts writes and can request approval |
| Authorized workspace edits | `workspace-write` | Allows workspace writes and can request wider access |
| Automatic review with explicit full-access authorization | `auto` | Uses full child access with experimental review, only when offered |
| Unrestricted execution with explicit authorization | `danger-full-access` | Uses full child access without approval prompts |

For supervised work, connect the owner Web UI to the same server before submitting. If the requested preset is absent, report the limitation and avoid substituting a broader preset. The derived value `custom` can appear as the current selection only.

## Monitor, approve, and complete

`start` and `send` return admission receipts (`sessionId`, `requestId`) without waiting. Keep `state`, `DSH_HOME`, the server handle, `sessionId`, `requestId`, latest status, and expected output paths in your notes or compaction summary.

| Action | Arguments after `python3 "$ctl" "$state"` |
| --- | --- |
| Check state and recent progress | `status` |
| Inspect available presets and the current selection | `permissions` |
| Wait for a prompt and read its completed answer | `wait --request-id "$request_id" --timeout 45 --full` |
| Browse messages | `history --limit 5` |
| Inspect model route or tool calls | `history --kind route --kind tool --full` |
| Confirm an unconfirmed explicit model while idle | `select-model --provider PROVIDER --model MODEL` |
| Select a permission preset while idle | `select-permissions workspace-write` |
| Follow up when idle | `send 'Check malformed input too.'` |
| Insert an instruction at the next step of a running turn | `steer "$turn" 'Prioritize malformed input.'` |
| Cancel the running turn | `interrupt "$turn"` |
| Reconnect to the saved Session after a server restart | `attach` |

- **Wait and verify**: run `wait --request-id "$request_id" --timeout 45 --full`. `--timeout` takes positive whole seconds (for longer waits like `--timeout 600`, use a managed background job if the host's foreground timeout is shorter). A timeout leaves the turn running. Only `reason: completed` is a normal finish (`aborted`, `error`, and `max-tokens` are other terminal outcomes). Check the returned answer—or `history` if empty—and verify the deliverables before reporting success.
- **Interactive approvals and questions**: if `wait` returns `input-required`, inspect `pendingInput` and handle the exact approval or question in the owner Web UI attached to that server (or report the blocker to the user; the Python controller does not answer interactive prompts), then wait again with the same `requestId`.
- **Steer and interrupt**: pass `turn.number` from `status`. Because a turn can finish between checking `status` and admission, check `history` to confirm which turn received the steer or ended `aborted`. Cancellation keeps pending inbox entries and completed edits.

### MCP form limitation

The inspected DSH Web profile does not advertise MCP form elicitation. Its owner UI handles DSH approvals and questions. If a tool requires a server-issued form, changing the sandbox preset or answering a DSH approval cannot supply it. Report the missing capability and use a form-capable client only when authorized. Do not substitute a permanent grant or pass the answer through the prompt.

## Optional commands, compaction, and skills

- **Host slash commands**: run `commands` to list registered Session commands and argument hints; execute one with `command '/name ...'` (leading slash required). Handler errors exit nonzero with JSON output. Check `history --kind command` after a timeout before retrying. See the [Web Session API reference](references/protocol.md#host-slash-commands) for gateway semantics.
- **Context and compaction**: run `context` for dsh's context-pressure projection (`null` if unavailable). Run `compact` while idle to invoke native `/compact` (`send '/compact'` submits a regular prompt; some providers manage compression themselves and reject manual compaction). Inspect `result.kind` and `result.text`, or check `history --kind command --kind compaction --full` on error or timeout.
- **Skills**: run `skills` to list invocable skills (including user-only skills). Invoke them by placing `/skill-name` tokens separated by whitespace (with no attached punctuation) in the prompt—for example, `/release-check /style-guide` on the first line and the task on the next via stdin. Confirm injection with `history --kind skill`.

## Recover and close

- **Uncertain submission or failed selection**: after an uncertain `start`, `send`, or `steer`, check `wait` or `history --kind inbox --query "$request_id"` before retrying; reuse `--request-id` only for that exact submission. If `start` created the Session but model or preset selection failed—or the preset changed in the UI—the controller blocks submissions until you confirm them while idle with `select-model` or `select-permissions`.
- **History paging**: pages are chronological within backward windows; pass `--before` (`nextBeforeSeq`) and `--through` (`throughSeq`) to page back even when filters hide every row. Filtering affects only what the parent reads.
- **Shutdown and restart**: stop the owned `dsh web` server after collecting the result unless the user wants it running. To resume later, start `dsh web` with the same `DSH_HOME`, overwrite `$state/web.log`, and run `attach` (cold history is readable and the next `send` resumes the Session).
