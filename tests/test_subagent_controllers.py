"""Offline controller regressions. Run with python3 -m unittest discover -s tests -v."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch


def load_controller(name):
    root = Path(__file__).resolve().parents[1]
    path = root / f"{name}-subagent" / "scripts" / f"{name}_subagent.py"
    spec = importlib.util.spec_from_file_location(f"{name}_subagent", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def temporary_state(test_case):
    directory = tempfile.TemporaryDirectory()
    test_case.addCleanup(directory.cleanup)
    return Path(directory.name)


codex = load_controller("codex")
agy = load_controller("antigravity")
dsh = load_controller("dsh")


def access_form():
    return {
        "mode": "form", "message": "Grant window access?",
        "requestedSchema": {"type": "object", "required": ["access"], "properties": {
            "access": {"type": "string", "enum": ["deny", "read", "control"], "default": "deny"},
        }},
    }


class FormResponseTests(unittest.TestCase):
    def test_typed_fields_and_multiple_choices_preserve_user_values(self):
        schema = {"type": "object", "properties": {
            "confirm": {"type": "boolean"}, "count": {"type": "integer"},
            "choice": {"type": "string", "oneOf": [{"const": "a", "title": "A"}]},
            "list": {"type": "array", "items": {"anyOf": [{"const": "x", "title": "X"}]}},
        }}
        content = {"confirm": False, "count": 0, "choice": "a", "list": ["x"]}
        for controller in (codex, agy):
            self.assertEqual(controller.form_response(schema, "accept", content)["content"], content)
            for invalid in ({"count": True}, {"choice": "A"}, {"list": ["X"]}, {"confirm": 0}):
                with self.assertRaises(ValueError):
                    controller.form_response(schema, "accept", invalid)

    def test_only_explicit_valid_objects_can_be_accepted(self):
        for controller in (codex, agy):
            schema = access_form()["requestedSchema"]
            for invalid in (None, [], {}, {"access": True}, {"access": "other"}, {"access": "read", "extra": 1}):
                with self.subTest(controller=controller, invalid=invalid), self.assertRaises(ValueError):
                    controller.form_response(schema, "accept", invalid)
            for decision in ("cancel", "decline"):
                self.assertEqual(controller.form_response(schema, decision, None), {"action": decision})
                with self.assertRaises(ValueError):
                    controller.form_response(schema, decision, {"access": "read"})

    def test_cli_accepts_json_from_stdin_and_wait_surfaces_forms(self):
        state = temporary_state(self)
        for controller in (codex, agy):
            pending = {"turn": {"status": "inProgress"}, "pendingForms": [{"id": "form"}]}
            with patch.object(controller, "exchange", return_value=pending) as exchange:
                self.assertEqual(controller.wait_for_turn(state, "1", 45)["reason"], "form-required")
                with patch.object(sys, "stdin", io.StringIO('{"access":"read"}')), redirect_stdout(io.StringIO()):
                    controller.cli([str(state), "respond-form", "form", "accept", "-"])
                self.assertEqual(exchange.call_args.args[1], {"action": "respond-form", "form": "form",
                                                             "decision": "accept", "content": {"access": "read"}})


class CodexControllerTests(unittest.TestCase):
    def setUp(self):
        self.broker = codex.Broker(temporary_state(self))
        self.broker.thread_id = "thread"
        self.broker.rpc = Mock()

    def notify(self, method, **params):
        self.broker.notify(method, {"threadId": "thread", **params})

    def elicit(self, wire_id, **changes):
        params = {"threadId": "thread", "turnId": "turn", "serverName": "window", **access_form(), **changes}
        return self.broker.on_request({"method": "mcpServer/elicitation/request", "id": wire_id, "params": params})

    def test_mcp_tool_approval_and_access_form_require_two_distinct_answers(self):
        self.broker.permissions = {"approvalPolicy": "on-request"}
        self.notify("turn/started", turn={"id": "turn", "status": "inProgress"})
        meta = {"codex_approval_kind": "mcp_tool_call", "tool_name": "request_window_access",
                "tool_params": {"window_id": "window"}, "persist": "session"}
        self.assertTrue(self.elicit(9, _meta=meta, requestedSchema={"type": "object", "properties": {}}))
        approval = self.broker.status()["pendingApprovals"][0]
        self.assertEqual(approval["arguments"], {"window_id": "window"})
        self.broker.handle({"action": "approve", "approval": approval["id"], "decision": "allow"})
        self.broker.rpc.write.assert_called_once_with({"id": 9, "result": {"action": "accept", "content": {}}})

        self.assertTrue(self.elicit("form-rpc", turnId=None))
        state = self.broker.handle({"action": "turn-status", "turn": "turn"})
        self.assertEqual(state["pendingApprovals"], [])
        form = state["pendingForms"][0]
        self.assertEqual(form["requestedSchema"], access_form()["requestedSchema"])
        with self.assertRaisesRegex(RuntimeError, "no longer pending"):
            self.broker.handle({"action": "approve", "approval": form["id"], "decision": "allow"})
        reply = {"action": "respond-form", "form": form["id"], "decision": "accept", "content": {"access": "read"}}
        with self.assertRaises(ValueError):
            self.broker.handle({**reply, "content": {}})
        self.assertEqual(self.broker.rpc.write.call_count, 1)
        self.broker.handle(reply)
        self.broker.rpc.write.assert_called_with({"id": "form-rpc", "result": {"action": "accept",
                                                                              "content": {"access": "read"}}})
        with self.assertRaisesRegex(RuntimeError, "no longer pending"):
            self.broker.handle(reply)

    def test_forms_decline_without_review_or_on_wrong_turn_and_expire_on_resolution(self):
        self.notify("turn/started", turn={"id": "turn", "status": "inProgress"})
        self.elicit(1)
        self.broker.permissions = {"approvalPolicy": "on-request"}
        self.assertFalse(self.elicit(2, threadId="other"))
        self.elicit(3, turnId="other")
        self.elicit(4, mode="url")
        self.elicit(7, _meta={"codex_approval_kind": "browser_auth"})
        self.assertEqual(self.broker.rpc.write.call_args_list,
                         [call({"id": i, "result": {"action": "decline"}}) for i in (1, 3, 4, 7)])
        self.elicit(5)
        self.elicit(6)
        first, second = self.broker.status()["pendingForms"]
        self.notify("serverRequest/resolved", requestId=5)
        self.assertEqual(self.broker.status()["pendingForms"], [second])
        self.notify("turn/completed", turn={"id": "turn", "status": "completed"})
        for form in (first, second):
            with self.assertRaisesRegex(RuntimeError, "no longer pending"):
                self.broker.answer_form(form["id"], "decline", None)

    def test_permission_catalog_filters_requirements_and_reads_all_pages(self):
        self.broker.cwd = "/project"
        self.broker.rpc.call.side_effect = [
            {"requirements": {"allowedApprovalsReviewers": ["user"], "allowedApprovalPolicies": ["never"]}},
            {"data": [{"id": ":workspace", "allowed": True}, {"id": ":danger-full-access", "allowed": False}],
             "nextCursor": "next"},
            {"data": [{"id": "team", "allowed": True, "description": "Team profile"}]},
        ]
        options = self.broker.handle({"action": "permissions"})["options"]
        self.assertEqual([o["value"] for o in options], ["workspace-write", "profile:team"])
        self.assertEqual(options[0]["approvalPolicies"], ["never"])
        self.broker.rpc.call.assert_called_with("permissionProfile/list", {"cwd": "/project", "cursor": "next"})

    def test_preset_start_checks_profile_before_sending_and_restores_it(self):
        self.broker.thread_id = None
        selection = {"approvalPolicy": "on-request", "approvalsReviewer": "auto_review",
                     "activePermissionProfile": {"id": ":workspace"}, "sandbox": {"type": "workspaceWrite"}}
        started = {"thread": {"id": "thread"}, **selection}
        self.broker.rpc.call.side_effect = [
            {}, {"data": [{"id": ":workspace", "allowed": True}]}, started,
            {"turn": {"id": "turn", "status": "inProgress"}},
        ]
        receipt = self.broker.handle({"action": "start", "cwd": "/project", "prompt": "Check",
                                      "permission_preset": "auto"})
        self.assertEqual(receipt["permissionPreset"], "auto")
        params = {"cwd": "/project", "permissions": ":workspace", "approvalPolicy": "on-request",
                  "approvalsReviewer": "auto_review"}
        self.assertEqual(self.broker.rpc.call.call_args_list[2], call("thread/start", params))
        resumed = codex.Broker(self.broker.record_path.parent)
        resumed.rpc = Mock()
        resumed.rpc.call.side_effect = [{}, started, {"data": []}]
        resumed.initialize()
        resumed.rpc.call.assert_any_call("thread/resume", {"threadId": "thread", "excludeTurns": True, **params})
        self.assertEqual(resumed.status()["permissionPreset"], "auto")

    def test_conflicting_start_options_fail_before_opening_a_broker(self):
        for flags in (["--sandbox", "workspace-write"], ["--approve-for-me"], ["--approval-policy", "never"]):
            with self.subTest(flags=flags), patch.object(codex, "exchange") as exchange:
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    codex.cli([str(self.broker.record_path.parent), "start", "--permission-preset", "auto",
                               *flags, "Check"])
                exchange.assert_not_called()

    def test_default_sandbox_still_uses_legacy_start_without_catalog(self):
        self.broker.thread_id = None
        self.broker.rpc.call.side_effect = [
            {"thread": {"id": "thread"}, "approvalPolicy": "never", "approvalsReviewer": "user",
             "sandbox": {"type": "readOnly"}},
            {"turn": {"id": "turn", "status": "inProgress"}},
        ]
        receipt = self.broker.handle({"action": "start", "cwd": "/project", "prompt": "Review"})
        self.assertEqual(receipt["permissionPreset"], "read-only")
        self.assertEqual(self.broker.rpc.call.call_args_list[0], call("thread/start", {
            "cwd": "/project", "sandbox": "read-only", "approvalPolicy": "never", "approvalsReviewer": "user",
        }))

    def test_wrong_profile_with_same_sandbox_cannot_start_a_turn(self):
        self.broker.thread_id = None
        self.broker.rpc.call.side_effect = [
            {}, {"data": [{"id": ":workspace", "allowed": True}]},
            {"thread": {"id": "thread"}, "approvalPolicy": "never", "approvalsReviewer": "user",
             "activePermissionProfile": {"id": "other"}, "sandbox": {"type": "workspaceWrite"}},
        ]
        with self.assertRaisesRegex(RuntimeError, "profile"):
            self.broker.handle({"action": "start", "cwd": "/project", "prompt": "Check",
                                "permission_preset": "workspace-write"})
        self.assertEqual(self.broker.rpc.call.call_count, 3)
        self.assertFalse(self.broker.record_path.exists())

    def test_idle_permissions_change_waits_for_thread_notification_and_detects_drift(self):
        self.broker.cwd = "/project"
        change = {"action": "select-permissions", "preset": "read-only"}
        self.broker.turn = {"id": "turn", "status": "inProgress"}
        with self.assertRaisesRegex(RuntimeError, "active"):
            self.broker.handle(change)
        self.broker.rpc.call.assert_not_called()
        self.broker.turn["status"] = "completed"
        settings = {"approvalPolicy": "never", "approvalsReviewer": "user",
                    "activePermissionProfile": {"id": ":read-only"}, "sandboxPolicy": {"type": "readOnly"}}

        def update(method, params):
            if method == "configRequirements/read":
                return {}
            if method == "permissionProfile/list":
                return {"data": [{"id": ":read-only", "allowed": True}]}
            self.assertEqual(method, "thread/settings/update")
            self.assertEqual(params, {"threadId": "thread", "permissions": ":read-only",
                                      "approvalPolicy": "never", "approvalsReviewer": "user"})
            self.notify("thread/settings/updated", threadSettings=settings)
            return {}

        self.broker.rpc.call.side_effect = update
        self.assertEqual(self.broker.handle(change)["permissionPreset"], "read-only")
        self.broker.handle(change)
        self.assertEqual(sum(c.args[0] == "thread/settings/update" for c in self.broker.rpc.call.call_args_list), 1)
        self.notify("thread/settings/updated", threadSettings={**settings, "activePermissionProfile": {"id": "team"}})
        self.assertEqual(self.broker.status()["permissionPreset"], "profile:team")
        with self.assertRaisesRegex(RuntimeError, "profile"):
            self.broker.handle({"action": "send", "prompt": "More"})

    def test_unconfirmed_switch_does_not_overwrite_legacy_record(self):
        self.broker.permissions = {"sandbox": "read-only", "approvalPolicy": "never", "approvalsReviewer": "user"}
        self.broker.save_thread()
        self.broker.settings_updated = Mock()
        self.broker.settings_updated.wait.return_value = False
        self.broker.rpc.call.side_effect = [{}, {"data": [{"id": ":workspace", "allowed": True}]}, {}]
        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
            self.broker.handle({"action": "select-permissions", "preset": "workspace-write"})
        self.assertTrue(self.broker.closed)
        self.assertEqual(json.loads(self.broker.record_path.read_text())["sandbox"], "read-only")

    def test_review_uses_receipt_turn_id_even_with_an_internal_start(self):
        target = {"type": "uncommittedChanges"}
        review = {"id": "review", "status": "inProgress"}
        self.broker.rpc.call.return_value = {"turn": review, "reviewThreadId": "thread"}
        result = self.broker.handle({"action": "review", "target": target})
        self.broker.rpc.call.assert_called_once_with("review/start", {"threadId": "thread", "target": target})
        self.assertEqual(result["turn"], review)

        self.notify("item/started", turnId="review",
                    item={"id": "enter", "type": "enteredReviewMode", "review": "Working tree"})
        self.notify("turn/started", turn={"id": "internal", "status": "inProgress"})
        self.assertEqual(self.broker.handle({"action": "turn-status", "turn": "review"})["turn"], review)
        self.notify("item/completed", turnId="review",
                    item={"id": "exit", "type": "exitedReviewMode", "review": "Findings"})
        self.assertEqual(self.broker.status()["progress"][-1]["text"], "Findings")
        self.notify("turn/completed", turn={"id": "review", "status": "completed"})
        self.assertEqual(self.broker.turn_status("review")["status"], "completed")
        self.notify("turn/started", turn={"id": "next", "status": "inProgress"})
        self.assertEqual(self.broker.status()["turn"]["id"], "next")

    def test_compaction_clears_the_previous_context_sample(self):
        self.notify("turn/started", turn={"id": "turn", "status": "inProgress"})
        self.notify("thread/tokenUsage/updated", turnId="turn", tokenUsage={
            "last": {"totalTokens": 250}, "total": {"totalTokens": 2000}, "modelContextWindow": 1000,
        })
        context = self.broker.handle({"action": "context"})["context"]
        self.assertEqual((context["usedTokens"], context["percentUsed"]), (250, 25.0))
        self.notify("item/completed", turnId="turn", item={"id": "compact", "type": "contextCompaction"})
        self.assertIsNone(self.broker.handle({"action": "context"})["context"])

    def test_explicit_skill_is_sent_as_a_structured_turn_input(self):
        self.broker.cwd = "/project"
        skill_path = "/project/.agents/skills/check/SKILL.md"
        self.broker.rpc.call.side_effect = [
            {"data": [{"skills": [{"name": "check", "enabled": True, "path": skill_path}]}]},
            {"turn": {"id": "turn", "status": "inProgress"}},
        ]
        self.broker.handle({"action": "send", "prompt": "Check the patch", "skill": ["check"]})
        self.assertEqual(self.broker.rpc.call.call_args_list, [
            call("skills/list", {"cwds": ["/project"]}),
            call("turn/start", {"threadId": "thread", "input": [
                {"type": "text", "text": "$check\nCheck the patch", "text_elements": []},
                {"type": "skill", "name": "check", "path": skill_path},
            ]}),
        ])

    def test_approval_answers_exact_rpc_request_and_cannot_be_reused(self):
        self.broker.permissions = {"approvalPolicy": "on-request"}
        method = "item/commandExecution/requestApproval"
        params = {"threadId": "thread", "turnId": "turn", "availableDecisions": ["accept", "decline"]}
        self.assertTrue(self.broker.on_request({"id": 9, "method": method, "params": params}))
        approval_id = self.broker.status()["pendingApprovals"][0]["id"]
        self.broker.handle({"action": "approve", "approval": approval_id, "decision": "deny"})
        self.broker.rpc.write.assert_called_once_with({"id": 9, "result": {"decision": "decline"}})
        with self.assertRaisesRegex(RuntimeError, "no longer pending"):
            self.broker.handle({"action": "approve", "approval": approval_id, "decision": "allow"})


class AntigravityControllerTests(unittest.TestCase):
    def setUp(self):
        state = temporary_state(self)
        self.broker = agy.Broker(state)
        self.broker.settings = {"appDataDir": str(state)}
        self.broker.rpc = Mock()

    def test_workspace_is_explicit_and_restored_even_when_launched_elsewhere(self):
        workspace = temporary_state(self)
        extra = temporary_state(self)
        receipt = self.start("--cwd", str(workspace), "--add-dir", str(extra))
        self.assertEqual((receipt["cwd"], receipt["addDirs"]), (str(workspace), [str(extra)]))
        self.broker.rpc.call.assert_any_call("session/new", {"cwd": str(workspace), "mcpServers": []},
                                             timeout=agy.SESSION_TIMEOUT)
        self.broker.on_prompt_response(17, {"result": {"stopReason": "end_turn"}})
        with patch.object(agy, "AcpProcess") as process:
            process.return_value.call.return_value = {}
            resumed = agy.Broker(self.broker.state)
            resumed.initialize_if_saved()
            self.assertEqual(process.call_args.kwargs["cwd"], str(workspace))
            self.assertEqual(process.call_args.kwargs["extra_args"], [
                "--sandbox", "--add-dir", str(extra), "--app-data-dir", str(self.broker.state),
            ])
            process.return_value.call.assert_any_call("session/resume", {
                "sessionId": "session", "cwd": str(workspace), "mcpServers": [],
            }, timeout=agy.SESSION_TIMEOUT)
            self.assertEqual(resumed.status()["cwd"], str(workspace))

    def test_workspace_must_be_a_directory(self):
        file = self.broker.state / "file"
        file.touch()
        for flag in ("--cwd", "--add-dir"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.start(flag, str(file))
        self.broker.rpc.call.assert_not_called()

    def test_acp_forms_require_manual_answers_and_are_cancelled_by_request_id(self):
        self.start("--approval-policy", "ask")
        params = {"sessionId": "session", "toolCallId": "tool", **access_form()}
        self.assertEqual(self.broker.on_form(1, {**params, "sessionId": "other"}), {"action": "decline"})
        self.assertIsNone(self.broker.on_form(2, params))
        first = self.broker.handle({"action": "turn-status", "turn": "1"})["pendingForms"][0]
        self.broker.notify("$/cancel_request", {"requestId": 2})
        with self.assertRaisesRegex(RuntimeError, "no longer pending"):
            self.broker.answer_form(first["id"], "accept", {"access": "control"})
        self.broker.on_form(3, params)
        form = self.broker.status()["pendingForms"][0]
        self.broker.handle({"action": "respond-form", "form": form["id"], "decision": "decline"})
        self.broker.rpc.write.assert_called_once_with({"jsonrpc": "2.0", "id": 3, "result": {"action": "decline"}})
        self.broker.on_form(4, params)
        self.broker.handle({"action": "interrupt", "turn": "1"})
        self.broker.rpc.write.assert_called_with({"jsonrpc": "2.0", "id": 4, "result": {"action": "cancel"}})
        self.assertEqual(self.broker.status()["pendingForms"], [])

    def test_skip_permissions_does_not_authorize_form_answers(self):
        self.start("--dangerously-skip-permissions")
        self.assertEqual(self.broker.on_form(5, {"sessionId": "session", **access_form()}), {"action": "decline"})
        self.assertEqual(self.broker.status()["pendingForms"], [])

    def start(self, *flags):
        state = str(self.broker.state)
        self.broker.rpc.call.return_value = {
            "sessionId": "session", "modes": {"availableModes": [{"id": "plan"}, {"id": "accept-edits"}]},
        }
        self.broker.rpc.send_prompt_async.return_value = 17
        output = io.StringIO()
        with patch.object(agy, "exchange", side_effect=lambda _, req, start: self.broker.handle(req)):
            with redirect_stdout(output):
                agy.cli([state, "start", "--app-data-dir", state, *flags, "Check parser"])
        return json.loads(output.getvalue())

    def test_permission_selection_is_idle_only_and_reapplied_on_attach(self):
        receipt = self.start()
        self.assertEqual((receipt["permissionPreset"], receipt["approvalPolicy"], receipt["sandbox"]),
                         ("plan", "deny", True))
        options = self.broker.handle({"action": "permissions"})["options"]
        self.assertEqual([option["value"] for option in options], ["plan", "accept-edits"])
        change = {"action": "select-permissions", "preset": "accept-edits", "approval_policy": "ask"}
        with self.assertRaisesRegex(RuntimeError, "active"):
            self.broker.handle(change)
        self.broker.on_prompt_response(17, {"result": {"stopReason": "end_turn"}})
        self.broker.handle(change)
        self.broker.rpc.call.assert_called_with("session/set_mode", {"sessionId": "session", "modeId": "accept-edits"})
        self.broker.rpc.send_prompt_async.assert_called_once()
        resumed = agy.Broker(self.broker.state)
        resumed.rpc = Mock()
        resumed.rpc.call.return_value = {}
        resumed.initialize_if_saved()
        resumed.rpc.call.assert_called_with("session/set_mode", {"sessionId": "session", "modeId": "accept-edits"})
        self.assertEqual(resumed.status()["approvalPolicy"], "ask")
        self.assertEqual(resumed.status()["turn"]["status"], "completed")

    def test_mode_changes_block_unintended_followups(self):
        receipt = self.start("--permission-preset", "accept-edits")
        self.assertEqual(receipt["permissionPreset"], "accept-edits")
        self.broker.notify("session/update", {
            "sessionId": "session", "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
        })
        self.assertEqual(self.broker.status()["permissionPreset"], "auto")
        with self.assertRaisesRegex(RuntimeError, "mode changed"):
            self.broker.handle({"action": "steer", "turn": "1", "prompt": "More"})
        self.broker.on_prompt_response(17, {"result": {"stopReason": "end_turn"}})
        with self.assertRaisesRegex(RuntimeError, "mode changed"):
            self.broker.handle({"action": "send", "prompt": "More"})
        self.broker.rpc.send_prompt_async.assert_called_once()

    def test_unsupported_or_conflicting_modes_never_prompt(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.start("--mode", "plan", "--permission-preset", "accept-edits")
        with self.assertRaisesRegex(RuntimeError, "does not offer"):
            self.start("--mode", "auto")
        self.broker.rpc.send_prompt_async.assert_not_called()

    def test_failed_mode_change_keeps_last_saved_permissions_for_attach(self):
        self.start("--mode", "plan")
        self.broker.on_prompt_response(17, {"result": {"stopReason": "end_turn"}})
        self.broker.rpc.call.side_effect = RuntimeError("session/set_mode timed out")
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            self.broker.handle({"action": "select-permissions", "preset": "accept-edits", "approval_policy": "ask"})
        self.assertTrue(self.broker.closed)
        saved = json.loads(self.broker.session_path.read_text())
        self.assertEqual((saved["mode"], saved["approvalPolicy"]), ("plan", "deny"))

    def advertise(self, session, commands):
        self.broker.notify("session/update", {
            "sessionId": session, "update": {"sessionUpdate": "available_commands_update",
                                             "availableCommands": commands},
        })

    def test_catalog_arriving_before_session_response_is_scoped_and_replaced(self):
        self.advertise("session", [{"name": "compact"}])
        self.broker.session_id = "session"
        self.advertise("other", [{"name": "usage"}])
        self.assertEqual(self.broker.handle({"action": "commands"})["commands"], [{"name": "compact"}])
        self.advertise("session", [])
        self.assertEqual(self.broker.handle({"action": "commands"})["commands"], [])
        with self.assertRaisesRegex(RuntimeError, "not advertised"):
            self.broker.handle({"action": "command", "line": "/compact"})
        self.broker.rpc.send_prompt_async.assert_not_called()

    def test_advertised_command_and_steer_keep_one_turn(self):
        self.broker.session_id = "session"
        self.advertise("session", [{"name": "plan"}])
        self.broker.rpc.send_prompt_async.side_effect = (17, 18)
        result = self.broker.handle({"action": "command", "line": "/plan Inspect the parser"})
        turn_id = result["turn"]["id"]
        self.broker.handle({"action": "steer", "turn": str(turn_id), "prompt": "Start with empty input"})
        self.assertEqual(self.broker.rpc.send_prompt_async.call_args_list, [
            call({"sessionId": "session", "prompt": [{"type": "text", "text": "/plan Inspect the parser"}]}),
            call({"sessionId": "session", "prompt": [{"type": "text", "text": "Start with empty input"}]}),
        ])
        self.broker.on_prompt_response(17, {"result": {"stopReason": "end_turn"}})
        self.assertEqual(self.broker.turn_status(str(turn_id))["status"], "inProgress")
        self.broker.on_prompt_response(18, {"result": {"stopReason": "end_turn"}})
        self.assertEqual(self.broker.turn_status(str(turn_id))["status"], "completed")


class DshControllerTests(unittest.TestCase):
    def setUp(self):
        self.state = temporary_state(self)
        dsh.save(self.state / "session.json", {"sessionId": "session", "port": 12345, "cookie": "test=owner"})

    def respond(self, outcome):
        def request(method, path, payload, timeout):
            self.assertEqual(method, "POST")
            self.assertEqual(path, "/api/" + payload["method"])
            return 200, {}, json.dumps({"rpcId": payload["rpcId"], "result": outcome}).encode()

        return patch.object(dsh.Client, "request", side_effect=request)

    def test_permission_catalog_uses_live_options_and_inherited_session_value(self):
        catalog = {"options": [{"value": "review"}], "defaultPreset": "review"}
        projection = {"values": {"permissions": {"currentValue": "custom"}}}
        with self.respond({"ok": True, "value": catalog}) as request:
            with patch.object(dsh.Client, "rpc", return_value=projection):
                result = dsh.handle(argparse.Namespace(action="permissions"), self.state)
        self.assertEqual(request.call_args.args[1], "/api/permissionPresets/catalog")
        self.assertEqual(request.call_args.args[2]["payload"], {"args": {}})
        self.assertEqual(result["options"], [{"value": "review"}])
        self.assertEqual(result["permissionPreset"], "custom")

    def test_permission_discovery_and_selection_before_first_prompt(self):
        directory = temporary_state(self)
        client = dsh.Client(12345, "test=owner")
        catalog = {"options": [{"value": "review"}]}
        client.call = Mock(return_value=catalog)
        client.remote = Mock(return_value={"currentValue": "review"})
        client.rpc = Mock(side_effect=[{"sessionId": "session"}, {"values": {"permissions": {"currentValue": "review"}}}])
        client.prompt = Mock(return_value={"accepted": True})
        args = argparse.Namespace(action="start", cwd=directory, model=None, permission_preset="auto",
                                  request_id="first", prompt="Check parser")
        with patch.object(dsh.Client, "connect", return_value=client):
            self.assertEqual(dsh.handle(argparse.Namespace(action="permissions"), directory), catalog)
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                dsh.handle(args, directory)
            client.rpc.assert_not_called()
            args.permission_preset = "review"
            receipt = dsh.handle(args, directory)
        client.remote.assert_called_once_with("permissionPresets/set", {"sessionId": "session", "preset": "review"})
        self.assertEqual(receipt["permissionPreset"], "review")
        client.prompt.assert_called_once_with("session", "queue", "Check parser", "first")

    def test_changed_permission_before_first_prompt_blocks_submission(self):
        directory = temporary_state(self)
        client = dsh.Client(12345, "test=owner")
        client.call = Mock(return_value={"options": [{"value": "read-only"}]})
        client.remote = Mock(return_value={"currentValue": "read-only"})
        client.rpc = Mock(side_effect=[
            {"sessionId": "session"}, {"values": {"permissions": {"currentValue": "workspace-write"}}},
        ])
        client.prompt = Mock()
        args = argparse.Namespace(action="start", cwd=directory, model=None, permission_preset="read-only",
                                  request_id="first", prompt="Check parser")
        with patch.object(dsh.Client, "connect", return_value=client):
            with self.assertRaisesRegex(RuntimeError, "changed before submission"):
                dsh.handle(args, directory)
        client.prompt.assert_not_called()

    def test_idle_selection_is_checked_again_before_followup(self):
        client = Mock(spec=dsh.Client)
        client.state.return_value = {"running": True, "queue": [], "pendingInput": None}
        client.call.return_value = {"options": [{"value": "workspace-write"}]}
        client.remote.return_value = {"currentValue": "workspace-write"}
        change = argparse.Namespace(action="select-permissions", preset="workspace-write")
        with patch.object(dsh, "Client", return_value=client):
            with self.assertRaisesRegex(RuntimeError, "active or pending"):
                dsh.handle(change, self.state)
            client.remote.assert_not_called()
            client.state.return_value["running"] = False
            self.assertEqual(dsh.handle(change, self.state)["permissionPreset"], "workspace-write")
            client.rpc.return_value = {"values": {"permissions": {"currentValue": "danger-full-access"}}}
            with self.assertRaisesRegex(RuntimeError, "unconfirmed or changed"):
                dsh.handle(argparse.Namespace(action="send", request_id=None, prompt="More"), self.state)
        client.prompt.assert_not_called()

    def test_list_addresses_the_host_command_registry(self):
        catalog = [{"name": "acp", "description": "Show compaction status"}]
        with self.respond({"ok": True, "value": catalog}) as request:
            result = dsh.handle(argparse.Namespace(action="commands"), self.state)
        self.assertEqual(result, {"sessionId": "session", "commands": catalog})
        self.assertEqual(request.call_args.args[2]["payload"], {"args": {"agentId": "session"}})

    def test_native_handler_error_keeps_command_id_in_cli_output(self):
        result = {"commandId": "command-1", "result": {"kind": "error", "text": "Command refused"}}
        output = io.StringIO()
        argv = ["dsh_subagent", str(self.state), "command", "/acp"]
        with self.respond({"ok": True, "value": result}) as request:
            with patch.object(sys, "argv", argv), redirect_stdout(output):
                self.assertEqual(dsh.main(), 1)
        sent = request.call_args.args[2]
        self.assertEqual(sent["method"], "commands/execute")
        self.assertEqual(sent["payload"]["args"], {"agentId": "session", "line": "/acp", "submittedAttachments": []})
        self.assertEqual(json.loads(output.getvalue()), {"sessionId": "session", **result})

    def test_unresolved_command_has_a_clear_error_and_no_prompt_fallback(self):
        with self.respond({"ok": True}) as request:
            with self.assertRaisesRegex(RuntimeError, "/missing is unavailable"):
                dsh.run_command(dsh.Client(12345), "session", "/missing", timeout=15)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.args[1], "/api/commands/execute")

    def test_native_command_is_blocked_when_explicit_model_is_unconfirmed(self):
        dsh.save(self.state / "session.json", {
            "sessionId": "session", "port": 12345, "cookie": "test=owner",
            "requestedModel": {"provider": "provider", "model": "model"}, "selectedModel": None,
        })
        args = argparse.Namespace(action="command", line="/plan Review", command_name="plan", timeout=15)
        with patch.object(dsh.Client, "request") as request:
            with self.assertRaisesRegex(RuntimeError, "model has not been confirmed"):
                dsh.handle(args, self.state)
        request.assert_not_called()

    def test_long_wait_uses_bounded_observations_and_returns_the_requested_turn(self):
        # The second observation can include a newer, unrelated turn.
        events = [
            ("turn/start", {"turn": 1}),
            ("user/message", {"source": {"kind": "user", "rpcId": "wanted"}}),
            ("assistant/message", {"message": {"content": [{"type": "text", "text": "First answer"}]}}),
            ("turn/end", {"turn": 1, "reason": {"kind": "completed"}}),
            ("turn/start", {"turn": 2}),
            ("user/message", {"source": {"kind": "user", "rpcId": "other"}}),
            ("assistant/message", {"message": {"content": [{"type": "text", "text": "Second answer"}]}}),
            ("turn/end", {"turn": 2, "reason": {"kind": "completed"}}),
        ]
        journal = [{"seq": seq, "type": kind, "data": data} for seq, (kind, data) in enumerate(events, 1)]
        running = {"cursor": 2, "running": True, "pendingInput": None}
        client = Mock(spec=dsh.Client)
        client.state.return_value = running
        client.wait.side_effect = [{"state": running}, {"state": {"cursor": 8, "running": False, "pendingInput": None}}]
        client.events.side_effect = [({"hasMore": False}, journal[:2]), ({"hasMore": False}, journal)]

        with patch.object(dsh.time, "monotonic_ns", side_effect=(0, 0, 60 * dsh.NS_PER_SECOND)):
            result = dsh.wait_for_request(client, "session", "wanted", timeout=75, full=True)
        self.assertEqual(client.wait.call_args_list, [call("session", 2, 60), call("session", 2, 15)])
        self.assertEqual((result["turn"], result["reason"], result["text"]), (1, "completed", "First answer"))
