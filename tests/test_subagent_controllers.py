"""Offline controller regressions. Run with python3 -m unittest discover -s tests -v."""

import argparse
from contextlib import redirect_stdout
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


class CodexControllerTests(unittest.TestCase):
    def setUp(self):
        self.broker = codex.Broker(temporary_state(self))
        self.broker.thread_id = "thread"
        self.broker.rpc = Mock()

    def notify(self, method, **params):
        self.broker.notify(method, {"threadId": "thread", **params})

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
