"""Control one DeepSeek Harness Session through a private dsh web instance."""

import argparse
import fcntl
import http.client
import json
import os
from pathlib import Path
import stat
import sys
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4


KINDS = ("user", "assistant", "tool", "turn")
TURN_EVENTS = {"turn/start", "step/start", "assistant/message", "step/end", "turn/end"}


class Client:
    def __init__(self, port, cookie=None):
        self.port = port
        self.cookie = cookie

    def request(self, method, path, payload=None):
        headers = {"Cookie": self.cookie} if self.cookie else {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(payload).encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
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

    def rpc(self, name, request):
        method = f"session/{name}"
        rid = str(uuid4())
        code, _, body = self.request("POST", f"/api/{method}", {
            "type": "client-request", "rpcId": rid, "method": method,
            "payload": {"args": {"request": request}},
        })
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
        return outcome["value"]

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

    def prompt(self, session, mode, text):
        rid = str(uuid4())
        try:
            receipt = self.rpc("prompt", {"sessionId": session, "mode": mode, "requestId": rid,
                                          "content": [{"type": "text", "text": text}]})
        except (OSError, http.client.HTTPException, RuntimeError, ValueError) as error:
            raise RuntimeError(f"{error}. Prompt requestId {rid}. Check status and history before retrying") from error
        return {"sessionId": session, "requestId": rid, **receipt}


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
    elif kind == "assistant/message":
        content = data["message"]["content"]
        if text := message_text(content):
            yield {**row, "kind": "assistant", "text": text}
    elif kind == "tool/call":
        yield {**row, "kind": "tool", "tool": data["name"], "callId": data["callId"], "status": "called"}
    elif kind == "tool/result":
        result = data["message"]
        yield {**row, "kind": "tool", "callId": result["toolCallId"],
               "status": "failed" if result.get("isError") else "returned"}
    elif kind in ("turn/start", "turn/end"):
        yield {**row, "kind": "turn", "reason": data.get("reason")}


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
    progress = [shorten(row) for event in events for row in project(event) if row["kind"] != "user"]
    return {**state, "sessionId": session, "queue": queue, "turn": latest_turn, "progress": progress[-12:]}


def history(client, session, args):
    page, events = client.events(session, args.limit, args.before, args.through)
    kinds = args.kind or ("user", "assistant")
    query = (args.query or "").casefold()
    rows = [row for event in events for row in project(event) if row["kind"] in kinds
            and any(query in (row.get(key) or "").casefold() for key in ("text", "tool", "requestId"))]
    return {"throughSeq": page["cursor"], "nextBeforeSeq": events[0]["seq"] if page["hasMore"] and events else None,
            "data": rows if args.full else [shorten(row) for row in rows]}


def save(record_path, client, session):
    tmp = record_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"port": client.port, "cookie": client.cookie, "sessionId": session}), encoding="utf-8")
    tmp.replace(record_path)


def handle(args, directory):
    path = directory / "session.json"
    if args.action == "start":
        if path.exists():
            raise RuntimeError("This directory already tracks a Session. Use status, attach, or send")
        client = Client.connect(directory / "web.log")
        created = client.rpc("create", {"cwd": str(args.cwd.resolve(strict=True))})
        session = created["sessionId"]
        save(path, client, session)
        if args.model:
            client.rpc("selectModel", {"sessionId": session, "provider": args.provider, "model": args.model})
        return client.prompt(session, "queue", args.prompt)

    saved = json.loads(path.read_text(encoding="utf-8"))
    session = saved["sessionId"]
    if args.action == "attach":
        client = Client.connect(directory / "web.log")
        current = client.state(session)
        save(path, client, session)
        return {"sessionId": session, "active": current["active"], "running": current["running"]}

    client = Client(saved["port"], saved["cookie"])
    if args.action == "status":
        return status(client, session)
    if args.action == "history":
        return history(client, session, args)
    if args.action == "send":
        current = client.state(session)
        if current["running"] or current["queue"] or current["pendingInput"]:
            raise RuntimeError("The Session already has active or pending work. Check status")
        return client.prompt(session, "queue", args.prompt)
    current = status(client, session)
    turn = current["turn"]
    if not current["running"] or not turn or turn["number"] != args.turn or turn["reason"] is not None:
        raise RuntimeError("That turn is no longer active. Check status")
    if args.action == "steer":
        return client.prompt(session, "steer", args.prompt)
    return {"sessionId": session, **client.rpc("cancel", {"sessionId": session})}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path, help="private directory containing the owned server's web.log")
    actions = parser.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    start.add_argument("--cwd", type=Path, required=True)
    start.add_argument("--provider")
    start.add_argument("--model")
    steer = actions.add_parser("steer")
    steer.add_argument("turn", type=int)
    for action in (start, steer, actions.add_parser("send")):
        action.add_argument("prompt", help="message, or - to read standard input")
    actions.add_parser("interrupt").add_argument("turn", type=int)
    actions.add_parser("status")
    actions.add_parser("attach")
    h = actions.add_parser("history")
    h.add_argument("--limit", type=int, default=12, choices=range(1, 51), metavar="1-50")
    h.add_argument("--before", type=int)
    h.add_argument("--through", type=int)
    h.add_argument("--kind", choices=KINDS, action="append")
    h.add_argument("--query")
    h.add_argument("--full", action="store_true")
    args = parser.parse_args()
    if args.action == "start" and bool(args.provider) != bool(args.model):
        parser.error("--provider and --model must be supplied together")
    if getattr(args, "prompt", None) == "-":
        args.prompt = sys.stdin.read()
    if hasattr(args, "prompt") and not args.prompt.strip():
        parser.error("prompt must contain text")
    directory = args.state.resolve()
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        parser.error("state must be a private directory owned by you, such as one created by mktemp -d")
    with (directory / "controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = handle(args, directory)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (OSError, http.client.HTTPException, RuntimeError, ValueError, KeyError) as error:
        sys.exit(str(error))
