# Direct App Server and CLI fallback

The lifecycle below was exercised with Codex CLI 0.172.0. Use the installed CLI's `--help` and `codex app-server generate-json-schema --experimental --out "$schema_dir"` to check an unfamiliar version. Recent App Server versions support paginated history. [Codex App Server documentation](https://learn.chatgpt.com/docs/app-server)

## App Server over a persistent transport

Launch `codex app-server --listen stdio://` as a managed subprocess. Keep stdin and stdout connected, read stdout continuously as newline-delimited JSON, and route stderr to a separate log. Give requests unique `id` values and correlate replies by `id`. Process notifications as they arrive. A client that uses interactive approvals or client-side tools also needs handlers for the corresponding server requests.

1. Call `initialize` with `clientInfo` (`name` and `version`) and `capabilities: {"experimentalApi": true}` for surfaces that require opt-in. Send the `initialized` notification without an `id`.
2. Call `thread/start` with an absolute `cwd` and the authorized sandbox and approval policy. Save `result.thread.id`, the Codex home or server endpoint, and the workspace settings. Use a persistent thread. After connecting to a new App Server process, call `thread/resume` with that `threadId` and the same workspace, provider, and permission settings. `excludeTurns: true` keeps the reply small on versions that support it.
3. Call `turn/start` with `threadId` and `input`. A text input is `[{"type":"text","text":"Your instruction","text_elements":[]}]`. Save `result.turn.id`. Keep draining events while other work proceeds. `item/started` and `item/completed` show useful milestones. Command output deltas may arrive later than the command starts. Track `turn/completed` and inspect `params.turn.status` for `completed`, `failed`, or `interrupted`.
4. Call `turn/steer` with `threadId`, `expectedTurnId` set to the active ID, and `input`. Check the returned `turnId`. A stale turn ID is rejected. Call `turn/interrupt` with `threadId` and `turnId` to cancel, then watch for the matching terminal event.

For a short progress check, use `thread/read` with `includeTurns: false` for runtime status and the current connection's latest events for activity. For saved history, call `thread/turns/list` with `threadId`, `limit`, `sortDirection: "desc"`, and `itemsView: "notLoaded"`. Then call `thread/items/list` with `threadId`, the selected `turnId`, and a small `limit`. In the tested version, each result row contains `turnId` and `item`. Read `item.type`, `item.text` for an `agentMessage`, or text entries in `item.content` for a `userMessage`. Reuse `nextCursor` as the next request's `cursor`. An older server can provide `thread/read` with `includeTurns: true` or `thread/turns/list` with `itemsView: "full"` if supported. Project or redact the returned data locally before bringing it into the parent context.

## One turn at a time with `codex exec`

Use this when the harness can background a shell job but lacks the persistent App Server client. For a read-only task, start a managed job equivalent to the following and keep its process handle.

```sh
codex -a never exec -s read-only --json -C "$work" "$prompt" \
  </dev/null >"$state/first.jsonl" 2>"$state/first.stderr"
```

For a non-Git workspace, include `--skip-git-repo-check` if the installed CLI requires it. Read `thread_id` from the `thread.started` event. Use the exact ID for follow-ups and keep the same work root, Codex home, and approved settings. Once the first process exits, run the next turn from that work root with its own log files.

```sh
cd "$work" && codex -a never exec resume --json \
  -c 'sandbox_mode="read-only"' "$thread_id" "$follow_up" \
  </dev/null >"$state/next.jsonl" 2>"$state/next.stderr"
```

Read recent JSONL from the active job's log. Extract `thread.started`, relevant `item.started` or `item.completed` events, and `turn.completed` or `turn.failed`. Keep separate logs for each invocation. A partial trailing line may still be in flight. For example, `jq` can select assistant text and skip partially written records, reasoning, and bulk tool output.

```sh
tail -n 50 "$state/first.jsonl" |
  jq -Rc 'fromjson? | select(.type == "item.completed" and .item.type == "agent_message") | .item.text'
```

To stop the owned job, send `SIGINT` through its process handle and confirm that it exits. In the live test the process exited with code 1 and emitted no additional terminal event. Resuming the exact UUID afterward retained earlier context.

`exec` reads the prompt at startup and supports follow-ups through `exec resume` once idle. For same-turn steering, use the persistent App Server path. If only `exec` is available and direction must change immediately, interrupt the current job and then resume its saved UUID with the revised instruction. [Codex non-interactive mode documentation](https://learn.chatgpt.com/docs/non-interactive-mode)
