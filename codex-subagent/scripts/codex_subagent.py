"""Keep a Codex App Server connected between independent shell calls."""

import argparse
from collections import OrderedDict
from contextlib import suppress
import fcntl
import json
import math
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
from uuid import uuid4


TIMEOUT = 45
NS_PER_SECOND = 1_000_000_000
ITEM_TYPES = ("userMessage", "agentMessage", "plan", "commandExecution",
              "fileChange", "mcpToolCall", "contextCompaction", "enteredReviewMode", "exitedReviewMode")
SLASH_ACTIONS = {
    "compact": ["compact"],
    "mcp": ["mcp"],
    "model": ["models", "start --model ID"],
    "new": ["start (use a fresh state directory)"],
    "permissions": ["permissions", "start --permission-preset NAME", "select-permissions NAME"],
    "rename": ["rename NAME"],
    "review": ["review --uncommitted", "review --base BRANCH", "review --commit SHA"],
    "skills": ["skills", "send --skill NAME"],
    "status": ["status", "context"],
    "usage": ["usage", "rate-limits"],
}
READ_METHODS = {"models": "model/list", "mcp": "mcpServerStatus/list",
                "usage": "account/usage/read", "rate-limits": "account/rateLimits/read"}
CONFIGURATION_FIELDS = ("model", "modelProvider", "reasoningEffort")
SANDBOX_TYPES = {"read-only": "readOnly", "workspace-write": "workspaceWrite",
                 "danger-full-access": "dangerFullAccess"}
PROFILE_SANDBOXES = {":read-only": "read-only", ":workspace": "workspace-write",
                     ":danger-full-access": "danger-full-access"}
APPROVAL_POLICIES = ("never", "on-request")
MCP_ELICITATION = "mcpServer/elicitation/request"
APPROVAL_METHODS = ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                    "item/permissions/requestApproval")


def form_response(schema, decision, content):
    if decision in ("decline", "cancel") and content is None:
        return {"action": decision}
    if decision != "accept" or not isinstance(content, dict):
        raise ValueError("Only accept takes content and requires an explicit JSON object")
    fields = schema.get("properties", {})
    if not isinstance(fields, dict) or not set(content) <= fields.keys():
        raise ValueError("Unexpected form fields")
    required = schema.get("required") or []
    if not isinstance(required, list) or not all(isinstance(key, str) and key in content for key in required):
        raise ValueError("Missing required form fields")
    for key, value in content.items():
        field = fields[key]
        kind = field.get("type") if isinstance(field, dict) else None
        if kind == "string":
            choices = field.get("enum")
            valid = isinstance(value, str) and (choices is None or isinstance(choices, list) and value in choices)
            options = field.get("oneOf")
            if options is not None:
                valid = valid and isinstance(options, list) and any(
                    isinstance(item, dict) and item.get("const") == value for item in options
                )
        elif kind == "boolean":
            valid = isinstance(value, bool)
        elif kind in ("integer", "number"):
            valid = type(value) is int or (kind == "number" and isinstance(value, float) and math.isfinite(value))
        elif kind == "array":
            items = field.get("items") or {}
            if not isinstance(items, dict):
                raise ValueError("Invalid multi-select schema")
            choices = items.get("enum")
            if choices is None and isinstance(items.get("anyOf"), list):
                choices = [item.get("const") for item in items["anyOf"] if isinstance(item, dict)]
            valid = isinstance(value, list) and isinstance(choices, list) and all(
                isinstance(v, str) and v in choices for v in value
            )
        else:
            valid = False
        if not valid:
            raise ValueError(f"Invalid value for form field {key!r}")
    return {"action": decision, "content": content}


def preview(text):
    return text if len(text) <= 800 else text[:799] + "…"


def item_text(item):
    if item["type"] == "userMessage":
        return "\n".join(part["text"] for part in item.get("content", [])
                         if part["type"] == "text")
    return item.get("text") or item.get("command") or item.get("name") or item.get("review") or ""


def item_summary(item, full=False):
    fields = ("id", "type", "status", "phase", "server", "tool")
    result = {key: item[key] for key in fields if item.get(key) is not None}
    if text := item_text(item):
        result["text"] = text if full else preview(text)
    if item["type"] == "fileChange":
        changes = item.get("changes", [])
        result["changes"] = changes if full else [{"path": change["path"], "kind": change["kind"]}
                                                  for change in changes]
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


def permission_preset(permissions):
    if "profile" in permissions and permissions["profile"] not in PROFILE_SANDBOXES:
        return "profile:" + permissions["profile"]
    if (permissions.get("approvalsReviewer") == "auto_review" and permissions.get("sandbox") == "workspace-write"
            and permissions.get("approvalPolicy") == "on-request"):
        return "auto"
    return permissions.get("sandbox")


def permission_params(permissions):
    if "profile" not in permissions:
        return permissions
    return {"permissions": permissions["profile"], "approvalPolicy": permissions["approvalPolicy"],
            "approvalsReviewer": permissions["approvalsReviewer"]}


def reported_permissions(response):
    actual = {key: response.get(key) for key in ("approvalPolicy", "approvalsReviewer")}
    sandbox = (response.get("sandbox") or response.get("sandboxPolicy") or {}).get("type")
    actual["sandbox"] = next((name for name, kind in SANDBOX_TYPES.items() if kind == sandbox), sandbox)
    if profile := response.get("activePermissionProfile"):
        actual["profile"] = profile["id"]
    return actual


def check_permissions(actual, expected):
    for key, requested in expected.items():
        if actual.get(key) != requested:
            raise RuntimeError(f"Codex reported {key}={actual.get(key)!r}, expected {requested!r}")


class AppServer:
    def __init__(self, notify, on_request):
        self.process = subprocess.Popen(
            ["codex", "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True, encoding="utf-8",
        )
        self.responses = queue.Queue()
        self.writer = threading.Lock()
        self.request_id = 0
        self.notify = notify
        self.on_request = on_request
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
                    if not self.on_request(message):
                        self.write({"id": message["id"], "error": {
                            "code": -32601, "message": "This interactive request is not enabled or supported",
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
        self.cwd = None
        self.configuration = None
        self.permissions = {}
        self.observed_permissions = None
        self.settings_updated = threading.Event()
        self.pending_approvals = {}
        self.pending_forms = {}
        self.turn = None
        self.review_turn_id = None
        self.context_usage = None
        self.turn_started = threading.Event()
        self.progress = OrderedDict()
        self.events_lock = threading.Lock()
        self.closed = False

    def initialize_server(self):
        self.rpc.call("initialize", {
            "clientInfo": {"name": "codex_subagent_skill", "version": "1.0"},
            "capabilities": {"experimentalApi": True},
        })
        self.rpc.write({"method": "initialized"})

    def initialize(self):
        self.initialize_server()
        if self.record_path.exists():
            saved = json.loads(self.record_path.read_text())
            if saved["codexHome"] != codex_home():
                raise RuntimeError("Attach using the same CODEX_HOME as the original session")
            self.thread_id = saved["threadId"]
            self.cwd = saved["cwd"]
            expected = saved.get("configuration", {})
            if not saved.get("sandbox") and not saved.get("profile"):
                raise RuntimeError("Saved thread is missing its sandbox or permission profile")
            self.permissions = {"approvalPolicy": saved.get("approvalPolicy", "never"),
                                "approvalsReviewer": saved.get("approvalsReviewer", "user"),
                                **{key: saved[key] for key in ("sandbox", "profile") if key in saved}}
            resumed = self.rpc.call("thread/resume", {
                "threadId": self.thread_id, "cwd": self.cwd, "excludeTurns": True,
                **permission_params(self.permissions),
                **configuration_params(expected),
            })
            self.observed_permissions = reported_permissions(resumed)
            check_permissions(self.observed_permissions, self.permissions)
            self.configuration = confirmed_configuration(resumed, expected)
            page = self.rpc.call("thread/turns/list", {
                "threadId": self.thread_id, "limit": 1, "itemsView": "notLoaded",
            })
            with self.events_lock:
                if self.turn is None and page["data"]:
                    self.turn = turn_summary(page["data"][0])
                    if self.turn["status"] == "inProgress" and resumed["thread"]["status"]["type"] == "idle":
                        self.turn["status"] = "unknown"

    def permission_options(self, cwd):
        requirements = self.rpc.call("configRequirements/read", None).get("requirements") or {}
        reviewers = requirements.get("allowedApprovalsReviewers")
        policies = requirements.get("allowedApprovalPolicies")
        allowed = [p for p in APPROVAL_POLICIES if policies is None or p in policies]
        sandboxes = requirements.get("allowedSandboxModes")
        options = []
        params = {"cwd": cwd}
        while True:
            page = self.rpc.call("permissionProfile/list", params)
            for profile in page["data"]:
                if not profile["allowed"]:
                    continue
                name = profile["id"]
                sandbox = PROFILE_SANDBOXES.get(name)
                if sandbox and sandboxes is not None and sandbox not in sandboxes:
                    continue
                option = {"profile": name, "description": profile.get("description")}
                if sandbox:
                    option["sandbox"] = sandbox
                if allowed and (reviewers is None or "user" in reviewers):
                    options.append({**option, "value": sandbox or "profile:" + name,
                                    "approvalPolicies": allowed, "approvalsReviewer": "user"})
                if (sandbox == "workspace-write" and "on-request" in allowed
                        and (reviewers is None or "auto_review" in reviewers)):
                    options.append({**option, "value": "auto", "approvalPolicies": ["on-request"],
                                    "approvalsReviewer": "auto_review"})
            if not page.get("nextCursor"):
                return options
            params = {"cwd": cwd, "cursor": page["nextCursor"]}

    def resolve_preset(self, cwd, preset, policy):
        for option in self.permission_options(cwd):
            if option["value"] == preset:
                policy = policy or ("on-request" if preset == "auto" else "never")
                if policy not in option["approvalPolicies"]:
                    raise RuntimeError(f"{preset} does not allow approval policy {policy}. Run permissions")
                selected = {k: option[k] for k in ("profile", "sandbox", "approvalsReviewer") if k in option}
                return {**selected, "approvalPolicy": policy}
        raise RuntimeError(f"Permission preset {preset!r} is unavailable. Run permissions")

    def save_thread(self):
        tmp = self.record_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "cwd": self.cwd, **self.permissions, "threadId": self.thread_id,
            "codexHome": codex_home(), "configuration": self.configuration,
        }))
        tmp.replace(self.record_path)

    def select_permissions(self, permissions):
        # A no-op update need not produce a settings notification.
        with self.events_lock:
            current = self.observed_permissions or self.permissions
            self.settings_updated.clear()
        try:
            if any(current.get(key) != value for key, value in permissions.items()):
                self.rpc.call("thread/settings/update", {"threadId": self.thread_id, **permission_params(permissions)})
                if not self.settings_updated.wait(timeout=5):
                    raise RuntimeError("Codex did not confirm the permission change. Use attach")
            with self.events_lock:
                current = self.observed_permissions or self.permissions
                check_permissions(current, permissions)
                self.permissions = permissions
            self.save_thread()
        except (RuntimeError, OSError):
            # Keep the last confirmed record for attach if the RPC outcome is uncertain.
            self.closed = True
            raise
        return {"threadId": self.thread_id, "permissionPreset": permission_preset(permissions),
                "permissions": current}

    def on_elicitation(self, wire_id, params):
        schema = params.get("requestedSchema")
        with self.events_lock:
            active = self.turn and self.turn["status"] == "inProgress"
            turn_id = params.get("turnId")
            if turn_id is None and active:
                turn_id = self.turn["id"]
            if (self.permissions.get("approvalPolicy") != "on-request" or not active
                    or turn_id != self.turn["id"] or params.get("mode") != "form"
                    or not isinstance(schema, dict) or schema.get("type") != "object"
                    or not isinstance(schema.get("properties"), dict)):
                self.rpc.write({"id": wire_id, "result": {"action": "decline"}})
                return True
            key = str(uuid4())
            entry = {"id": key, "method": MCP_ELICITATION, "threadId": self.thread_id, "turnId": turn_id,
                     "serverName": params.get("serverName"), "message": params.get("message")}
            meta = params.get("_meta")
            # Codex asks for one tool invocation using an empty form. Never echo persistence metadata.
            if isinstance(meta, dict) and "codex_approval_kind" in meta:
                if (meta["codex_approval_kind"] != "mcp_tool_call" or not meta.get("tool_name")
                        or schema["properties"] or schema.get("required")):
                    self.rpc.write({"id": wire_id, "result": {"action": "decline"}})
                    return True
                entry.update(kind="mcp_tool_call", tool=meta.get("tool_name"), arguments=meta.get("tool_params"))
                self.pending_approvals[key] = (wire_id, entry)
            else:
                self.pending_forms[key] = (wire_id, {**entry, "requestedSchema": schema})
        return True

    def on_request(self, message):
        method, params = message["method"], message.get("params") or {}
        if not self.thread_id or params.get("threadId") != self.thread_id:
            return False
        if method == MCP_ELICITATION:
            return self.on_elicitation(message["id"], params)
        if (method not in APPROVAL_METHODS or self.permissions.get("approvalPolicy") != "on-request"
                or not params.get("turnId")):
            return False
        fields = ("threadId", "turnId", "itemId", "command", "commandActions", "cwd", "reason",
                  "kind", "grantRoot", "networkApprovalContext", "additionalPermissions",
                  "permissions", "availableDecisions")
        approval_id = str(uuid4())
        approval = {"id": approval_id, "method": method,
                    **{key: params[key] for key in fields if key in params}}
        with self.events_lock:
            if method == "item/fileChange/requestApproval":
                item = self.progress.get(params.get("itemId"), {})
                if "changes" in item:
                    approval["changes"] = item["changes"]
            self.pending_approvals[approval_id] = (message["id"], approval)
        return True

    def answer_form(self, form_id, decision, content):
        with self.events_lock:
            pending = self.pending_forms.get(form_id)
            if not pending:
                raise RuntimeError("Form is no longer pending. Check status")
            wire_id, form = pending
            if not self.turn or self.turn["status"] != "inProgress" or form["turnId"] != self.turn["id"]:
                del self.pending_forms[form_id]
                raise RuntimeError("Form is no longer pending. Check status")
            result = form_response(form["requestedSchema"], decision, content)
            self.rpc.write({"id": wire_id, "result": result})
            del self.pending_forms[form_id]
        return {"formId": form_id, "decision": decision}

    def answer_approval(self, approval_id, decision):
        with self.events_lock:
            pending = self.pending_approvals.get(approval_id)
            if not pending:
                raise RuntimeError("Approval is no longer pending. Check status")
            wire_id, approval = pending
            if decision not in ("allow", "deny"):
                raise RuntimeError("Decision must be allow or deny")
            if approval["method"] == MCP_ELICITATION:
                result = {"action": "accept", "content": {}} if decision == "allow" else {"action": "decline"}
            elif approval["method"] == "item/permissions/requestApproval":
                result = {"permissions": approval["permissions"] if decision == "allow" else {}, "scope": "turn"}
            else:
                choice = "accept" if decision == "allow" else "decline"
                available = approval.get("availableDecisions")
                if available is not None and choice not in available:
                    if decision == "deny" and "cancel" in available:
                        choice = "cancel"
                    else:
                        raise RuntimeError(f"Codex did not offer a one-time {decision} decision")
                result = {"decision": choice}
            self.rpc.write({"id": wire_id, "result": result})
            del self.pending_approvals[approval_id]
        return {"approvalId": approval_id, "decision": decision}

    def notify(self, method, params):
        if params.get("threadId") != self.thread_id:
            return
        with self.events_lock:
            if method == "thread/settings/updated":
                self.observed_permissions = reported_permissions(params["threadSettings"])
                self.settings_updated.set()
                return
            if method == "thread/tokenUsage/updated":
                usage = params["tokenUsage"]
                used = usage["last"]["totalTokens"]
                window = usage.get("modelContextWindow")
                self.context_usage = {
                    "turnId": params["turnId"], "usedTokens": used, "contextWindow": window,
                    "percentUsed": round(100 * used / window, 2) if window else None,
                }
                return
            if method == "serverRequest/resolved":
                for pending in (self.pending_approvals, self.pending_forms):
                    for key, (wire_id, _) in list(pending.items()):
                        if wire_id == params["requestId"]:
                            del pending[key]
                return
            if method in ("turn/started", "turn/completed"):
                turn = turn_summary(params["turn"])
                if self.review_turn_id and turn["id"] != self.review_turn_id:
                    # The inline review can report an internal start under a separate ID.
                    return
                if method == "turn/started":
                    if self.turn and self.turn["id"] != turn["id"]:
                        self.clear_requests(self.turn["id"])
                    self.progress.clear()
                self.turn = turn
                self.turn_started.set()
                if method == "turn/completed":
                    self.review_turn_id = None
                    self.clear_requests(turn["id"])
                return
            if method == "item/started" and params["item"]["type"] == "enteredReviewMode":
                self.review_turn_id = params["turnId"]
                if not self.turn or self.turn["id"] != self.review_turn_id:
                    self.turn = {"id": self.review_turn_id, "status": "inProgress"}
                    self.progress.clear()
            if not self.turn or params.get("turnId") != self.turn["id"]:
                return
            if method in ("item/started", "item/completed"):
                item = params["item"]
                if method == "item/completed" and item["type"] == "contextCompaction":
                    self.context_usage = None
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

    def clear_requests(self, turn_id):
        for pending in (self.pending_approvals, self.pending_forms):
            for key, (_, entry) in list(pending.items()):
                if entry["turnId"] == turn_id:
                    del pending[key]

    def status(self):
        with self.events_lock:
            permissions = self.observed_permissions or self.permissions
            return {"threadId": self.thread_id, "configuration": self.configuration, "turn": self.turn,
                    "permissions": permissions, "permissionPreset": permission_preset(permissions),
                    "requestedPreset": permission_preset(self.permissions),
                    "pendingApprovals": [approval for _, approval in self.pending_approvals.values()],
                    "pendingForms": [form for _, form in self.pending_forms.values()],
                    "progress": list(self.progress.values())}

    def skills(self, cwd):
        result = self.rpc.call("skills/list", {"cwds": [cwd]})
        if len(result["data"]) != 1:
            raise RuntimeError(f"Codex did not return a skill catalog for {cwd}")
        return result["data"][0]

    def prompt_input(self, request, cwd):
        prompt = request["prompt"]
        names = list(dict.fromkeys(request.get("skill") or []))
        if not names:
            return text_input(prompt)
        available = self.skills(cwd)["skills"]
        items = []
        for name in names:
            paths = {s["path"] for s in available if s["name"] == name and s["enabled"]}
            if len(paths) != 1:
                raise RuntimeError(f"Expected one enabled Codex skill named {name!r}, found {len(paths)}. Run skills")
            items.append({"type": "skill", "name": name, "path": paths.pop()})
        markers = " ".join(f"${name}" for name in names)
        return [*text_input(f"{markers}\n{prompt}"), *items]

    def start_turn(self, turn_input):
        response = self.rpc.call("turn/start", {"threadId": self.thread_id, "input": turn_input})
        return self.observe_turn(response["turn"])

    def observe_turn(self, turn, review=False):
        turn = turn_summary(turn)
        with self.events_lock:
            # A notification can arrive before the RPC response.
            if not self.turn or self.turn["id"] != turn["id"]:
                self.progress.clear()
                self.turn = turn
            if review and self.turn["status"] == "inProgress":
                self.review_turn_id = turn["id"]
        return {"threadId": self.thread_id, "configuration": self.configuration, "turn": turn,
                "permissions": self.observed_permissions or self.permissions,
                "permissionPreset": permission_preset(self.permissions)}

    def compact(self, previous):
        self.turn_started.clear()
        self.rpc.call("thread/compact/start", {"threadId": self.thread_id})
        self.turn_started.wait(timeout=5)
        turn = self.status()["turn"]
        if not turn or (previous and turn["id"] == previous["id"]):
            raise RuntimeError("Compaction accepted but no new turn was observed. Check status and history before retrying")
        return {"threadId": self.thread_id, "turn": turn}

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
            if request.get("permission_preset") is not None:
                try:
                    permissions = self.resolve_preset(request["cwd"], request["permission_preset"],
                                                      request.get("approval_policy"))
                except (RuntimeError, OSError):
                    self.closed = True
                    raise
            else:
                auto_review = request.get("approve_for_me", False)
                permissions = {
                    "sandbox": request.get("sandbox") or ("workspace-write" if auto_review else "read-only"),
                    "approvalPolicy": "on-request" if auto_review else request.get("approval_policy") or "never",
                    "approvalsReviewer": "auto_review" if auto_review else "user",
                }
            settings = {"cwd": request["cwd"], **permission_params(permissions)}
            turn_input = self.prompt_input(request, settings["cwd"])
            expected = {"model": request.get("model"), "reasoningEffort": request.get("effort")}
            configuration_overrides = configuration_params(expected)
            if expected["model"] is not None:
                configuration_overrides["allowProviderModelFallback"] = False
            response = self.rpc.call("thread/start", {**settings, **configuration_overrides})
            observed = reported_permissions(response)
            check_permissions(observed, permissions)
            configuration = confirmed_configuration(response, expected)
            self.thread_id = response["thread"]["id"]
            self.cwd = settings["cwd"]
            self.configuration = configuration
            self.permissions = permissions
            self.observed_permissions = observed
            self.save_thread()
            return self.start_turn(turn_input)
        if not self.thread_id:
            raise RuntimeError("No thread yet. Use start")
        current = self.status()
        if action in ("status", "attach"):
            return current
        if action == "permissions":
            return {"threadId": self.thread_id, "permissions": current["permissions"],
                    "permissionPreset": current["permissionPreset"], "requestedPreset": current["requestedPreset"],
                    "options": self.permission_options(self.cwd)}
        if action == "context":
            with self.events_lock:
                return {"threadId": self.thread_id, "context": self.context_usage}
        if action == "skills":
            return {"threadId": self.thread_id, **self.skills(self.cwd)}
        if action in READ_METHODS:
            params = {key: request[key] for key in ("limit", "cursor") if request.get(key) is not None}
            if action == "mcp":
                params.update(threadId=self.thread_id, detail="toolsAndAuthOnly")
            if action == "models" and self.configuration.get("modelProvider"):
                params["modelProvider"] = self.configuration["modelProvider"]
            return self.rpc.call(READ_METHODS[action], params or None)
        if action == "rename":
            return self.rpc.call("thread/name/set", {"threadId": self.thread_id, "name": request["name"]})
        if action == "turn-status":
            turn = self.turn_status(request["turn"])
            pending = [approval for approval in current["pendingApprovals"] if approval.get("turnId") == turn["id"]]
            forms = [form for form in current["pendingForms"] if form["turnId"] == turn["id"]]
            return {"threadId": self.thread_id, "turn": turn, "pendingApprovals": pending, "pendingForms": forms}
        if action == "respond-form":
            return self.answer_form(request["form"], request["decision"], request.get("content"))
        if action == "approve":
            return self.answer_approval(request["approval"], request["decision"])
        if action == "history":
            return self.history(request)
        active = current["turn"] and current["turn"]["status"] == "inProgress"
        if action in ("send", "close", "compact", "review", "select-permissions") and active:
            raise RuntimeError("A turn is active. Wait, steer, or interrupt it first")
        if action == "select-permissions":
            if current["pendingApprovals"] or current["pendingForms"]:
                raise RuntimeError("An approval or form is pending. Check status")
            permissions = self.resolve_preset(self.cwd, request["preset"], request.get("approval_policy"))
            return self.select_permissions(permissions)
        if action in ("send", "review", "compact", "steer"):
            check_permissions(current["permissions"], self.permissions)
        if action == "send":
            return self.start_turn(self.prompt_input(request, self.cwd))
        if action == "compact":
            return self.compact(current["turn"])
        if action == "review":
            response = self.rpc.call("review/start", {"threadId": self.thread_id, "target": request["target"]})
            return self.observe_turn(response["turn"], review=True)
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
        with self.events_lock:
            self.clear_requests(request["turn"])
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
        broker.rpc = AppServer(broker.notify, broker.on_request)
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
        if observed.get("pendingForms"):
            return {**observed, "timedOut": False, "reason": "form-required"}
        if observed.get("pendingApprovals"):
            return {**observed, "timedOut": False, "reason": "approval-required"}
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
    access = start.add_mutually_exclusive_group()
    access.add_argument("--sandbox", choices=SANDBOX_TYPES, help="defaults to read-only")
    access.add_argument("--permission-preset", help="value from permissions, including auto for automatic review")
    approval_mode = start.add_mutually_exclusive_group()
    approval_mode.add_argument("--approval-policy", choices=APPROVAL_POLICIES, help="default: never, on-request for auto")
    approval_mode.add_argument("--approve-for-me", action="store_true",
                               help="use Codex automatic review with workspace-write")
    start.add_argument("--model", help="Codex model ID to require for this thread")
    start.add_argument("--effort", help="reasoning effort value supported by the selected model")
    steer = commands.add_parser("steer")
    steer.add_argument("turn", help="expected active turn ID from status")
    send = commands.add_parser("send")
    for command in (start, send):
        command.add_argument("--skill", action="append", metavar="NAME", help="explicitly load an enabled Codex skill")
    for command in (start, send, steer):
        command.add_argument("prompt", help="text to send, or - to read standard input")
    commands.add_parser("interrupt").add_argument("turn", help="active turn ID from status")
    form = commands.add_parser("respond-form", help="answer a pending form with the user's decision")
    form.add_argument("form", help="form ID returned by wait or status")
    form.add_argument("decision", choices=("accept", "decline", "cancel"))
    form.add_argument("content", nargs="?", help="JSON object for accept, or - to read it from stdin")
    approve = commands.add_parser("approve", help="answer an exact pending approval")
    approve.add_argument("approval", help="approval ID returned by wait or status")
    approve.add_argument("decision", choices=("allow", "deny"))
    for action in ("status", "attach", "close"):
        commands.add_parser(action)
    permissions = commands.add_parser("permissions", help="list available presets and current thread permissions")
    permissions.add_argument("--cwd", type=Path, help="workspace for discovery before start")
    select = commands.add_parser("select-permissions", help="choose a preset while idle")
    select.add_argument("preset", help="value returned by permissions")
    select.add_argument("--approval-policy", choices=APPROVAL_POLICIES, help="default: never, on-request for auto")
    commands.add_parser("context", help="show the latest App Server context usage sample")
    commands.add_parser("skills", help="list skills discovered for this thread's workspace")
    commands.add_parser("compact", help="start native compaction in the idle thread")
    commands.add_parser("commands", help="list terminal commands with a corresponding controller action")
    for action, help_text in (("models", "list models available from this thread's provider"),
                              ("mcp", "list this thread's MCP servers and tools")):
        lookup = commands.add_parser(action, help=help_text)
        lookup.add_argument("--cursor", help="opaque nextCursor from the preceding page")
        lookup.add_argument("--limit", type=int, choices=range(1, 101), metavar="1-100")
    commands.add_parser("usage", help="read ChatGPT account token activity")
    commands.add_parser("rate-limits", help="read ChatGPT account quota windows")
    commands.add_parser("rename", help="rename the current Codex thread").add_argument("name")
    review = commands.add_parser("review", help="start a native review in the idle thread")
    target = review.add_mutually_exclusive_group(required=True)
    target.add_argument("--uncommitted", action="store_true", help="review working-tree changes")
    target.add_argument("--base", metavar="BRANCH", help="review changes from a base branch")
    target.add_argument("--commit", metavar="SHA", help="review changes in one commit")
    wait = commands.add_parser("wait", help="wait for one accepted turn")
    wait.add_argument("--turn", required=True, help="turn ID returned by start, send, compact, or review")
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
    if args.action == "respond-form":
        if (args.decision == "accept") != (args.content is not None):
            form.error("provide a JSON object for accept only")
        if args.content is not None:
            args.content = json.loads(sys.stdin.read() if args.content == "-" else args.content)
    if args.action == "commands":
        print(json.dumps({"commands": [{"name": name, "actions": actions} for name, actions in SLASH_ACTIONS.items()]}))
        return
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
    if args.action == "permissions":
        if not (state / "thread.json").is_file():
            cwd = str((args.cwd or Path.cwd()).resolve(strict=True))
            broker = Broker(state)
            broker.rpc = AppServer(broker.notify, broker.on_request)
            try:
                broker.initialize_server()
                print(json.dumps({"options": broker.permission_options(cwd)}))
            finally:
                broker.rpc.close()
            return
        if request.pop("cwd") is not None:
            permissions.error("--cwd only applies before start")
    if args.action == "start":
        if args.approve_for_me and args.permission_preset is not None:
            start.error("--permission-preset cannot be combined with --approve-for-me")
        if args.approve_for_me and args.sandbox not in (None, "workspace-write"):
            start.error("--approve-for-me requires workspace-write")
        request["cwd"] = str(args.cwd.resolve(strict=True))
    if args.action in ("start", "select-permissions"):
        preset = args.permission_preset if args.action == "start" else args.preset
        if preset == "auto" and args.approval_policy == "never":
            parser.error("auto requires --approval-policy on-request")
    if args.action == "review":
        if args.base is not None:
            request["target"] = {"type": "baseBranch", "branch": args.base}
        elif args.commit is not None:
            request["target"] = {"type": "commit", "sha": args.commit}
        else:
            request["target"] = {"type": "uncommittedChanges"}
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
