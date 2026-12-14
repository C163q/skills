"""Keep an Antigravity ACP server connected between independent shell calls."""

import argparse
from collections import OrderedDict
from contextlib import suppress
import fcntl
import json
import math
import os
from pathlib import Path
import queue
import re
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time
from uuid import uuid4


TIMEOUT = 45
SESSION_TIMEOUT = 150
# Initialize, create/resume, then configure mode, model and effort.
STARTUP_TIMEOUT = SESSION_TIMEOUT + 4 * TIMEOUT + 5
NS_PER_SECOND = 1_000_000_000
MODES = ("plan", "default", "accept-edits", "auto")
EFFORTS = ("low", "medium", "high", "xhigh")
ITEM_TYPES = ("user", "assistant", "thinking", "tool_call", "tool_result", "system", "checkpoint")
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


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


def preview(text, limit=800):
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def extract_user_text(raw):
    if not isinstance(raw, str):
        return ""
    match = USER_REQUEST_RE.search(raw)
    return match.group(1) if match else raw


def resolve_app_data_dir(app_data_dir=None, gemini_dir=None):
    gemini = Path(gemini_dir) if gemini_dir else Path.home() / ".gemini"
    if not gemini.is_absolute():
        gemini = Path.home() / gemini
    if not app_data_dir:
        return (gemini / "antigravity-cli").resolve()
    app_path = Path(app_data_dir)
    if app_path.is_absolute():
        return app_path.resolve()
    return (gemini / app_path).resolve()


def transcript_paths(app_data_dir, session_id):
    logs = Path(app_data_dir) / "brain" / session_id / ".system_generated" / "logs"
    return logs / "transcript_full.jsonl", logs / "transcript.jsonl"


def read_transcript_records(app_data_dir, session_id):
    full_path, compact_path = transcript_paths(app_data_dir, session_id)
    path = full_path if full_path.is_file() else compact_path
    if not path.is_file():
        return []
    records = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            with suppress(ValueError):
                records.append(json.loads(line))
    return records


def record_to_items(record):
    step = record.get("step_index")
    created_at = record.get("created_at")
    rtype = record.get("type")
    items = []
    if rtype == "USER_INPUT":
        text = extract_user_text(record.get("content", ""))
        items.append({"step": step, "type": "user", "createdAt": created_at, "text": text})
    elif rtype == "PLANNER_RESPONSE":
        if thinking := record.get("thinking"):
            items.append({"step": step, "type": "thinking", "createdAt": created_at, "text": thinking})
        for call in record.get("tool_calls") or []:
            name = call.get("name", "")
            args = call.get("args")
            args_text = json.dumps(args, ensure_ascii=False) if args is not None else ""
            items.append({
                "step": step,
                "type": "tool_call",
                "tool": name,
                "createdAt": created_at,
                "text": args_text,
            })
        if content := record.get("content"):
            items.append({
                "step": step,
                "type": "assistant",
                "model": record.get("model"),
                "createdAt": created_at,
                "text": content,
            })
    elif rtype == "GENERIC":
        items.append({
            "step": step,
            "type": "tool_result",
            "status": record.get("status"),
            "createdAt": created_at,
            "text": record.get("content", ""),
        })
    elif rtype in ("SYSTEM_MESSAGE", "CHECKPOINT"):
        items.append({
            "step": step,
            "type": "checkpoint" if rtype == "CHECKPOINT" else "system",
            "createdAt": created_at,
            "text": record.get("content", ""),
        })
    return items


def group_turns(records, recorded_turns):
    """Map transcript records into 1-based turns, honoring recorded start boundaries."""
    if not records:
        return []
    boundaries = []
    if recorded_turns:
        seen = set()
        for entry in sorted(recorded_turns, key=lambda row: row["id"]):
            start_idx = entry.get("startIndex", 0)
            if entry["id"] not in seen:
                seen.add(entry["id"])
                boundaries.append((entry["id"], start_idx))

    turns = []
    if boundaries:
        for pos, (turn_id, start_idx) in enumerate(boundaries):
            end_idx = boundaries[pos + 1][1] if pos + 1 < len(boundaries) else len(records)
            slice_records = records[start_idx:end_idx]
            if slice_records:
                turns.append({"id": turn_id, "records": slice_records})
        covered_end = boundaries[-1][1]
        if covered_end > len(records):
            pass
    else:
        # Fallback when attaching to a session without recorded turn boundaries:
        # start a new turn on USER_INPUT when no turn is open or after a final PLANNER_RESPONSE.
        current = None
        next_id = 1
        last_was_final = False
        for rec in records:
            rtype = rec.get("type")
            if rtype == "USER_INPUT" and (current is None or last_was_final):
                current = {"id": next_id, "records": []}
                turns.append(current)
                next_id += 1
                last_was_final = False
            if current is None:
                current = {"id": next_id, "records": []}
                turns.append(current)
                next_id += 1
            current["records"].append(rec)
            if rtype == "PLANNER_RESPONSE" and not rec.get("tool_calls"):
                last_was_final = True
            elif rtype == "PLANNER_RESPONSE" and rec.get("tool_calls"):
                last_was_final = False
    return turns


def atomic_write_json(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class AcpProcess:
    def __init__(self, extra_args, cwd, on_notify, on_prompt_response, on_permission, on_form, on_exit):
        cmd = ["agy", "acp", "--stdio"] + extra_args
        self.process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=cwd,
            env={**os.environ, "PWD": cwd},
        )
        self.writer = threading.Lock()
        self.pending_lock = threading.Lock()
        self.pending = {}
        self.prompt_ids = set()
        self.request_id = 0
        self.on_notify = on_notify
        self.on_prompt_response = on_prompt_response
        self.on_permission = on_permission
        self.on_form = on_form
        self.on_exit = on_exit
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def write(self, message):
        with self.writer:
            self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.process.stdin.flush()

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.write(msg)

    def send_prompt_async(self, params):
        with self.pending_lock:
            self.request_id += 1
            rid = self.request_id
            self.prompt_ids.add(rid)
        self.write({"jsonrpc": "2.0", "id": rid, "method": "session/prompt", "params": params})
        return rid

    def call(self, method, params=None, timeout=TIMEOUT):
        with self.pending_lock:
            self.request_id += 1
            rid = self.request_id
            slot = queue.Queue()
            self.pending[rid] = slot
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.write(msg)
        try:
            reply = slot.get(timeout=timeout)
        except queue.Empty:
            with self.pending_lock:
                self.pending.pop(rid, None)
            raise RuntimeError(f"{method} timed out. Inspect state before retrying") from None
        if reply is None:
            raise RuntimeError("ACP server stream closed. Inspect broker.log")
        if "error" in reply:
            err = reply["error"]
            detail = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"{method}: {detail}")
        return reply.get("result") or {}

    def _read(self):
        try:
            for line in self.process.stdout:
                line = line.strip()
                if not line:
                    continue
                message = json.loads(line)
                if "method" in message and "id" in message:
                    handlers = {"session/request_permission": self.on_permission, "elicitation/create": self.on_form}
                    if message["method"] in handlers:
                        result = handlers[message["method"]](message["id"], message.get("params") or {})
                        if result is not None:
                            self.write({"jsonrpc": "2.0", "id": message["id"], "result": result})
                    else:
                        self.write({
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "error": {
                                "code": -32601,
                                "message": f"Unsupported client method: {message['method']}",
                            },
                        })
                elif "method" in message:
                    self.on_notify(message["method"], message.get("params") or {})
                elif "id" in message:
                    rid = message["id"]
                    with self.pending_lock:
                        slot = self.pending.pop(rid, None)
                        is_prompt = rid in self.prompt_ids
                        if is_prompt:
                            self.prompt_ids.discard(rid)
                    if slot is not None:
                        slot.put(message)
                    elif is_prompt:
                        self.on_prompt_response(rid, message)
        except (OSError, ValueError, KeyError) as error:
            print(f"ACP event reader: {error}", file=sys.stderr, flush=True)
        finally:
            with self.pending_lock:
                for slot in self.pending.values():
                    slot.put(None)
                self.pending.clear()
            self.on_exit()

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
        self.state = state
        self.session_path = state / "session.json"
        self.turns_path = state / "turns.json"
        self.session_id = None
        self.settings = {}
        self.mode_options = []
        self.current_mode = None
        self.title = None
        self.usage_window = None
        self.command_catalogs = {}
        self.turn_seq = 0
        self.turn = None
        self.active_prompt_id = None
        self.superseded_prompt_ids = set()
        self.progress = OrderedDict()
        self.pending_approvals = {}
        self.pending_forms = {}
        self.live_agent_text = ""
        self.live_thought_text = ""
        self.recorded_turns = []
        self.events_lock = threading.Lock()
        self.rpc = None
        self.closed = False

    def _load_recorded_turns(self):
        if self.turns_path.is_file():
            with suppress(OSError, ValueError):
                self.recorded_turns = json.loads(self.turns_path.read_text(encoding="utf-8"))

    def _save_recorded_turns(self):
        atomic_write_json(self.turns_path, self.recorded_turns)

    def _save_session(self, in_progress=None, last_status=None):
        payload = dict(self.settings)
        payload["sessionId"] = self.session_id
        payload["lastTurnId"] = self.turn_seq
        if in_progress is not None:
            payload["inProgress"] = in_progress
        if last_status is not None:
            payload["lastStatus"] = last_status
        atomic_write_json(self.session_path, payload)

    def _build_acp_args(self, settings):
        args = []
        if settings.get("sandbox", True):
            args.append("--sandbox")
        if settings.get("skipPermissions", False):
            args.append("--dangerously-skip-permissions")
        for extra_dir in settings.get("addDirs") or []:
            args.extend(["--add-dir", extra_dir])
        if settings.get("appDataDirArg"):
            args.extend(["--app-data-dir", settings["appDataDirArg"]])
        if settings.get("geminiDirArg"):
            args.extend(["--gemini-dir", settings["geminiDirArg"]])
        return args

    def _set_mode(self, mode):
        if mode not in {option["value"] for option in self.mode_options}:
            raise RuntimeError(f"Antigravity does not offer mode {mode!r} for this session")
        # ACP may report a mode change before returning its empty success response.
        with self.events_lock:
            self.current_mode = None
        try:
            self.rpc.call("session/set_mode", {"sessionId": self.session_id, "modeId": mode})
            with self.events_lock:
                if self.current_mode not in (None, mode):
                    raise RuntimeError(f"Antigravity reported a different mode: {self.current_mode}")
                self.current_mode = mode
        except (RuntimeError, OSError):
            # A lost reply leaves the actual mode unknown. Reapply saved settings on attach.
            self.closed = True
            raise

    def _apply_session_config(self, session_result, settings):
        modes = (session_result.get("modes") or {}).get("availableModes")
        if modes is None:
            modes = [{"id": mode, "name": mode} for mode in MODES]
        self.mode_options = [
            {"value": mode["id"], "name": mode.get("name", mode["id"]), "description": mode.get("description")}
            for mode in modes if mode["id"] in MODES
        ]
        self._set_mode(settings["mode"])

        model = settings.get("model")
        effort = settings.get("effort")
        config_options = session_result.get("configOptions") or []
        model_values = set()
        effort_values = set()
        for opt in config_options:
            if opt.get("id") == "model":
                model_values = {o.get("value") for o in opt.get("options") or []}
            elif opt.get("id") == "thought_level":
                effort_values = {o.get("value") for o in opt.get("options") or []}

        if model:
            # Support both base model IDs ("gemini-4-carbon") and combined IDs from `agy models`
            # ("gemini-4-carbon-low") when they map onto model + thought_level config options.
            resolved_model = model
            resolved_effort = effort
            if model not in model_values and "-" in model:
                base, suffix = model.rsplit("-", 1)
                if base in model_values and suffix in effort_values:
                    resolved_model = base
                    if not resolved_effort:
                        resolved_effort = suffix
            self.rpc.call("session/set_config_option", {
                "sessionId": self.session_id, "configId": "model", "value": resolved_model,
            })
            effort = resolved_effort

        if effort:
            self.rpc.call("session/set_config_option", {
                "sessionId": self.session_id, "configId": "thought_level", "value": effort,
            })

    def _ensure_rpc(self, settings):
        if self.rpc is not None:
            return
        self.rpc = AcpProcess(
            extra_args=self._build_acp_args(settings),
            cwd=settings["cwd"],
            on_notify=self.notify,
            on_prompt_response=self.on_prompt_response,
            on_permission=self.on_permission,
            on_form=self.on_form,
            on_exit=self.on_acp_exit,
        )
        self.rpc.call("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"elicitation": {"form": {}}},
            "clientInfo": {"name": "antigravity_subagent_skill", "version": "1.0"},
        })

    def initialize_if_saved(self):
        if not self.session_path.is_file():
            return
        saved = json.loads(self.session_path.read_text(encoding="utf-8"))
        self.settings = saved
        self.session_id = saved["sessionId"]
        self._load_recorded_turns()
        self._ensure_rpc(saved)
        resumed = self.rpc.call("session/resume", {
            "sessionId": self.session_id,
            "cwd": saved["cwd"],
            "mcpServers": [],
        }, timeout=SESSION_TIMEOUT)
        self._apply_session_config(resumed, saved)
        records = read_transcript_records(saved["appDataDir"], self.session_id)
        turns = group_turns(records, self.recorded_turns)
        last_id = max(saved.get("lastTurnId") or 0, turns[-1]["id"] if turns else 0)
        self.turn_seq = last_id
        with self.events_lock:
            if last_id > 0:
                outcome = next((entry.get("outcome") for entry in reversed(self.recorded_turns)
                                if entry["id"] == last_id), None)
                status = saved.get("lastStatus") if saved.get("lastTurnId") == last_id else None
                if not status or saved.get("inProgress"):
                    status = "unknown"
                self.turn = outcome or {"id": last_id, "status": status}
        if saved.get("inProgress"):
            self._save_session(in_progress=False, last_status=self.turn["status"] if self.turn else "unknown")

    def _record_progress(self, key, value):
        self.progress[key] = value
        self.progress.move_to_end(key)
        while len(self.progress) > 12:
            self.progress.popitem(last=False)

    def on_form(self, wire_id, params):
        schema = params.get("requestedSchema")
        with self.events_lock:
            if (not self.session_id or params.get("sessionId") != self.session_id
                    or not self.turn or self.turn["status"] != "inProgress"
                    or self.settings.get("approvalPolicy") != "ask" or params.get("mode") != "form"
                    or not isinstance(schema, dict) or schema.get("type", "object") != "object"
                    or not isinstance(schema.get("properties", {}), dict)):
                return {"action": "decline"}
            key = str(uuid4())
            self.pending_forms[key] = (wire_id, {
                "id": key, "method": "elicitation/create", "sessionId": self.session_id, "turnId": self.turn["id"],
                "toolCallId": params.get("toolCallId"), "message": params.get("message"), "requestedSchema": schema,
            })
        return None

    def on_permission(self, wire_id, params):
        if not self.session_id or params.get("sessionId") != self.session_id:
            return {"outcome": {"outcome": "cancelled"}}
        options = params.get("options") or []
        allow = bool(self.settings.get("skipPermissions")) and self.settings.get("mode") != "plan"
        wanted = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
        chosen = next((opt["optionId"] for opt in options if opt.get("kind") in wanted), None)
        with self.events_lock:
            tool_call = params.get("toolCall") or {}
            if self.settings.get("approvalPolicy") == "ask" and self.turn and self.turn["status"] == "inProgress":
                approval_id = str(uuid4())
                self.pending_approvals[approval_id] = (wire_id, {
                    "id": approval_id, "sessionId": self.session_id, "turnId": self.turn["id"],
                    "toolCall": tool_call, "options": options,
                })
                return None
            self._record_progress(
                f"perm:{tool_call.get('toolCallId') or time.monotonic_ns()}",
                {
                    "type": "permission",
                    "decision": "allowed" if allow and chosen else "denied",
                    "title": preview(tool_call.get("title") or tool_call.get("name") or "permission request", 200),
                },
            )
        if chosen:
            return {"outcome": {"outcome": "selected", "optionId": chosen}}
        return {"outcome": {"outcome": "cancelled"}}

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
            self.rpc.write({"jsonrpc": "2.0", "id": wire_id, "result": result})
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
            kind = "allow_once" if decision == "allow" else "reject_once"
            option = next((option for option in approval["options"] if option.get("kind") == kind), None)
            if option is None and decision == "allow":
                raise RuntimeError("Antigravity did not offer a one-time allow decision")
            outcome = {"outcome": "selected", "optionId": option["optionId"]} if option else {"outcome": "cancelled"}
            self.rpc.write({"jsonrpc": "2.0", "id": wire_id, "result": {"outcome": outcome}})
            del self.pending_approvals[approval_id]
        return {"approvalId": approval_id, "decision": decision}

    def notify(self, method, params):
        if method == "$/cancel_request":
            with self.events_lock:
                for pending in (self.pending_approvals, self.pending_forms):
                    for key, (wire_id, _) in list(pending.items()):
                        if wire_id == params.get("requestId"):
                            del pending[key]
            return
        if method != "session/update":
            return
        session_id = params.get("sessionId")
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        with self.events_lock:
            if kind == "available_commands_update":
                # The initial catalog can arrive before the session/new response.
                if session_id and self.session_id in (None, session_id):
                    self.command_catalogs[session_id] = update.get("availableCommands")
                return
            if session_id != self.session_id:
                return
            if kind == "current_mode_update":
                self.current_mode = update["currentModeId"]
                return
            if kind == "session_info_update":
                if title := update.get("title"):
                    self.title = title
                return
            if kind == "usage_update":
                self.usage_window = {"used": update.get("used"), "size": update.get("size")}
                return
            if kind in ("tool_call", "tool_call_update"):
                call_id = update.get("toolCallId") or f"tool-{len(self.progress)}"
                key = f"tool:{call_id}"
                entry = self.progress.get(key, {"id": call_id, "type": "tool_call"}).copy()
                for src, dst in (("name", "name"), ("title", "title"), ("status", "status"), ("kind", "kind")):
                    if update.get(src) is not None:
                        entry[dst] = update[src]
                if update.get("args") is not None:
                    entry["args"] = preview(update["args"], 300)
                if update.get("content") is not None:
                    entry["result"] = preview(update["content"], 400)
                self._record_progress(key, entry)
            elif kind == "agent_message_chunk":
                content = update.get("content")
                text = content.get("text", "") if isinstance(content, dict) else ""
                if text:
                    self.live_agent_text = (self.live_agent_text + text)[-800:]
                    self._record_progress("agent_message", {
                        "type": "agent_message",
                        "textTail": self.live_agent_text,
                    })
            elif kind == "agent_thought_chunk":
                content = update.get("content")
                text = content.get("text", "") if isinstance(content, dict) else ""
                if text:
                    self.live_thought_text = (self.live_thought_text + text)[-400:]
                    self._record_progress("agent_thought", {
                        "type": "agent_thought",
                        "textTail": self.live_thought_text,
                    })
            elif kind == "plan":
                entries = update.get("entries") or []
                self._record_progress("plan", {
                    "type": "plan",
                    "entries": [preview(e, 160) for e in entries[:8]],
                })

    def on_prompt_response(self, rid, message):
        with self.events_lock:
            if rid in self.superseded_prompt_ids:
                self.superseded_prompt_ids.discard(rid)
                return
            if rid != self.active_prompt_id:
                return
            self.active_prompt_id = None
            self.pending_approvals.clear()
            self.pending_forms.clear()
            if "error" in message:
                err = message["error"]
                detail = err.get("message") if isinstance(err, dict) else str(err)
                self.turn["status"] = "failed"
                self.turn["error"] = preview(detail)
            else:
                result = message.get("result") or {}
                stop_reason = result.get("stopReason")
                status = {"cancelled": "cancelled", "end_turn": "completed"}.get(stop_reason, "failed")
                self.turn["status"] = status
                if stop_reason:
                    self.turn["stopReason"] = stop_reason
                if usage := result.get("usage"):
                    self.turn["usage"] = usage
            self._persist_turn_outcome()

    def on_acp_exit(self):
        with self.events_lock:
            self.pending_approvals.clear()
            self.pending_forms.clear()
            if self.active_prompt_id is not None and self.turn and self.turn.get("status") == "inProgress":
                self.active_prompt_id = None
                self.turn["status"] = "failed"
                self.turn["error"] = "ACP server exited unexpectedly. Inspect broker.log"
                self._persist_turn_outcome()

    def _persist_turn_outcome(self):
        # Caller holds events_lock, so a new turn cannot overtake this write.
        self.recorded_turns[-1]["outcome"] = dict(self.turn)
        with suppress(OSError):
            self._save_recorded_turns()
            self._save_session(in_progress=False, last_status=self.turn["status"])

    def turn_status(self, turn_id):
        with self.events_lock:
            if self.turn and str(self.turn["id"]) == turn_id:
                return dict(self.turn)
            for entry in self.recorded_turns:
                if str(entry["id"]) == turn_id:
                    return entry.get("outcome", {"id": entry["id"], "status": "unknown"})
        raise RuntimeError("Turn ID was not found in this session")

    def _permissions(self):
        return {
            "cwd": self.settings.get("cwd"),
            "addDirs": self.settings.get("addDirs", []),
            "permissionPreset": self.current_mode,
            "requestedPreset": self.settings.get("mode"),
            "approvalPolicy": self.settings.get("approvalPolicy", "deny"),
            "sandbox": self.settings.get("sandbox", True),
            "skipPermissions": self.settings.get("skipPermissions", False),
        }

    def _check_mode(self):
        if self.current_mode != self.settings.get("mode"):
            raise RuntimeError("Antigravity mode changed. Check permissions and run select-permissions while idle")

    def status(self):
        with self.events_lock:
            result = {
                "sessionId": self.session_id,
                **self._permissions(),
                "turn": dict(self.turn) if self.turn else None,
                "progress": list(self.progress.values()),
                "pendingApprovals": [approval for _, approval in self.pending_approvals.values()],
                "pendingForms": [form for _, form in self.pending_forms.values()],
            }
            if self.title:
                result["title"] = self.title
            if self.usage_window:
                result["contextWindow"] = self.usage_window
            return result

    def _begin_turn(self, prompt):
        existing_records = read_transcript_records(self.settings["appDataDir"], self.session_id)
        with self.events_lock:
            self._check_mode()
            self.turn_seq += 1
            turn_id = self.turn_seq
            self.progress.clear()
            self.live_agent_text = ""
            self.live_thought_text = ""
            self.superseded_prompt_ids.clear()
            self.turn = {"id": turn_id, "status": "inProgress", "steers": 0}
            self.recorded_turns.append({"id": turn_id, "startIndex": len(existing_records)})
            self._save_recorded_turns()
            self._save_session(in_progress=True, last_status="inProgress")
            rid = self.rpc.send_prompt_async({
                "sessionId": self.session_id,
                "prompt": [{"type": "text", "text": prompt}],
            })
            self.active_prompt_id = rid
            return {"sessionId": self.session_id, "turn": dict(self.turn), **self._permissions()}

    def history(self, request):
        records = read_transcript_records(self.settings["appDataDir"], self.session_id)
        turns = group_turns(records, self.recorded_turns)
        offset = int(request["cursor"]) if request.get("cursor") else 0
        limit = request["limit"]
        turn_selector = request.get("turn")

        if not turn_selector:
            ordered = list(reversed(turns))
            page = ordered[offset: offset + limit]
            data = []
            for turn in page:
                items = []
                for rec in turn["records"]:
                    items.extend(record_to_items(rec))
                users = [i["text"] for i in items if i["type"] == "user" and i["text"]]
                assistants = [i["text"] for i in items if i["type"] == "assistant" and i["text"]]
                tool_count = sum(1 for i in items if i["type"] == "tool_call")
                steps = [r.get("step_index") for r in turn["records"] if r.get("step_index") is not None]
                summary = {
                    "id": turn["id"],
                    "startStep": steps[0] if steps else None,
                    "endStep": steps[-1] if steps else None,
                    "itemCount": len(items),
                    "toolCalls": tool_count,
                }
                if users:
                    summary["user"] = preview(users[0], 300)
                if assistants:
                    summary["assistant"] = preview(assistants[-1], 300)
                data.append(summary)
            next_cursor = str(offset + limit) if offset + limit < len(ordered) else None
            return {"data": data, "nextCursor": next_cursor}

        if str(turn_selector).lower() == "all":
            selected_turns = turns
        else:
            try:
                target_id = int(turn_selector)
            except ValueError:
                raise RuntimeError("--turn must be a positive integer or 'all'") from None
            selected_turns = [t for t in turns if t["id"] == target_id]
            if not selected_turns:
                return {"data": [], "nextCursor": None}

        kinds = set(request.get("type") or ("user", "assistant"))
        query = (request.get("query") or "").casefold()
        full = bool(request.get("full"))

        matched = []
        for turn in selected_turns:
            for rec in turn["records"]:
                for item in record_to_items(rec):
                    if item["type"] not in kinds:
                        continue
                    text = item.get("text") or ""
                    searchable = f"{item.get('tool', '')} {text}".casefold()
                    if query and query not in searchable:
                        continue
                    out = {
                        "turnId": turn["id"],
                        "step": item["step"],
                        "type": item["type"],
                    }
                    if item.get("tool"):
                        out["tool"] = item["tool"]
                    if item.get("model"):
                        out["model"] = item["model"]
                    if item.get("status"):
                        out["status"] = item["status"]
                    if text:
                        out["text"] = text if full else preview(text)
                    matched.append(out)

        ordered = list(reversed(matched))
        page = ordered[offset: offset + limit]
        next_cursor = str(offset + limit) if offset + limit < len(ordered) else None
        return {"data": page, "nextCursor": next_cursor}

    def handle(self, request):
        action = request["action"]
        if action == "start":
            if self.session_id:
                raise RuntimeError("This directory already has a session. Use status, attach, or send")
            try:
                app_data_dir = resolve_app_data_dir(request.get("app_data_dir"), request.get("gemini_dir"))
                settings = {
                    "cwd": request["cwd"],
                    "addDirs": request.get("add_dir") or [],
                    "mode": request["mode"],
                    "model": request.get("model"),
                    "effort": request.get("effort"),
                    "sandbox": not request.get("no_sandbox", False),
                    "skipPermissions": bool(request.get("dangerously_skip_permissions", False)),
                    "approvalPolicy": request.get("approval_policy", "deny"),
                    "appDataDir": str(app_data_dir),
                    "appDataDirArg": request.get("app_data_dir"),
                    "geminiDirArg": request.get("gemini_dir"),
                }
                self.settings = settings
                self._ensure_rpc(settings)
                created = self.rpc.call("session/new", {"cwd": settings["cwd"], "mcpServers": []},
                                        timeout=SESSION_TIMEOUT)
                self.session_id = created["sessionId"]
                self._apply_session_config(created, settings)
                return self._begin_turn(request["prompt"])
            except Exception:
                self.closed = True
                raise

        if not self.session_id:
            raise RuntimeError("No session yet. Use start")

        current = self.status()
        if action in ("status", "attach"):
            return current
        if action == "permissions":
            return {"sessionId": self.session_id, "options": self.mode_options, **self._permissions()}
        if action in ("commands", "command"):
            with self.events_lock:
                catalog = self.command_catalogs.get(self.session_id)
            if action == "commands":
                return {"sessionId": self.session_id, "commands": catalog}
            name = request["line"].split()[0][1:]
            if catalog is None:
                raise RuntimeError("The ACP command list has not arrived. Run commands again")
            if not any(entry["name"] == name for entry in catalog):
                raise RuntimeError(f"/{name} is not advertised for this ACP session. Run commands")
        if action == "context":
            window = current.get("contextWindow")
            used, size = (window.get("used"), window.get("size")) if window else (None, None)
            return {
                "sessionId": self.session_id,
                "context": {
                    "usedTokens": used, "contextWindow": size,
                    "percentUsed": round(100 * used / size, 2) if used is not None and size else None,
                } if window else None,
            }
        if action == "turn-status":
            turn = self.turn_status(request["turn"])
            pending = [approval for approval in current["pendingApprovals"] if approval["turnId"] == turn["id"]]
            forms = [form for form in current["pendingForms"] if form["turnId"] == turn["id"]]
            return {"sessionId": self.session_id, "turn": turn, "pendingApprovals": pending, "pendingForms": forms}
        if action == "respond-form":
            return self.answer_form(request["form"], request["decision"], request.get("content"))
        if action == "approve":
            return self.answer_approval(request["approval"], request["decision"])
        if action == "history":
            return self.history(request)

        active = bool(current["turn"] and current["turn"]["status"] == "inProgress")
        if action in ("send", "close", "command", "select-permissions") and active:
            raise RuntimeError("A turn is active. Wait, steer, or interrupt it first")
        if action == "select-permissions":
            if self.settings.get("skipPermissions"):
                raise RuntimeError("Unattended approval is a process flag. Start a fresh session without it")
            self._set_mode(request["preset"])
            self.settings["mode"] = request["preset"]
            if request.get("approval_policy"):
                self.settings["approvalPolicy"] = request["approval_policy"]
            try:
                self._save_session(in_progress=False, last_status=self.turn["status"] if self.turn else None)
            except OSError:
                self.closed = True
                raise
            return {"sessionId": self.session_id, **self._permissions()}
        if action == "send":
            return self._begin_turn(request["prompt"])
        if action == "command":
            return self._begin_turn(request["line"])
        if action == "close":
            with suppress(RuntimeError, OSError):
                self.rpc.call("session/close", {"sessionId": self.session_id}, timeout=5)
            self.closed = True
            return {"closed": True, "sessionId": self.session_id}

        if not active or str(request["turn"]) != str(current["turn"]["id"]):
            raise RuntimeError("That turn is no longer active. Check status")

        if action == "steer":
            with self.events_lock:
                self._check_mode()
                if not self.turn or self.turn["status"] != "inProgress" or str(request["turn"]) != str(self.turn["id"]):
                    raise RuntimeError("That turn is no longer active. Check status")
                if self.active_prompt_id is not None:
                    self.superseded_prompt_ids.add(self.active_prompt_id)
                new_rid = self.rpc.send_prompt_async({
                    "sessionId": self.session_id,
                    "prompt": [{"type": "text", "text": request["prompt"]}],
                })
                self.active_prompt_id = new_rid
                self.turn["steers"] = self.turn.get("steers", 0) + 1
                self._record_progress(f"steer:{self.turn['steers']}", {
                    "type": "steer",
                    "text": preview(request["prompt"], 240),
                })
                return {"sessionId": self.session_id, "turn": dict(self.turn), "steered": True}

        # interrupt
        with self.events_lock:
            self.rpc.notify("session/cancel", {"sessionId": self.session_id})
            for wire_id, _ in self.pending_approvals.values():
                self.rpc.write({"jsonrpc": "2.0", "id": wire_id,
                                "result": {"outcome": {"outcome": "cancelled"}}})
            self.pending_approvals.clear()
            for wire_id, _ in self.pending_forms.values():
                self.rpc.write({"jsonrpc": "2.0", "id": wire_id, "result": {"action": "cancel"}})
            self.pending_forms.clear()
        return {"sessionId": self.session_id, "turnId": current["turn"]["id"], "cancelSent": True}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            line = self.rfile.readline()
            if not line:
                return
            answer = {"result": self.server.broker.handle(json.loads(line))}
        except (RuntimeError, OSError, ValueError, KeyError) as error:
            answer = {"error": str(error)}
        with suppress(OSError):
            self.wfile.write((json.dumps(answer, ensure_ascii=False) + "\n").encode("utf-8"))


def serve(state, lock_fd):
    broker = Broker(state)
    endpoint = state / "control.sock"
    try:
        endpoint.unlink(missing_ok=True)
        try:
            broker.initialize_if_saved()
            with socketserver.UnixStreamServer(str(endpoint), Handler) as server:
                server.broker = broker
                server.timeout = 0.5
                while not broker.closed and (broker.rpc is None or broker.rpc.process.poll() is None):
                    server.handle_request()
        finally:
            endpoint.unlink(missing_ok=True)
            if broker.rpc is not None:
                broker.rpc.close()
    finally:
        os.close(lock_fd)


def ensure_broker(state):
    with (state / "broker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        with (state / "broker.log").open("a") as log:
            return subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "_serve", str(state), str(lock.fileno())],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                pass_fds=(lock.fileno(),),
            )


def exchange(state, request, start=False):
    child = ensure_broker(state) if start else None
    # Attach resumes before opening the socket. Start creates the session after connecting.
    deadline = time.monotonic() + (STARTUP_TIMEOUT if start else TIMEOUT + 5)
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
        client.settimeout(STARTUP_TIMEOUT if start else 2 * TIMEOUT + 5)
        client.sendall((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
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
    start.add_argument("--cwd", type=Path, default=Path.cwd(), help="primary ACP workspace and agy working directory")
    start.add_argument("--add-dir", type=Path, action="append", default=[], help="additional workspace directory")
    modes = start.add_mutually_exclusive_group()
    modes.add_argument("--mode", choices=MODES, default="plan", help="ACP mode (default: plan)")
    modes.add_argument("--permission-preset", dest="mode", choices=MODES, help="alias for --mode")
    start.add_argument("--model", help="model ID from `agy models` (base or model-effort form)")
    start.add_argument("--effort", choices=EFFORTS, help="reasoning effort level")
    start.add_argument("--no-sandbox", action="store_true", help="disable terminal sandbox restrictions")
    approval_mode = start.add_mutually_exclusive_group()
    approval_mode.add_argument("--approval-policy", choices=("deny", "ask"), default="deny")
    approval_mode.add_argument("--dangerously-skip-permissions", action="store_true",
                               help="pass native unattended approval flag to agy")
    start.add_argument("--app-data-dir", help="override agy --app-data-dir")
    start.add_argument("--gemini-dir", help="override agy --gemini-dir")

    steer = commands.add_parser("steer")
    steer.add_argument("turn", help="expected active turn ID from status")

    for command in (start, commands.add_parser("send"), steer):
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
    commands.add_parser("permissions", help="show current permissions and available ACP modes")
    permissions = commands.add_parser("select-permissions", help="change the ACP mode while idle")
    permissions.add_argument("preset", choices=MODES)
    permissions.add_argument("--approval-policy", choices=("deny", "ask"), help="defaults to the current policy")
    commands.add_parser("context", help="show the latest Antigravity ACP context usage sample")
    commands.add_parser("commands", help="list the commands advertised by the ACP session")
    command = commands.add_parser("command", help="run an advertised ACP slash command in the idle session")
    command.add_argument("line", help="complete command line, including the leading slash")

    wait = commands.add_parser("wait", help="wait for one accepted turn")
    wait.add_argument("--turn", required=True, help="turn ID returned by start, send, or command")
    wait.add_argument("--timeout", type=int, default=45, metavar="SECONDS",
                      help="positive total wait in seconds (default: %(default)s)")
    history = commands.add_parser("history")
    history.add_argument("--turn", help="turn ID (number) or 'all' to inspect items instead of listing turns")
    history.add_argument("--type", choices=ITEM_TYPES, action="append")
    history.add_argument("--query", help="case-insensitive substring matched against full untruncated text")
    history.add_argument("--full", action="store_true", help="return full untruncated text for selected items")
    history.add_argument("--limit", type=int, default=10, choices=range(1, 51), metavar="1-50")
    history.add_argument("--cursor", help="opaque nextCursor from the preceding page")

    args = parser.parse_args(argv)
    if args.action == "respond-form":
        if (args.decision == "accept") != (args.content is not None):
            form.error("provide a JSON object for accept only")
        if args.content is not None:
            args.content = json.loads(sys.stdin.read() if args.content == "-" else args.content)
    if args.action == "command" and not re.match(r"^/[^/\s]", args.line):
        command.error("expected a slash command at the beginning of the line")
    if args.action == "wait" and args.timeout <= 0:
        wait.error("--timeout must be a positive number of seconds")
    request = vars(args).copy()
    state = request.pop("state").resolve()
    info = state.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        parser.error("state must be a directory owned by you with mode 0700")
    if len(os.fsencode(state / "control.sock")) >= 100:
        parser.error("state path is too long for a Unix socket. Use a shorter writable path")
    if args.action == "attach" and not (state / "session.json").is_file():
        parser.error("state has no saved session. Use start")
    if args.action == "start":
        for directory in [args.cwd, *args.add_dir]:
            if not directory.is_dir():
                start.error(f"expected a workspace directory: {directory}")
        request["cwd"] = str(args.cwd.resolve(strict=True))
        request["add_dir"] = [str(p.resolve(strict=True)) for p in args.add_dir]
    if args.action == "history" and not args.turn and (args.type or args.query or args.full):
        parser.error("--type, --query, and --full require --turn (pass a turn number or 'all')")
    if request.get("prompt") == "-":
        request["prompt"] = sys.stdin.read()
    if "prompt" in request and not request["prompt"].strip():
        parser.error("prompt must contain text")

    if args.action == "history":
        session_path = state / "session.json"
        if not session_path.is_file():
            parser.error("state has no saved session. Use start")
        saved = json.loads(session_path.read_text(encoding="utf-8"))
        reader = Broker(state)
        reader.session_id = saved["sessionId"]
        reader.settings = saved
        reader._load_recorded_turns()
        print(json.dumps(reader.history(request), ensure_ascii=False))
        return

    if args.action == "wait":
        print(json.dumps(wait_for_turn(state, args.turn, args.timeout), ensure_ascii=False))
        return

    result = exchange(state, request, start=args.action in ("start", "attach"))
    if args.action == "close":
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
