"""Control one DeepSeek Harness Session through a private dsh web instance."""

import argparse
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4


KINDS = ("user", "assistant", "tool", "turn", "inbox", "route", "command", "skill", "compaction")
TURN_EVENTS = {"turn/start", "step/start", "assistant/message", "step/end", "turn/end"}
NS_PER_SECOND = 1_000_000_000
HTTP_WAIT_SECONDS = 60
COMMAND_NAME = re.compile(r"^/([a-z][a-z0-9_-]*)(?=$|[\t\n\r ])")


class Client:
    def __init__(self, port, cookie=None):
        self.port = port
        self.cookie = cookie

    def request(self, method, path, payload=None, timeout=15):
        headers = {"Cookie": self.cookie} if self.cookie else {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(payload).encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, payload, headers)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    @classmethod
    def connect(cls, log):
        prefix = "dsh web: http://127.0.0.1:"
        url = None
        with log.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if line.startswith(prefix):
                    url = urlsplit(line.removeprefix("dsh web: ").strip())
        if url is None or url.hostname != "127.0.0.1" or not url.port:
            raise RuntimeError("No loopback startup URL in web.log. Check the owned dsh process")
        token = parse_qs(url.query).get("token", [None])[0]
        if not token:
            raise RuntimeError("web.log has no dsh startup token")
        client = cls(url.port)
        path = "/connect?" + urlencode({"token": token, "interactions": "none"})
        code, headers, _ = client.request("GET", path)
        if code != 302 or not headers.get("Set-Cookie"):
            raise RuntimeError(f"dsh connection refused: HTTP {code}. Check the current startup log")
        client.cookie = headers["Set-Cookie"].split(";", 1)[0]
        return client

    def rpc(self, name, request, timeout=15):
        return self.remote(f"session/{name}", request, timeout)

    def remote(self, method, request, timeout=15):
        return self.call(method, {"request": request}, timeout)

    def call(self, method, args, timeout=15):
        rid = str(uuid4())
        code, _, body = self.request("POST", f"/api/{method}", {
            "type": "client-request", "rpcId": rid, "method": method,
            "payload": {"args": args},
        }, timeout=timeout)
        if code != 200:
            hint = ". Use attach after restarting dsh" if code == 401 else ""
            raise RuntimeError(f"{method}: HTTP {code}{hint}")
        reply = json.loads(body)
        if reply["rpcId"] != rid:
            raise RuntimeError(f"{method}: mismatched RPC response")
        outcome = reply["result"]
        if not outcome["ok"]:
            error = outcome.get("error", {})
            raise RuntimeError(f"{method}: {error.get('code', 'error')} {error.get('message', '')}")
        return outcome.get("value")

    def state(self, session):
        return self.rpc("state", {"sessionId": session})

    def events(self, session, limit, before=None, through=None):
        request = {"address": {"kind": "session", "sessionId": session}, "maxMessages": limit}
        if before is not None:
            request["beforeSeq"] = before
        if through is not None:
            request["throughSeq"] = through
        page = self.rpc("events", request)
        return page, [row["event"] for row in page["records"]]

    def prompt(self, session, mode, text, rid):
        try:
            receipt = self.rpc("prompt", {"sessionId": session, "mode": mode, "requestId": rid,
                                          "content": [{"type": "text", "text": text}]})
        except (OSError, http.client.HTTPException, RuntimeError, ValueError) as error:
            raise RuntimeError(f"{error}. Prompt requestId {rid}. Check status and history before retrying") from error
        return {"sessionId": session, "requestId": rid, **receipt}

    def wait(self, session, cursor, seconds):
        return self.rpc("wait", {
            "sessionId": session, "afterSeq": cursor,
            "timeoutMs": max(1, int(seconds * 1000)), "maxMessages": 1,
        }, timeout=seconds + 5)


def message_text(content):
    return "\n".join(part["text"] for part in content if part["type"] == "text")


def project(event):
    kind, data = event["type"], event["data"]
    if not isinstance(data, dict):
        return
    row = {"seq": event["seq"], "event": kind}
    if "turn" in data:
        row["turn"] = data["turn"]
    if kind == "user/message" and data["source"]["kind"] in ("user", "retry"):
        yield {**row, "kind": "user", "requestId": data["source"].get("rpcId"),
               "text": message_text(data["content"])}
    elif kind == "user/message" and data["source"]["kind"] == "skill-invocation":
        yield {**row, "kind": "skill", "text": data["source"]["name"]}
    elif kind in ("command/run", "command/done"):
        yield {**row, "kind": "command", "commandId": data["commandId"],
               "outcome": data.get("kind"), "text": data.get("text") or data.get("name") or ""}
    elif kind in ("compaction/start", "compaction/end"):
        yield {**row, "kind": "compaction", "compactionId": data.get("compactionId"),
               "commandId": data.get("sourceCommandId"), "text": data.get("error") or ""}
    elif kind == "assistant/message":
        content = data["message"]["content"]
        if text := message_text(content):
            yield {**row, "kind": "assistant", "text": text}
    elif kind == "tool/call":
        yield {**row, "kind": "tool", "tool": data["name"], "callId": data["callId"],
               "status": "called", "text": data["arguments"]}
    elif kind == "tool/result":
        result = data["message"]
        yield {**row, "kind": "tool", "callId": result["toolCallId"],
               "status": "failed" if result.get("isError") else "returned"}
    elif kind in ("turn/start", "turn/end"):
        yield {**row, "kind": "turn", "reason": data.get("reason")}
    elif kind == "agent/inbox/spliced":
        for message in data.get("inserted", []):
            if request_id := message.get("source", {}).get("rpcId"):
                yield {**row, "kind": "inbox", "requestId": request_id, "target": data["target"]}
    elif kind in ("model/selection", "request/context"):
        yield {**row, "kind": "route", "provider": data["provider"], "model": data["model"]}


def shorten(row):
    text = row.get("text", "")
    return {**row, "text": text[:799] + "…"} if len(text) > 800 else row


def status(client, session):
    state = client.state(session)
    _, events = client.events(session, limit=6, through=state["cursor"])
    last = next((e for e in reversed(events) if e["type"] in TURN_EVENTS), None)
    latest_turn = None if last is None else {
        "number": last["data"]["turn"],
        "reason": last["data"].get("reason") if last["type"] == "turn/end" else None,
    }
    queue = state["queue"]
    if queue is not None:
        queue = [{k: item[k] for k in ("id", "placement", "rpcId") if k in item} for item in queue]
    progress = []
    for event in events:
        for row in project(event):
            if row["kind"] in ("user", "inbox"):
                continue
            if row["kind"] == "tool":
                row.pop("text", None)
            progress.append(shorten(row))
    return {**state, "sessionId": session, "queue": queue, "turn": latest_turn, "progress": progress[-12:]}


def history(client, session, args):
    page, events = client.events(session, args.limit, args.before, args.through)
    kinds = args.kind or ("user", "assistant")
    query = (args.query or "").casefold()
    rows = [row for event in events for row in project(event) if row["kind"] in kinds
            and any(query in (row.get(key) or "").casefold()
                    for key in ("text", "tool", "requestId", "provider", "model", "commandId"))]
    return {"throughSeq": page["cursor"], "nextBeforeSeq": events[0]["seq"] if page["hasMore"] and events else None,
            "data": rows if args.full else [shorten(row) for row in rows]}


def request_turn(client, session, request_id, cursor):
    """Find the turn that consumed the prompt, using one fixed history cut."""
    before = turn_end = answer = None
    claimed = False
    while cursor >= 0:
        page, events = client.events(session, limit=24, before=before, through=cursor)
        for event in reversed(events):
            kind, data = event["type"], event["data"]
            if kind == "turn/end":
                turn_end = data
            elif kind == "assistant/message" and not claimed and answer is None and not data.get("interrupted"):
                content = data["message"]["content"]
                if not any(part["type"] == "tool-call" for part in content):
                    answer = message_text(content) or None
            elif kind == "user/message" and data["source"].get("rpcId") == request_id:
                claimed = True
            elif kind == "turn/start":
                if claimed:
                    reason = turn_end["reason"] if turn_end and turn_end["turn"] == data["turn"] else None
                    return {"accepted": True, "turn": data["turn"], "outcome": reason, "text": answer}
                turn_end = answer = None
            elif kind == "agent/inbox/spliced" and not claimed:
                if any(item.get("source", {}).get("rpcId") == request_id for item in data.get("inserted", [])):
                    return {"accepted": True}
        if not page["hasMore"] or not events:
            break
        before = events[0]["seq"]
    return {"accepted": claimed}


def wait_for_request(client, session, request_id, timeout, full):
    deadline = time.monotonic_ns() + timeout * NS_PER_SECOND
    max_observation_ns = HTTP_WAIT_SECONDS * NS_PER_SECOND
    state = client.state(session)
    observed_cursor = None
    while True:
        if observed_cursor != state["cursor"]:
            observed_cursor = state["cursor"]
            observed = request_turn(client, session, request_id, observed_cursor)
        result = {"sessionId": session, "requestId": request_id, **observed}
        if outcome := result.get("outcome"):
            if outcome["kind"] == "completed" and result.get("text"):
                return {**(result if full else shorten(result)), "reason": "completed"}
            result.pop("text", None)
            return {**result, "reason": outcome["kind"]}
        result.pop("text", None)
        if not observed["accepted"]:
            return {**result, "reason": "not-found"}
        if state["pendingInput"]:
            return {**result, "reason": "input-required", "pendingInput": state["pendingInput"]}
        remaining = min(max_observation_ns, deadline - time.monotonic_ns()) / NS_PER_SECOND
        if remaining <= 0:
            return {**result, "reason": "timeout"}
        if not state["running"]:
            # An accepted prompt can be parked or still in admission.
            time.sleep(min(0.15, remaining))
            remaining = min(max_observation_ns, deadline - time.monotonic_ns()) / NS_PER_SECOND
            if remaining <= 0:
                return {**result, "reason": "timeout"}
        state = client.wait(session, observed_cursor, remaining)["state"]


def save(path, record):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8")
    tmp.replace(path)


def select_model(path, client, saved, args):
    route = {"provider": args.provider, "model": args.model}
    saved.update(requestedModel=route, selectedModel=None)
    save(path, saved)
    selection = client.rpc("selectModel", {"sessionId": saved["sessionId"], **route})["selected"]
    if any(selection.get(key) != value for key, value in route.items()):
        raise RuntimeError("dsh returned a different model route. Run select-model to recover")
    saved["selectedModel"] = selection
    save(path, saved)
    return {"sessionId": saved["sessionId"], "selected": selection}


def permission_catalog(client):
    return client.call("permissionPresets/catalog", {})


def check_preset(client, preset):
    options = permission_catalog(client)["options"]
    if not any(option["value"] == preset for option in options):
        raise RuntimeError(f"Permission preset {preset!r} is unavailable. Run permissions to list choices")


def select_permissions(path, client, saved, preset):
    saved.update(requestedPreset=preset, selectedPreset=None)
    save(path, saved)
    selection = client.remote("permissionPresets/set", {"sessionId": saved["sessionId"], "preset": preset})
    if selection.get("currentValue") != preset:
        raise RuntimeError("dsh returned a different permission preset. Run select-permissions to recover")
    saved["selectedPreset"] = preset
    save(path, saved)
    return {"sessionId": saved["sessionId"], "selectedPreset": preset, "permissionPreset": preset}


def projections(client, session):
    projection = client.rpc("projections", {"sessionId": session}) or {}
    return projection.get("values", {})


def current_preset(client, session):
    return projections(client, session).get("permissions", {}).get("currentValue")


def context_usage(client, session):
    values = projections(client, session)
    pressure = values.get("contextPressure") or {}
    used = pressure.get("projectedTokens", pressure.get("pressureTokens"))
    window = pressure.get("contextWindow")
    return {
        "sessionId": session,
        "context": {
            **pressure, "usedTokens": used,
            "percentUsed": round(100 * used / window, 2) if used is not None and window else None,
            "breakdown": values.get("contextBreakdown"),
        } if pressure else None,
    }


def run_command(client, session, line, timeout):
    try:
        result = client.call("commands/execute", {
            "agentId": session, "line": line, "submittedAttachments": [],
        }, timeout=timeout)
    except (OSError, http.client.HTTPException) as error:
        raise RuntimeError(f"{error}. Check history --kind command before retrying") from error
    if result is None:
        raise RuntimeError(f"{line.split()[0]} is unavailable in this Session. Run commands")
    return {"sessionId": session, **result}


def handle(args, directory):
    path = directory / "session.json"
    if args.action == "permissions" and not path.exists():
        return permission_catalog(Client.connect(directory / "web.log"))
    if args.action == "start":
        if path.exists():
            raise RuntimeError("This directory already tracks a Session. Use status or send")
        cwd = args.cwd.resolve(strict=True)
        client = Client.connect(directory / "web.log")
        preset = args.permission_preset
        if preset is not None:
            check_preset(client, preset)
        created = client.rpc("create", {"cwd": str(cwd)})
        session = created["sessionId"]
        saved = {"port": client.port, "cookie": client.cookie, "sessionId": session}
        if preset:
            saved.update(requestedPreset=preset, selectedPreset=None)
        if args.model:
            saved.update(requestedModel={"provider": args.provider, "model": args.model}, selectedModel=None)
        save(path, saved)
        if args.model:
            select_model(path, client, saved, args)
        if preset:
            select_permissions(path, client, saved, preset)
        effective = current_preset(client, session)
        if preset and effective != preset:
            raise RuntimeError("The permission preset changed before submission. Check status and select-permissions")
        rid = args.request_id or str(uuid4())
        receipt = client.prompt(session, "queue", args.prompt, rid)
        if preset:
            receipt["selectedPreset"] = preset
        return {**receipt, "permissionPreset": effective}

    saved = json.loads(path.read_text(encoding="utf-8"))
    session = saved["sessionId"]
    if args.action == "attach":
        client = Client.connect(directory / "web.log")
        current = client.state(session)
        save(path, {**saved, "port": client.port, "cookie": client.cookie})
        return {"sessionId": session, "active": current["active"], "running": current["running"]}

    client = Client(saved["port"], saved["cookie"])
    if args.action in ("status", "permissions"):
        if args.action == "status":
            current = status(client, session)
            current.update({key: saved[key] for key in ("requestedModel", "selectedModel") if key in saved})
        else:
            current = {"sessionId": session, **permission_catalog(client)}
        current["permissionPreset"] = current_preset(client, session)
        if saved.get("requestedPreset"):
            current.update(requestedPreset=saved["requestedPreset"], selectedPreset=saved.get("selectedPreset"))
        return current
    if args.action == "history":
        return history(client, session, args)
    if args.action == "context":
        return context_usage(client, session)
    if args.action == "skills":
        return {"sessionId": session, **client.remote("skills/list", {"sessionId": session})}
    if args.action == "commands":
        return {"sessionId": session, "commands": client.call("commands/list", {"agentId": session})}
    compacting = getattr(args, "command_name", None) == "compact"
    if args.action in ("send", "steer", "command", "compact"):
        if saved.get("requestedModel") and not saved.get("selectedModel"):
            raise RuntimeError("The requested model has not been confirmed. Run select-model before submitting")
        if saved.get("requestedPreset") and (
            not saved.get("selectedPreset") or current_preset(client, session) != saved["selectedPreset"]
        ):
            raise RuntimeError("The requested permission preset is unconfirmed or changed. Check status and select-permissions")
    if args.action in ("send", "steer"):
        rid = args.request_id or str(uuid4())
        if args.request_id:
            cut = client.state(session)["cursor"]
            observed = request_turn(client, session, rid, cut)
            if observed["accepted"]:
                return {"sessionId": session, "requestId": rid, "accepted": True, "alreadyAccepted": True}
    if args.action in ("send", "select-model", "select-permissions") or compacting:
        current = client.state(session)
        if current["running"] or current["queue"] or current["pendingInput"]:
            raise RuntimeError("The Session already has active or pending work. Check status")
        if args.action == "select-model":
            return select_model(path, client, saved, args)
        if args.action == "select-permissions":
            check_preset(client, args.preset)
            return select_permissions(path, client, saved, args.preset)
        if compacting:
            return run_command(client, session, args.line, args.timeout)
        return client.prompt(session, "queue", args.prompt, rid)
    if args.action == "command":
        return run_command(client, session, args.line, args.timeout)
    current = status(client, session)
    turn = current["turn"]
    if not current["running"] or not turn or turn["number"] != args.turn or turn["reason"] is not None:
        raise RuntimeError("That turn is no longer active. Check status")
    if args.action == "steer":
        return client.prompt(session, "steer", args.prompt, rid)
    return {"sessionId": session, **client.rpc("cancel", {"sessionId": session})}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path, help="private directory containing the owned server's web.log")
    actions = parser.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    start.add_argument("--cwd", type=Path, required=True)
    start.add_argument("--provider")
    start.add_argument("--model")
    start.add_argument("--permission-preset", help="Session preset from permissions (default: inherit Web profile)")
    model = actions.add_parser("select-model")
    model.add_argument("--provider", required=True)
    model.add_argument("--model", required=True)
    actions.add_parser("permissions", help="list live Web presets and show the current Session selection if started")
    permissions = actions.add_parser("select-permissions", help="select a permission preset while idle")
    permissions.add_argument("preset")
    wait = actions.add_parser("wait", help="wait for a specific accepted prompt")
    wait.add_argument("--request-id", required=True)
    wait.add_argument("--timeout", type=int, default=45, metavar="SECONDS",
                      help="positive total wait in seconds (default: %(default)s)")
    wait.add_argument("--full", action="store_true", help="include the full completed answer")
    steer = actions.add_parser("steer")
    steer.add_argument("turn", type=int)
    for action in (start, steer, actions.add_parser("send")):
        action.add_argument("--request-id", help="reuse an ID only for the same prompt submission")
        action.add_argument("prompt", help="message, or - to read standard input")
    actions.add_parser("interrupt").add_argument("turn", type=int)
    actions.add_parser("status")
    actions.add_parser("attach")
    actions.add_parser("context", help="show the DSH context pressure projection")
    actions.add_parser("skills", help="list skills available for explicit invocation")
    actions.add_parser("commands", help="list host slash commands for this Session")
    compact = actions.add_parser("compact", help="run the idle Session's native /compact command")
    compact.set_defaults(line="/compact", command_name="compact")
    command = actions.add_parser("command", help="run a DSH host slash command")
    command.add_argument("line", help="complete command line, including the leading slash")
    for action in (compact, command):
        action.add_argument("--timeout", type=int, default=120, metavar="SECONDS",
                            help="maximum HTTP wait in seconds (default: %(default)s)")
    h = actions.add_parser("history")
    h.add_argument("--limit", type=int, default=12, choices=range(1, 51), metavar="1-50")
    h.add_argument("--before", type=int)
    h.add_argument("--through", type=int)
    h.add_argument("--kind", choices=KINDS, action="append")
    h.add_argument("--query")
    h.add_argument("--full", action="store_true")
    args = parser.parse_args()
    if args.action == "wait" and args.timeout <= 0:
        wait.error("--timeout must be a positive number of seconds")
    if args.action in ("command", "compact") and args.timeout <= 0:
        parser.error("--timeout must be a positive number of seconds")
    if args.action == "command":
        match = COMMAND_NAME.match(args.line)
        if match is None:
            command.error("expected a slash command at the beginning of the line")
        args.command_name = match[1]
    if args.action == "start" and bool(args.provider) != bool(args.model):
        parser.error("--provider and --model must be supplied together")
    if getattr(args, "request_id", None) is not None and not args.request_id.strip():
        parser.error("--request-id must contain text")
    if getattr(args, "prompt", None) == "-":
        args.prompt = sys.stdin.read()
    if hasattr(args, "prompt") and not args.prompt.strip():
        parser.error("prompt must contain text")
    directory = args.state.resolve()
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        parser.error("state must be a private directory owned by you, such as one created by mktemp -d")
    if args.action == "wait":
        # The saved record is replaced atomically. Leave the control lock free.
        saved = json.loads((directory / "session.json").read_text(encoding="utf-8"))
        client = Client(saved["port"], saved["cookie"])
        result = wait_for_request(client, saved["sessionId"], args.request_id, args.timeout, args.full)
    elif args.action in ("status", "permissions", "history", "context", "skills", "commands") or (
        args.action == "command" and args.command_name != "compact"
    ):
        # The host admits these commands. Keep the lock free for concurrent controls.
        result = handle(args, directory)
    else:
        with (directory / "controller.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = handle(args, directory)
    print(json.dumps(result, ensure_ascii=False))
    if args.action in ("command", "compact") and result["result"]["kind"] == "error":
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, http.client.HTTPException, RuntimeError, ValueError, KeyError) as error:
        sys.exit(str(error))
