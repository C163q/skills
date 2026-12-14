# Direct App Server and CLI fallback

The lifecycle below was exercised with Codex CLI 0.172.0. Use the installed CLI's `--help` and `codex app-server generate-json-schema --experimental --out "$schema_dir"` to check an unfamiliar version. Recent App Server versions support paginated history. [Codex App Server documentation](https://learn.chatgpt.com/docs/app-server)

## App Server over a persistent transport

Launch `codex app-server --listen stdio://` as a managed subprocess. Keep stdin and stdout connected, read stdout continuously as newline-delimited JSON, and route stderr to a separate log. Give requests unique `id` values and correlate replies by `id`. Process notifications as they arrive. A client that uses interactive approvals or client-side tools also needs handlers for the corresponding server requests.

1. Call `initialize` with `clientInfo` (`name` and `version`) and `capabilities: {"experimentalApi": true}` for surfaces that require opt-in. Send the `initialized` notification without an `id`.
2. Call `thread/start` with an absolute `cwd` and the authorized sandbox and approval policy. For explicit model selection, pass `model` and `allowProviderModelFallback: false`. Pass reasoning effort as `config: {"model_reasoning_effort":"high"}`, using the requested value. Check `model`, `modelProvider`, and `reasoningEffort` in the response before submitting the prompt. Save those settings with `result.thread.id`, the Codex home or server endpoint, and the workspace settings. Reconnect with `thread/resume` using that ID and the same settings. `excludeTurns: true` keeps the reply small on versions that support it.
3. Call `turn/start` with `threadId` and `input`. A text input is `[{"type":"text","text":"Your instruction","text_elements":[]}]`. Save `result.turn.id`. Keep draining events while other work proceeds. `item/started` and `item/completed` show useful milestones. Command output deltas may arrive later than the command starts. Track `turn/completed` and inspect `params.turn.status` for `completed`, `failed`, or `interrupted`.
4. Call `turn/steer` with `threadId`, `expectedTurnId` set to the active ID, and `input`. Check the returned `turnId`. A stale turn ID is rejected. Call `turn/interrupt` with `threadId` and `turnId` to cancel, then watch for the matching terminal event.

For human review, pass `approvalPolicy: "on-request"` and `approvalsReviewer: "user"` on thread start and resume. Command and file approval requests use `item/commandExecution/requestApproval` and `item/fileChange/requestApproval`. Reply to the original JSON-RPC ID with the offered `accept` or `decline` decision. For `item/permissions/requestApproval`, return the granted permissions with `scope: "turn"`. An empty grant denies access. Watch `serverRequest/resolved` and turn completion to discard stale requests. Route native automatic review with `approvalsReviewer: "auto_review"` and `sandbox: "workspace-write"`.

For a short progress check, use `thread/read` with `includeTurns: false` for runtime status and the current connection's latest events for activity. For saved history, call `thread/turns/list` with `threadId`, `limit`, `sortDirection: "desc"`, and `itemsView: "notLoaded"`. Then call `thread/items/list` with `threadId`, the selected `turnId`, and a small `limit`. In the tested version, each result row contains `turnId` and `item`. Read `item.type`, `item.text` for an `agentMessage`, or text entries in `item.content` for a `userMessage`. Reuse `nextCursor` as the next request's `cursor`. An older server can provide `thread/read` with `includeTurns: true` or `thread/turns/list` with `itemsView: "full"` if supported. Project or redact the returned data locally before bringing it into the parent context.

## MCP form elicitation

The App Server translates MCP input requests into `mcpServer/elicitation/request`. In Codex 0.177.4 two cases share `mode: form`.

- A one-time tool approval has `_meta.codex_approval_kind` equal to `mcp_tool_call` and empty schema properties. Display `serverName`, `_meta.tool_name`, and `_meta.tool_params`. For a single approval return `{"action":"accept","content":{}}`. Never echo request metadata or set persistence.
- For a standard form, present `message` and `requestedSchema`. Return `{"action":"accept","content":{...}}` with the user's JSON field values. For refusal or dismissal return `{"action":"decline"}` or `{"action":"cancel"}`. The controller checks required and unknown keys, primitive types and enumerated choices. The server enforces remaining constraints.

Reply on the original App Server JSON-RPC ID. The controller associates a null `turnId` with the active turn on the matching thread. It declines forms outside that turn, without `on-request`, or in unsupported modes such as URL or device verification. Discard pending IDs on `serverRequest/resolved`, interruption or completion. The harness owns any MCP continuation tokens. Never put a form answer into a model prompt.

## Permission profiles

With Codex CLI 0.177.4, call `permissionProfile/list` with the absolute `cwd` and follow `nextCursor`. Keep profiles with `allowed: true` and consult `configRequirements/read` for allowed sandbox modes, approval policies and reviewers. The controller maps `read-only`, `workspace-write` and `danger-full-access` to `:read-only`, `:workspace` and `:danger-full-access`. Its `auto` preset uses `:workspace` with `on-request` and `auto_review`. Strip the controller's `profile:` prefix for other profile IDs.

On `thread/start` and `thread/resume`, send the native profile ID in `permissions` and omit `sandbox`. Check `activePermissionProfile.id`, `approvalPolicy`, `approvalsReviewer`, and the built-in profile's `sandbox.type` before submitting work.

For a change while idle, listen for `thread/settings/updated` before calling `thread/settings/update` with `threadId`, `permissions`, `approvalPolicy` and `approvalsReviewer`. The response is empty. Validate the matching thread's `threadSettings` notification, which uses `sandboxPolicy.type`. Selecting the current settings again may produce no notification. Save only confirmed settings for reconnect.

## Programmatic command discovery

Inspect the installed version's App Server methods before adding a direct call:

```sh
schema_dir=$(mktemp -d) || exit 1
codex app-server generate-json-schema --out "$schema_dir"
jq -r '.oneOf[].properties.method.enum[]?' "$schema_dir/ClientRequest.json"
```

Add `--experimental` to include methods gated by experimental API opt-in. Send the documented method and parameters as JSON-RPC. Text input to `turn/start` is a model prompt even when it starts with `/`. [App Server documentation](https://learn.chatgpt.com/docs/app-server)

For thread operations, use `thread/list` to find a saved thread, `thread/resume` to reopen it, `thread/fork` to branch it, or `thread/archive` to archive it. Use `thread/goal/get`, `thread/goal/set`, or `thread/goal/clear` for the native goal. Build a status view from `thread/read`, the thread's effective configuration, and `thread/tokenUsage/updated`.

## One turn at a time with `codex exec`

Use the host's managed background facility. In dsh, call `bash` with `run_in_background: true` and save the returned job ID. Set `work` to the authorized workspace, `state` to an absolute private directory, and `sandbox` to `read-only` or the authorized `workspace-write`. Put the initial prompt in `$state/first.prompt`. Run this as the job's shell command, with those variables set in that call.

```sh
exec codex -a never exec --skip-git-repo-check -s "$sandbox" -C "$work" --json \
  --output-last-message "$state/first.answer" - \
  <"$state/first.prompt" >"$state/first.jsonl" 2>"$state/first.stderr"
```

Add `-m MODEL` for a specific model and `-c 'model_reasoning_effort="high"'` for a specific effort, using the requested values. Use the same overrides on resume. The leading shell `exec` exposes Codex's own exit code to the job manager.

Use the App Server flow for human approval. For a CLI job with native automatic review explicitly authorized, replace `-a never` with the CLI's `--approve-for-me` configuration and use `workspace-write`.

Read `thread_id` from `thread.started` and save it alongside the job ID, log paths, latest confirmed status, and expected output paths.

```sh
jq -Rr 'fromjson? | select(.type == "thread.started") | .thread_id' "$state/first.jsonl"
```

Use a bounded log projection to check progress while the job runs. This example skips partially written JSON and omits full message text and command output.

```sh
jq -Rc 'fromjson? |
  if .type == "thread.started" then {type, thread_id}
  elif .type == "turn.completed" or .type == "turn.failed" then {type}
  elif .type == "item.started" or .type == "item.completed" then
    {type, item: (.item | {id, type, status})}
  else empty end' "$state/first.jsonl" | tail -n 12
```

When the parent needs the result, wait for the managed job to exit. In dsh, use `job_output` with that `job_id` and `wait: true`, and use the same ID if the job is still running. Require exit code zero and `turn.completed` as the invocation's terminal event before reading its answer file and checking the output files. If the terminal event is missing or says `turn.failed`, inspect the separate stderr and the workspace before retrying.

To follow up or recover after the App Server goes offline, use the original UUID from the receipt or `thread.started`. Confirm the previous run is idle or has exited and check its results before sending another prompt. Use the same work root, authenticated Codex home, and approved settings. Put the next prompt in `$state/next.prompt` and use fresh log and answer files for each invocation.

```sh
cd "$work" || exit 1
exec codex -a never exec resume --skip-git-repo-check --json \
  -c "sandbox_mode=\"$sandbox\"" --output-last-message "$state/next.answer" "$thread_id" - \
  <"$state/next.prompt" >"$state/next.jsonl" 2>"$state/next.stderr"
```

To stop the owned job, use the host's job cancellation tool (in dsh, `job_kill` with the saved ID) or send `SIGINT` through its process handle. Confirm exit. An interrupted process can exit without writing a terminal event.

`exec` reads the prompt at startup and supports follow-ups through `exec resume` once idle. For same-turn steering, use the persistent App Server path. If only `exec` is available and direction must change immediately, interrupt the current job and then resume its saved UUID with the revised instruction. [Codex non-interactive mode documentation](https://learn.chatgpt.com/docs/non-interactive-mode)
