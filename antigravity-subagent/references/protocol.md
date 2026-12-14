# Direct ACP and CLI fallback

The lifecycle below was verified against Antigravity CLI (`agy`) 1.5.21. Run `agy --help`, `agy help acp`, and `agy models` to check an unfamiliar version. ACP `sessionId` and CLI `--conversation` use the same conversation UUID and are interchangeable.

## Direct ACP over a persistent stdio transport

Launch `agy acp --stdio --sandbox` (adding `--add-dir <path>` or `--dangerously-skip-permissions` only when authorized) as a managed subprocess. Keep stdin and stdout open, read stdout continuously as newline-delimited JSON-RPC 2.0, and send stderr to a separate log. For human review, keep a `session/request_permission` request pending while the user decides. Reply on its JSON-RPC ID with the offered `allow_once` or `reject_once` option ID. To cancel a pending request, reply with `{"outcome": {"outcome": "cancelled"}}`.

1. Call `initialize` with `{"protocolVersion": 1, "clientCapabilities": {"elicitation": {"form": {}}}, "clientInfo": {"name": "...", "version": "..."}}`.
2. Call `session/new` with `{"cwd": "/abs/path", "mcpServers": []}`. Save `result.sessionId`, `cwd`, and requested `mode`/`model`/`thought_level`. Apply mode with `session/set_mode` (`{"sessionId", "modeId"}` where `modeId` is `plan`, `default`, `accept-edits`, or `auto`), and apply model or effort with `session/set_config_option` (`configId: "model"` or `"thought_level"`).
3. To reconnect from a new `agy acp` process without replaying history notifications, call `session/resume` with `{"sessionId", "cwd", "mcpServers": []}` (use `session/load` only if you intentionally want prior `user_message_chunk` / `agent_message_chunk` replay). Reapply `mode`, `model`, and `thought_level` after `session/resume`, because a resumed session reverts to user defaults unless reconfigured.
4. Start a turn with `session/prompt`: `{"sessionId", "prompt": [{"type": "text", "text": "..."}]}`. Keep draining `session/update` notifications (`tool_call`, `tool_call_update`, `plan`, `agent_thought_chunk`, `agent_message_chunk`, `session_info_update`, `usage_update`) until the response arrives with `result.stopReason` (`"end_turn"` or `"cancelled"`).
5. **Mid-turn steering**: sending another `session/prompt` on the same `sessionId` while a turn is active injects the new user message immediately without cancelling in-flight tools. The ACP server resolves the earlier `session/prompt` request immediately with `stopReason: "end_turn"` and hands turn completion ownership to the new request ID. Track the latest in-flight prompt request ID and ignore superseded handoff responses.
6. **Cancellation**: send the JSON-RPC notification `{"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "..."}}` (no `id`). The active `session/prompt` (including after prior steers) resolves promptly with `stopReason: "cancelled"`, leaving the session warm for follow-ups. Call `session/close` before exiting when idle.

Read `modes.availableModes` from the session response when present. Use an advertised `id` for `session/set_mode` while idle. A successful response may be empty. Track `current_mode_update.currentModeId` for the same session, including updates received before the RPC response. A mode change leaves the terminal sandbox and unattended approval flags unchanged.

Register the `session/update` handler before `session/new` or `session/resume` and keep the latest `available_commands_update.availableCommands` for that session ID; the initial update can arrive before the session response. For an advertised command, send a text block beginning with `/name` and its arguments through `session/prompt`, and treat the result as a turn. [ACP slash command documentation](https://agentclientprotocol.com/protocol/v1/slash-commands)

## Projects and working directories

In agy 1.5.30, the terminal tool's default `pwd` followed `session/new.cwd` even when the ACP process started in a different directory. The controller aligns both paths and sets `PWD` accordingly. Individual tools can still specify a different working directory. An additional directory expands the workspace without changing the primary directory.

Use the ordinary CLI when the user requires a named project. In a test with a nonexistent project ID, `agy --project=ID acp` silently used `default-cli-project`. Placing `--project` after `acp` produced a flag error. Do not rely on either spelling for ACP project selection.

For an authorized headless task, set `work` to the intended directory and `project_id` to the existing project ID. Check that the selected project's folders and permissions fit the task. The [CLI fallback](#headless-agy-cli-fallback) cannot answer ACP approval requests or forms. If both project selection and interactive decisions are required, use an interactive client.

```sh
(cd "$work" && agy --project="$project_id" --sandbox --mode plan --output-format stream-json -p='Report the working directory.')
```

Resuming with `--conversation` reuses the conversation's project. [Antigravity project documentation](https://antigravity.google/docs/projects/)

## ACP form elicitation

Advertise `clientCapabilities.elicitation.form` as `{}` during initialization. Handle `elicitation/create` separately from `session/request_permission`. With `--approval-policy ask`, the controller presents `mode: form` requests for the active session and turn, including `message`, `requestedSchema` and any `toolCallId`. It declines other modes and out-of-session requests. A tool approval never answers a form.

Reply on the original JSON-RPC ID with `{"action":"accept","content":{...}}` for an explicit answer, or `{"action":"decline"}` or `{"action":"cancel"}`. Discard requests on `$/cancel_request` by `requestId` and clear pending IDs when the turn ends. With agy 1.5.30 and Gemini 4 Neon, a native `ask_question` produced an ACP form. The same client advertised form support to a test MCP server, passed the tool invocation through manual approval and then returned `cancel` to the server without forwarding its form to ACP. [Antigravity ACP documentation](https://antigravity.google/docs/ide/extensions/acp/)

## Headless `agy` CLI fallback

Use this when the harness can run background shell jobs but cannot maintain an ACP controller.

**Flag parsing gotcha:** `-p` / `--print` consumes the immediately following token as the prompt string. Always attach the prompt with `-p='...'` or place `-p '...'` after all other flags.

Discover standalone print commands with `agy --output-format stream-json -p=/help`. Read `command.data.commands` from its `command_result` event, including any aliases. These local commands run in their own process (for example, `agy usage --json` reads account quota). Commands handled by the CLI, such as `/usage` and `/model`, are rejected as input to a persistent `--input-format stream-json` process. Agent-side commands such as `/compact` can run in print mode even though local help omits them (for example, `agy --conversation "$session" --sandbox -p='/compact'` when no controller holds that conversation). [Antigravity headless documentation](https://antigravity.google/docs/cli/headless/)

### One turn at a time with `agy --output-format stream-json`

Start a managed background job and keep its PID and separate log files per turn:

```sh
agy --output-format stream-json --sandbox --mode plan -p='Review the parser changes.' \
  </dev/null >"$state/turn1.jsonl" 2>"$state/turn1.stderr"
```

Read `conversation_id` from the `init` or `result` NDJSON event. Once the process exits, continue the exact same context with `--conversation`:

```sh
agy --conversation "$conv_id" --output-format stream-json --sandbox --mode plan \
  -p='Check the edge case in your first finding.' \
  </dev/null >"$state/turn2.jsonl" 2>"$state/turn2.stderr"
```

Inspect active progress by tailing the turn's JSONL log (skipping partial trailing lines):

```sh
tail -n 50 "$state/turn1.jsonl" |
  jq -Rc 'fromjson? | select(.event == "step_update") | .step_update | {step: .step_index, type: .step_type, state, tool: .tool_name, delta: .text_delta}'
```

To interrupt a running `agy -p` job, send `SIGINT` to its process and wait for exit (it exits non-zero). Resuming the saved `conversation_id` with `--conversation` afterward preserves earlier context.

### Warm multi-turn pipe with `--input-format stream-json`

```sh
agy --input-format stream-json --output-format stream-json --sandbox --mode plan -p=''
```

Write one NDJSON object per line to stdin:

```json
{"event": "user", "message": {"content": "First prompt"}}
```

Streaming stdin (`--input-format stream-json`) queues prompts until the current turn ends. Use ACP (`agy acp`) for mid-turn steering, or interrupt and resume with `--conversation` when only `agy -p` is available.

## Inspecting and filtering saved transcripts

Both `agy acp` and `agy -p` persist every step continuously to:

- Compact transcript: `~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`
- Full untruncated transcript (1-to-1 line aligned): `~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/transcript_full.jsonl`

Controller `history --type` accepts `user`, `assistant`, `thinking`, `tool_call`, `tool_result`, `system`, and `checkpoint` (defaulting to `user` and `assistant`). In the raw transcript, step types are `USER_INPUT`, `PLANNER_RESPONSE` (with `content`, `thinking`, and/or `tool_calls`), `GENERIC` (tool results), and `SYSTEM_MESSAGE`. Filter locally with `jq` before bringing text into the parent context, for example to read only assistant replies matching a keyword:

```sh
jq -r 'select(.type == "PLANNER_RESPONSE" and (.content // "" | test("parser"; "i"))) | {step: .step_index, content}' \
  "$HOME/.gemini/antigravity-cli/brain/$conv_id/.system_generated/logs/transcript_full.jsonl"
```
