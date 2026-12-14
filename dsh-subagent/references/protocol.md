# DeepSeek Harness Web Session API

Verified with `dsh` 0.2.3-alpha.2, local source revision `4b399c39a6`, and DeepSeek V4.1 Flash (`deepseek-official/deepseek-flash`). The controller uses the Web profile because its Session API provides history, steering and cancellation while the server and other Sessions continue running. Use `dsh --version` and the installed `dsh web --help` when checking another version. A launcher wrapper can change its own working directory. Passing the task directory to `session/create` makes the Session workspace explicit.

## Authentication and requests

Launch an owned Web server bound to `127.0.0.1`, with `--port 0 --no-open` and a private startup log. The `dsh web:` line supplies the chosen port and an owner token. Send `GET /connect?token=<url-encoded-token>&interactions=none` without following redirects. On HTTP 302, retain the returned `Set-Cookie` name and value. Send it as `Cookie` to the same server. This unary client does not open a WebSocket. The token and Cookie grant local owner access. Keep them in private files and out of tool output.

Post each method to `/api/<namespace>/<method>` as `application/json`. Give it a fresh envelope `rpcId`. Session methods take their business parameters inside `args.request`.

```json
{
  "type": "client-request",
  "rpcId": "unique-envelope-id",
  "method": "session/state",
  "payload": {"args": {"request": {"sessionId": "session-…"}}}
}
```

Check the HTTP status, the matching envelope `rpcId`, and `result.ok`. Read the response in `result.value`.

| Method | Request and result |
| --- | --- |
| `session/create` | Pass absolute `cwd`. Save the returned `sessionId`. |
| `session/selectModel` | Pass `sessionId`, `provider`, and `model` when selecting an explicit route. Check `selected`. |
| `session/prompt` | Pass `sessionId`, `mode`, a unique prompt `requestId`, and `content: [{"type":"text","text":"…"}]`. `mode: "queue"` admits the next turn. `mode: "steer"` targets the next step and may start a turn on an idle Session. `accepted` is an admission receipt. |
| `session/state` | Pass `sessionId`. `active` indicates the Agent is loaded and `running` indicates execution. `queue` includes still-pending entries and `pendingInput` identifies interactive blockers. `cursor` is the observed log cut. |
| `permissionPresets/catalog` | Send `payload.args` as `{}` without a Session ID. Read `options[].value` for live choices and `defaultPreset` for the configured default. The experimental `auto` option can be available even when absent from `defaultOptions`. |
| `permissionPresets/set` | Pass the live `sessionId` and the preset name as `preset`. Confirm `currentValue` before sending work that requires that preset. Read it again in `session/projections` under `values.permissions.currentValue`. |
| `session/events` | Pass `address: {"kind":"session","sessionId":"…"}` and a small `maxMessages`. Each event is in `records[].event`. Optional `throughSeq` pins the inclusive cut. Use the first raw event sequence as the next exclusive `beforeSeq` when `hasMore` is true. These reads leave stored Sessions cold. |
| `session/cancel` | Pass `sessionId`. `accepted` acknowledges the request to cancel the current turn. The endpoint retains queued input. |

For progress, summarize `tool/call`, `tool/result`, `assistant/message`, and `turn/end`. The history API reports committed records. While a model is streaming or a tool is still running, the live state can advance before a new history record appears. Retain assistant `text` blocks and direct user messages with `source.kind: user` for transcript views. Leave reasoning, the runtime's injected context, and bulk tool output out of the parent context unless a specific artifact is needed.

For steering, inspect `agent/inbox/spliced` for `target: next-step` and the matching `requestId` in the inserted message's `source.rpcId`. Confirm the reply belongs to the intended turn. The mutation endpoints address the Session. Keep one controller per Session, check state first, and reconcile with the journal if the turn ends during submission. After a transport error, look for the prompt `requestId` in the pending queue and the journal before retrying.

`dsh headless --json` is a different surface for one invocation at a time. It can resume saved Sessions with `--session-id` and uses the invocation directory for workspace matching. To steer or cancel a live turn without stopping the server, use the Web Session API above.

## MCP form support

At DeepSeek Harness revision `da0d984253`, `packages/mcp/mcp-client/src/connection.ts` initializes the MCP client with `capabilities: {}`. It does not register a form handler. The Web controller cannot answer an MCP request that the harness never receives. When checking another version, verify the client's `elicitation.form` capability, its handling of server input requests, and the interactive reply channel before relying on `pendingInput` for MCP forms.

## Host slash commands

Send `commands/list` with `payload.args: {"agentId":"<sessionId>"}` for the Session's effective host command descriptors. Send `commands/execute` with `payload.args: {"agentId":"<sessionId>","line":"/acp","submittedAttachments":[]}` for a text-only invocation. Use the catalog names as returned by the host. The slash must be the first character.

The gateway returns a successful RPC without `result.value` when the host cannot resolve the line. An admitted command returns `result.value.commandId` and `result.value.result`. Check the inner result's `kind` for handler success or error. After a transport failure, consult `command/run` and `command/done` in the Session log before retrying. The host catalog depends on the active profile, Session, and plugins. [DSH commands reference](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/interaction/commands/README.md)

## Waiting

`session/wait` takes `sessionId`, `timeoutMs`, optional exclusive `afterSeq`, and `maxMessages`. It returns a state snapshot and a reason of `idle`, `input-required`, or `timeout`. These describe the Session, so correlate a submitted prompt's `source.rpcId` to its claimed `user/message` and the enclosing `turn/start` and `turn/end`. The controller waits without the mutation lock and reports the target turn's durable outcome. Its optional answer is drawn from non-interrupted assistant text following that request in the same turn.

## Suppressing auxiliary requests

The official dsh profile can attach a Session-log suffix to DeepSeek requests and send a separate title-generation request. To disable both, save this overlay and pass `--patch /absolute/path/to/overlay.yml` to `dsh web`:

```yaml
- id: session-log-deepseek
  config:
    enabled: false
- id: session-title-llm
  disabled: true
```

Model-visible inputs still go to the configured provider endpoint.
