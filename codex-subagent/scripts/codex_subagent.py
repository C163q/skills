"""Keep a Codex App Server connected between independent shell calls."""

import argparse
from collections import OrderedDict
from contextlib import suppress
import fcntl
import json
import os
from pathlib import Path
import queue
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time


TIMEOUT = 45
NS_PER_SECOND = 1_000_000_000
ITEM_TYPES = ("userMessage", "agentMessage", "plan", "commandExecution",
              "fileChange", "mcpToolCall", "contextCompaction")
CONFIGURATION_FIELDS = ("model", "modelProvider", "reasoningEffort")


def preview(text):
    return text if len(text) <= 800 else text[:799] + "…"


def item_text(item):
    if item["type"] == "userMessage":
        return "\n".join(part["text"] for part in item.get("content", [])
                         if part["type"] == "text")
    return item.get("text") or item.get("command") or item.get("name") or ""


def item_summary(item, full=False):
    fields = ("id", "type", "status", "phase", "server", "tool")
    result = {key: item[key] for key in fields if item.get(key) is not None}
    if text := item_text(item):
        result["text"] = text if full else preview(text)
    return result


def turn_summary(turn):
    result = {key: turn[key] for key in ("id", "status")}
    if error := turn.get("error"):
        result["error"] = preview(error["message"])
    return result


def text_input(text):
    return [{"type": "text", "text": text, "text_elements": []}]


def codex_home():
    return str(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve())


def configuration_params(configuration):
    params = {key: configuration[key] for key in ("model", "modelProvider")
              if configuration.get(key) is not None}
    if configuration.get("reasoningEffort") is not None:
        params["config"] = {"model_reasoning_effort": configuration["reasoningEffort"]}
    return params


def confirmed_configuration(response, expected):
    configuration = {key: response.get(key) for key in CONFIGURATION_FIELDS}
    for key, value in expected.items():
        if value is not None and configuration[key] != value:
            raise RuntimeError(f"Codex reported {key}={configuration[key]!r}, expected {value!r}")
    return configuration


class AppServer:
    def __init__(self, notify):
        self.process = subprocess.Popen(
            ["codex", "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True, encoding="utf-8",
        )
        self.responses = queue.Queue()
        self.writer = threading.Lock()
        self.request_id = 0
        self.notify = notify
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def write(self, message):
        with self.writer:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()

    def read(self):
        try:
            for line in self.process.stdout:
                message = json.loads(line)
                if "method" not in message:
                    self.responses.put(message)
                elif "id" in message:
                    self.write({"id": message["id"], "error": {
                        "code": -32601, "message": "This controller has no interactive request handlers",
                    }})
                else:
                    self.notify(message["method"], message.get("params") or {})
        except (OSError, ValueError, KeyError) as error:
            print(f"App Server event reader: {error}", file=sys.stderr, flush=True)
        finally:
            self.responses.put(None)

    def call(self, method, params):
        self.request_id += 1
        request_id = self.request_id
        self.write({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + TIMEOUT
        while True:
            try:
                message = self.responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise RuntimeError(f"{method} timed out. Inspect state before retrying") from None
            if message is None:
                self.responses.put(None)
                raise RuntimeError("App Server event stream closed. Inspect broker.log")
            if message.get("id") == request_id:
                break
        if "error" in message:
            raise RuntimeError(f"{method}: {message['error']['message']}")
        return message["result"]

    def close(self):
        with suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.reader.join(timeout=1)


class Broker:
    def __init__(self, state):
        self.record_path = state / "thread.json"
        self.thread_id = None
        self.configuration = None
        self.turn = None
        self.progress = OrderedDict()
        self.events_lock = threading.Lock()
        self.closed = False

    def initialize(self):
        self.rpc.call("initialize", {
            "clientInfo": {"name": "codex_subagent_skill", "version": "1.0"},
            "capabilities": {"experimentalApi": True},
        })
        self.rpc.write({"method": "initialized"})
        if self.record_path.exists():
            saved = json.loads(self.record_path.read_text())
            if saved["codexHome"] != codex_home():
                raise RuntimeError("Attach using the same CODEX_HOME as the original session")
            self.thread_id = saved["threadId"]
            expected = saved.get("configuration", {})
            resumed = self.rpc.call("thread/resume", {
                "threadId": self.thread_id, "cwd": saved["cwd"], "sandbox": saved["sandbox"],
                "approvalPolicy": "never", "excludeTurns": True,
                **configuration_params(expected),
            })
            self.configuration = confirmed_configuration(resumed, expected)
            page = self.rpc.call("thread/turns/list", {
                "threadId": self.thread_id, "limit": 1, "itemsView": "notLoaded",
            })
            with self.events_lock:
                if self.turn is None and page["data"]:
                    self.turn = turn_summary(page["data"][0])
                    if self.turn["status"] == "inProgress" and resumed["thread"]["status"]["type"] == "idle":
                        self.turn["status"] = "unknown"

    def notify(self, method, params):
        if params.get("threadId") != self.thread_id:
            return
        with self.events_lock:
            if method in ("turn/started", "turn/completed"):
                if method == "turn/started":
                    self.progress.clear()
                self.turn = turn_summary(params["turn"])
                return
            if not self.turn or params.get("turnId") != self.turn["id"]:
                return
            if method in ("item/started", "item/completed"):
                item = params["item"]
                if item["type"] not in ITEM_TYPES[1:]:
                    return
                key, summary = item["id"], item_summary(item)
                if tail := self.progress.get(key, {}).get("outputTail"):
                    summary["outputTail"] = tail
            elif method == "item/commandExecution/outputDelta":
                key = params["itemId"]
                summary = self.progress.get(key, {"id": key, "type": "commandExecution"}).copy()
                summary["outputTail"] = (summary.get("outputTail", "") + params["delta"])[-800:]
            else:
                return
            self.progress[key] = summary
            self.progress.move_to_end(key)
            if len(self.progress) > 12:
                self.progress.popitem(last=False)

    def status(self):
        with self.events_lock:
            return {"threadId": self.thread_id, "configuration": self.configuration, "turn": self.turn,
                    "progress": list(self.progress.values())}

    def start_turn(self, prompt):
        response = self.rpc.call("turn/start", {"threadId": self.thread_id, "input": text_input(prompt)})
        turn = turn_summary(response["turn"])
        with self.events_lock:
            # A notification can arrive before the RPC response.
            if not self.turn or self.turn["id"] != turn["id"]:
                self.progress.clear()
                self.turn = turn
        return {"threadId": self.thread_id, "configuration": self.configuration, "turn": turn}

    def history(self, request):
        params = {"threadId": self.thread_id, "limit": request["limit"], "sortDirection": "desc"}
        if request["cursor"]:
            params["cursor"] = request["cursor"]
        if not request["turn"]:
            page = self.rpc.call("thread/turns/list", {**params, "itemsView": "notLoaded"})
            data = [turn_summary(turn) for turn in page["data"]]
        else:
            page = self.rpc.call("thread/items/list", {**params, "turnId": request["turn"]})
            kinds = request["type"] or ITEM_TYPES[:2]
            query = (request["query"] or "").casefold()
            data = []
            for row in page["data"]:
                item = row["item"]
                if item["type"] in kinds and query in item_text(item).casefold():
                    data.append({"turnId": row["turnId"], **item_summary(item, full=request["full"])})
        return {"data": data, "nextCursor": page.get("nextCursor")}

    def turn_status(self, turn_id):
        current = self.status()["turn"]
        if current and current["id"] == turn_id:
            return current
        params = {"threadId": self.thread_id, "limit": 25, "itemsView": "notLoaded"}
        while True:
            page = self.rpc.call("thread/turns/list", params)
            for turn in page["data"]:
                if turn["id"] == turn_id:
                    summary = turn_summary(turn)
                    if summary["status"] == "inProgress":
                        summary["status"] = "unknown"
                    return summary
            if not page.get("nextCursor"):
                raise RuntimeError("Turn ID was not found in this thread")
            params["cursor"] = page["nextCursor"]

    def handle(self, request):
        action = request["action"]
        if action == "start":
            if self.thread_id:
                raise RuntimeError("This directory already has a thread. Use status, attach, or send")
            settings = {"cwd": request["cwd"], "sandbox": request["sandbox"], "approvalPolicy": "never"}
            expected = {"model": request.get("model"), "reasoningEffort": request.get("effort")}
            configuration_overrides = configuration_params(expected)
            if expected["model"] is not None:
                configuration_overrides["allowProviderModelFallback"] = False
            response = self.rpc.call("thread/start", {**settings, **configuration_overrides})
            configuration = confirmed_configuration(response, expected)
            thread_id = response["thread"]["id"]
            tmp = self.record_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                **settings, "threadId": thread_id, "codexHome": codex_home(),
                "configuration": configuration,
            }))
            tmp.replace(self.record_path)
            self.thread_id = thread_id
            self.configuration = configuration
            return self.start_turn(request["prompt"])
        if not self.thread_id:
            raise RuntimeError("No thread yet. Use start")
        current = self.status()
        if action in ("status", "attach"):
            return current
        if action == "turn-status":
            return {"threadId": self.thread_id, "turn": self.turn_status(request["turn"])}
        if action == "history":
            return self.history(request)
        active = current["turn"] and current["turn"]["status"] == "inProgress"
        if action in ("send", "close") and active:
            raise RuntimeError("A turn is active. Wait, steer, or interrupt it first")
        if action == "send":
            return self.start_turn(request["prompt"])
        if action == "close":
            self.closed = True
            return {"closed": True}
        if not active or request["turn"] != current["turn"]["id"]:
            raise RuntimeError("That turn is no longer active. Check status")
        params = {"threadId": self.thread_id}
        if action == "steer":
            return self.rpc.call("turn/steer", {
                **params, "expectedTurnId": request["turn"], "input": text_input(request["prompt"]),
            })
        self.rpc.call("turn/interrupt", {**params, "turnId": request["turn"]})
        return {"turnId": request["turn"]}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(2)
        try:
            line = self.rfile.readline()
            if not line:
                return
            answer = {"result": self.server.broker.handle(json.loads(line))}
        except (RuntimeError, OSError, ValueError, KeyError) as error:
            answer = {"error": str(error)}
        with suppress(OSError):
            self.wfile.write((json.dumps(answer) + "\n").encode())


def serve(state, lock_fd):
    broker = Broker(state)
    endpoint = state / "control.sock"
    try:
        endpoint.unlink(missing_ok=True)
        broker.rpc = AppServer(broker.notify)
        try:
            broker.initialize()
            with socketserver.UnixStreamServer(str(endpoint), Handler) as server:
                server.broker = broker
                server.timeout = 0.5
                while not broker.closed and broker.rpc.process.poll() is None:
                    server.handle_request()
        finally:
            endpoint.unlink(missing_ok=True)
            broker.rpc.close()
    finally:
        os.close(lock_fd)


def ensure_broker(state):
    with (state / "broker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        # The broker holds this lock until it exits, including during initialization.
        with (state / "broker.log").open("a") as log:
            return subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "_serve", str(state), str(lock.fileno())],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                pass_fds=(lock.fileno(),),
            )


def exchange(state, request, start=False):
    child = ensure_broker(state) if start else None
    deadline = time.monotonic() + TIMEOUT + 5
    with socket.socket(socket.AF_UNIX) as client:
        while True:
            try:
                client.connect(str(state / "control.sock"))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if not start:
                    raise RuntimeError("Controller is offline. Use attach for a saved session") from None
                if (child and child.poll() is not None) or time.monotonic() >= deadline:
                    raise RuntimeError(f"Controller did not start. Inspect {state / 'broker.log'}") from None
                time.sleep(0.1)
        client.settimeout(2 * TIMEOUT + 5)
        client.sendall((json.dumps(request) + "\n").encode())
        with client.makefile("rb") as response:
            line = response.readline()
    if not line:
        raise RuntimeError("Lost the controller connection. Inspect state before retrying")
    answer = json.loads(line)
    if "error" in answer:
        raise RuntimeError(answer["error"])
    return answer["result"]


def wait_for_turn(state, turn_id, timeout):
    deadline = time.monotonic_ns() + timeout * NS_PER_SECOND
    while True:
        observed = exchange(state, {"action": "turn-status", "turn": turn_id})
        if observed["turn"]["status"] != "inProgress":
            return {**observed, "timedOut": False}
        remaining = deadline - time.monotonic_ns()
        if remaining <= 0:
            return {**observed, "timedOut": True}
        # Poll from this client so the broker can still accept steering and cancellation.
        time.sleep(min(NS_PER_SECOND // 2, remaining) / NS_PER_SECOND)


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path, help="private state directory created with mktemp -d")
    commands = parser.add_subparsers(dest="action", required=True)
    start = commands.add_parser("start")
    start.add_argument("--cwd", type=Path, default=Path.cwd())
    start.add_argument("--sandbox", choices=("read-only", "workspace-write"), default="read-only")
    start.add_argument("--model", help="Codex model ID to require for this thread")
    start.add_argument("--effort", help="reasoning effort value supported by the selected model")
    steer = commands.add_parser("steer")
    steer.add_argument("turn", help="expected active turn ID from status")
    for command in (start, commands.add_parser("send"), steer):
        command.add_argument("prompt", help="text to send, or - to read standard input")
    commands.add_parser("interrupt").add_argument("turn", help="active turn ID from status")
    for action in ("status", "attach", "close"):
        commands.add_parser(action)
    wait = commands.add_parser("wait", help="wait for one accepted turn")
    wait.add_argument("--turn", required=True, help="turn ID returned by start or send")
    wait.add_argument("--timeout", type=int, default=45, metavar="SECONDS",
                      help="positive total wait in seconds (default: %(default)s)")
    history = commands.add_parser("history")
    history.add_argument("--turn", help="list items from this turn instead of listing turns")
    history.add_argument("--type", choices=ITEM_TYPES, action="append")
    history.add_argument("--query", help="case-insensitive substring of item text")
    history.add_argument("--full", action="store_true", help="return full text for selected items")
    history.add_argument("--limit", type=int, default=10, choices=range(1, 51), metavar="1-50")
    history.add_argument("--cursor", help="opaque nextCursor from the preceding page")
    args = parser.parse_args(argv)
    if args.action == "wait" and args.timeout <= 0:
        wait.error("--timeout must be a positive number of seconds")
    request = vars(args).copy()
    state = request.pop("state").resolve()
    info = state.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        parser.error("state must be a directory owned by you with mode 0700")
    if len(os.fsencode(state / "control.sock")) >= 100:
        parser.error("state path is too long for a Unix socket. Use a shorter writable path")
    if args.action == "attach" and not (state / "thread.json").is_file():
        parser.error("state has no saved thread. Use start")
    if args.action == "start":
        request["cwd"] = str(args.cwd.resolve(strict=True))
    if args.action == "history" and not args.turn and (args.type or args.query or args.full):
        parser.error("--type, --query, and --full require --turn")
    if request.get("prompt") == "-":
        request["prompt"] = sys.stdin.read()
    if "prompt" in request and not request["prompt"].strip():
        parser.error("prompt must contain text")
    if args.action == "wait":
        print(json.dumps(wait_for_turn(state, args.turn, args.timeout), ensure_ascii=False))
        return

    result = exchange(state, request, start=args.action in ("start", "attach"))
    if args.action == "close":
        # Leave time for shutdown before an immediate reattach.
        deadline = time.monotonic() + 15
        with (state / "broker.lock").open("a") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Close acknowledged. Controller shutdown is still pending") from None
                    time.sleep(0.1)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "_serve":
            serve(Path(sys.argv[2]), int(sys.argv[3]))
        else:
            cli(sys.argv[1:])
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(str(error))
