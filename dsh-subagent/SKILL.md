---
name: dsh-subagent
description: Use only when the user explicitly asks to delegate work to DeepSeek Harness (dsh), manage a delegated dsh Session, or invokes this skill.
disable-model-invocation: true
---

# DeepSeek Harness subagent

Use the actual `dsh` CLI for the requested delegation. DeepSeek Harness users invoke this skill with `/dsh-subagent`. Keep the overall task in the parent agent and verify the delegated result.

## Start a persistent local Session

Use a working `dsh` binary, a configured provider credential, Python 3.9+, and a POSIX host with loopback HTTP and background process support. The controller talks to a private `dsh web` server. It makes short HTTP calls, so the parent agent can continue working between checks.

Resolve `ctl` from this skill's directory. Create a private state directory. Start the server command as a managed background job, retain its process handle, and keep the log private. Use a configured `DSH_HOME` dedicated to this delegation when available. Keep that home for future restarts.

```sh
ctl=/absolute/path/to/dsh-subagent/scripts/dsh_subagent.py
state=$(mktemp -d /tmp/dsh-agent.XXXXXX)
umask 077
DSH_PERMISSION_MODE=read-only dsh web --host 127.0.0.1 --port 0 --no-open \
  </dev/null >"$state/web.log" 2>&1
```

Check readiness without printing the startup URL. Wait for `grep -q '^dsh web: http://127\.0\.0\.1:' "$state/web.log"` to succeed, or inspect the job if it exits. Then run this in a separate call.

```sh
python3 "$ctl" "$state" start --cwd "$work" 'Review the parser and report findings with file paths.'
```

`start` returns the `sessionId` and prompt receipt before the model finishes. Save the Session ID, state directory, DSH home, and server handle. Use the authorized workspace as `work`. Select `workspace-write` on a fresh server and Session when the task calls for edits. The Python client does not answer interactive approval or question requests. Inspect `pendingInput` if work stalls.

Omit model flags to use the profile default. For the route tested with this skill, add `--provider deepseek-official --model deepseek-flash` before the prompt. This selection may update the profile's default model, so use a dedicated profile home for explicit overrides. Prompts can be passed on stdin by using `-`.

| Action | Arguments after `python3 "$ctl" "$state"` |
| --- | --- |
| Check live state, turn number and recent committed progress | `status` |
| Read a small page of human and assistant messages | `history --limit 5` |
| Filter and read matching full messages | `history --kind assistant --query 'parser' --full` |
| Follow up in the same Session when idle | `send 'Check malformed input too.'` |
| Insert an instruction at the next step of the running turn | `steer "$turn" 'Prioritize malformed input.'` |
| Cancel the current turn | `interrupt "$turn"` |
| Reconnect after restarting the server | `attach` |

Use `turn.number` from `status` for `steer` and `interrupt`. The client checks the active turn before submitting either operation. dsh checks admission separately, so a turn can finish between the two calls. Check the resulting history before resending a message or claiming same-turn delivery. After cancelling, look for `reason.kind: aborted` on the relevant `turn/end`. Cancellation preserves pending inbox entries and completed edits.

History pages arrive in chronological order within a backward window. For the next page, pass `--before` with `nextBeforeSeq` and `--through` with `throughSeq`, including when the filtered page is empty. Repeat `--kind` to include more types. Filtering changes only what the parent reads. dsh restores and compacts its own model context.

After a server restart, keep the same DSH home and state directory, overwrite `web.log` with the new startup log, then call `attach`. A cold Session can be inspected immediately. The next `send` resumes it. Stop only the server you launched, and keep its home if the Session should remain resumable. For direct HTTP calls or troubleshooting, read [the protocol reference](references/protocol.md).
