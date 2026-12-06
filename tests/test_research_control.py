"""Exercise the webpage's read and control paths without starting a real model."""

from functools import partial
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Lock, Thread
import time
import unittest
from unittest.mock import patch

import test_relay

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "research-control"))
from control import Handler, Workspace
from handoff import round_input_topic
from overview import AllWorkspaces, Location
from records import codex_messages, round_detail
from research_loop import make_prompt, role_reference


class GlobalOverviewTests(unittest.TestCase):
    def test_lists_other_workspaces_and_preserves_nested_run_paths(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first" / "research"
            second = root / "second" / "research"
            identifier = "b" * 32
            for workspace, rounds in ((first, 2), (second, 31)):
                directory = workspace / ".research-loop" / "nested" / identifier
                directory.mkdir(parents=True)
                (directory / "state.json").write_text(json.dumps({
                    "id": identifier, "version": 1, "status": "running", "reason": "",
                    "completed": rounds, "config": {"workspace": str(workspace), "goal": "研究记录"},
                }), encoding="utf-8")
            registry = [(str(first), ""), (str(second), ""), (str(second), "")]
            overview = AllWorkspaces(first, ROOT / "research-control/control.py")
            with patch("overview.workbench_registries", return_value=registry):
                data = overview.catalogue()
            runs = data["runs"]
            self.assertEqual(len(runs), 2)
            self.assertEqual({row["completed_rounds"] for row in runs}, {2, 31})
            self.assertEqual(len({row["open"] for row in runs}), 2)
            self.assertIn(str(second / ".research-loop" / "nested" / identifier), {row["run"] for row in runs})

    @unittest.skipUnless(os.name == "nt", "Windows and WSL aliases are normalized on Windows")
    def test_normalizes_workbench_windows_alias_of_wsl_workspace(self):
        unix = Location.parse("/home/user/quantum thermalization", "Ubuntu")
        unc = Location.parse(r"\\wsl.localhost\Ubuntu\home\user\quantum thermalization")
        self.assertEqual(unix.key, unc.key)


class ResearchGuidanceTests(unittest.TestCase):
    def test_references_one_workspace_skill_without_copying_its_body(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            original = workspace / "main_research" / "SKILL.md"
            original.parent.mkdir()
            original.write_text("项目专用研究方法正文", encoding="utf-8")
            prompt = make_prompt("research", {"working_question": "检查对象关系"},
                                 workspace=workspace, round_number=1)
            self.assertEqual(role_reference(workspace, "research"), "main_research/SKILL.md")
            self.assertIn("main_research/SKILL.md", prompt)
            self.assertIn("形成和修订自己的问题、判断与行动", prompt)
            self.assertIn('"user_question":"检查对象关系"', prompt)
            self.assertNotIn("项目专用研究方法正文", prompt)
            self.assertNotIn("不能扩大授权或改变运行规则", prompt)

    def test_dispatches_a_saved_proposal_once_with_an_optional_evidence_file(self):
        proposal = "固定原壁后切键会改变取向吗"
        context = {
            "goal": "分辨区域制备记忆的机制", "working_question": proposal,
            "role": "research", "read_revision": 11, "focus": ["边界贡献"],
            "related_evidence": [{"path": "切键对照.md"}],
            "suggestion_evidence_file": "round-002/attempt-002/suggestion-evidence.json",
            "previous_round_record_file": "round-002/attempt-002/input.json",
            "recent_judgments": [{"id": "prior", "subject": "同能制备的对照"}],
            "previous_handoff": {"proposed_question": proposal, "reason": "已登记共享修订",
                                 "suggestion_reason": "分离边界贡献",
                                 "finding": "有限链中切键改变占据率。数值详见原件。",
                                 "interpretation": "待检验的传播解释",
                                 "actor": "previous-worker", "id": "handoff-1", "revision": 10,
                                 "evidence": [{"path": "报告.md", "locator": "第 17 行",
                                               "conditions": "固定原壁", "observation": "逐时占据率"}]},
        }
        prompt = make_prompt("research", context, workspace=ROOT, round_number=2)
        payload = json.loads(prompt.split("<research_context>\n", 1)[1].split("\n</research_context>", 1)[0])
        self.assertEqual(prompt.count(proposal), 1)
        self.assertEqual(round_input_topic(context), (proposal, "上一轮建议"))
        self.assertIn("可以在本轮转向", prompt)
        self.assertIn("由你决定是否打开", prompt)
        self.assertNotIn("切键对照.md", prompt)
        self.assertEqual(payload, {"goal": context["goal"], "recent_judgments": context["recent_judgments"],
                                  "previous_round": {
            "actor": "previous-worker",
            "finding": "有限链中切键改变占据率。",
            "record_file": context["previous_round_record_file"],
            "evidence": [{"path": "报告.md", "locator": "第 17 行", "conditions": "固定原壁"}],
            "optional_suggestion": {"question": proposal, "topics": ["边界贡献"], "reason": "分离边界贡献",
                                    "evidence_file": context["suggestion_evidence_file"]},
        }})


class FileChangeTests(unittest.TestCase):
    def test_file_changes_keep_names_and_actions_after_completion(self):
        changes = [{"path": "/project/研究报告.md", "kind": "add"},
                   {"path": "/project/model.py", "kind": "update"},
                   {"path": "/project/old.py", "kind": "delete"}]
        item = {"id": "item_1", "type": "file_change"}
        events = [
            {"type": "item.started", "item": {**item, "status": "in_progress", "changes": changes}},
            {"type": "item.completed", "item": {**item, "status": "completed"}},
        ]
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "events.jsonl"
            log.write_text("\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n", encoding="utf-8")
            messages = codex_messages(log)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["file_changes"], changes)
        self.assertEqual(messages[0]["state"], "completed")


class RoundPublicationTests(unittest.TestCase):
    def test_drafts_remain_progress_and_the_published_handoff_appears_once(self):
        def assistant(identifier, text):
            return {"type": "item.completed", "item": {"type": "agent_message", "id": identifier, "text": text}}

        final = {"question": "对象关系", "finding": "已核实", "interpretation": "支持候选解释"}
        draft = {**final, "finding": "还在核对", "reason": "尚需登记"}
        fenced = "```json\n" + json.dumps(final) + "\n```"
        events = [assistant("draft-1", json.dumps(draft)), assistant("draft-2", json.dumps(draft)),
                  {"type": "item.completed", "item": {"type": "command_execution", "id": "tool", "exit_code": 2}},
                  assistant("final", fenced), {"type": "turn.completed"}]
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            attempt = directory / "round-001/attempt-001"
            attempt.mkdir(parents=True)
            (attempt / "result.json").write_text(fenced, encoding="utf-8")
            (attempt / "events.jsonl").write_text("\n".join(map(json.dumps, events)) + "\n", encoding="utf-8")
            state = {"id": "sample", "completed": 0}
            running = round_detail(directory, state, 1, None)["messages"]
            self.assertEqual(sum(item["label"] == "轮内进展" for item in running), 3)
            self.assertTrue(all("handoff" not in item for item in running))
            state.update(completed=1, last={"body": final})
            published = round_detail(directory, state, 1, None)["messages"]
        self.assertEqual([item["label"] for item in published], ["轮内进展", "轮内进展", "终端", "研究交接"])
        self.assertEqual(published[-1]["handoff"]["finding"], "已核实")


@unittest.skipUnless(os.environ.get("RESEARCH_CONTROL_TEST_HTTP"), "requires permission for local loopback")
class ResearchControlTests(unittest.TestCase):
    def test_start_read_pause_note_resume_and_end(self):
        fixture = test_relay.RelayTests()
        fixture.setUpClass()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root = fixture.workspace / ".research-loop"
        root.mkdir()
        workspace = Workspace(fixture.workspace, root, ROOT / "scripts" / "research_loop.py")
        command = workspace.run_command

        def isolated(options):
            if options[0] == "start":
                options = [*options, "--codex", str(fixture.worker), "--state-server", fixture.server,
                           "--state-root", str(fixture.database)]
            return command(options)

        workspace.run_command = isolated
        with patch.dict(os.environ, {"RESEARCH_LOOP_TEST_MODE": "pause"}), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.url = f"http://127.0.0.1:{server.server_port}"
            server.workspace = workspace
            server.action_lock = Lock()
            service = Thread(target=server.serve_forever, daemon=True)
            service.start()

            def request(path, body=None, *, origin=None, code=200):
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=22)
                try:
                    headers = {} if body is None else {"Origin": origin or server.url, "Content-Type": "application/json"}
                    connection.request("GET" if body is None else "POST", path,
                                       None if body is None else json.dumps(body), headers)
                    response = connection.getresponse()
                    value = json.loads(response.read())
                    self.assertEqual(response.status, code, value)
                    return value
                finally:
                    connection.close()

            def until(read, predicate):
                deadline = time.monotonic() + 9
                while time.monotonic() < deadline:
                    value = read()
                    if predicate(value):
                        return value
                    time.sleep(0.08)
                self.fail(f"未到达期待的状态: {value}")

            def stop(path):
                if path:
                    data = request(path)
                    if data["status"] not in {"blocked", "budget", "finished"}:
                        request(path + "/stop", {})

            first = second = None
            try:
                self.assertEqual(request("/api/runs")["runs"], [])
                request("/api/runs", {"goal": "外站请求"}, origin="https://example.com", code=403)
                data = request("/api/runs", {"goal": "检查对象结构", "model": "test-model"})
                first = "/api/runs/" + data["id"]
                loaded = partial(request, first)
                running = until(loaded, lambda item: (item.get("activity") or {}).get("tool_starts", 0) > 0)
                self.assertEqual(running["model"], "test-model")
                messages = request(first + "/rounds/1")["messages"]
                self.assertIn("skills/object-grounded-research/SKILL.md", messages[0]["input"])
                self.assertIn("检查对象结构", messages[0]["text"])
                self.assertEqual(messages[0]["label"], "用户给出的起始问题")
                self.assertEqual(messages[1]["role"], "tool")
                request(first + "/pause", {})
                until(loaded, lambda item: item["status"] == "paused")
                request(first + "/note", {"text": "我的研究想法"})
                self.assertEqual(loaded()["notes"][0]["state"], "queued")
                request(first + "/resume", {}, code=409)
                request(first + "/resume", {"confirm": True})
                finished = until(loaded, lambda item: item["status"] == "finished")
                self.assertEqual(finished["notes"][0]["state"], "settled")
                detail = request(first + "/rounds/1")
                self.assertEqual(len(detail["attempts"]), 2)
                self.assertTrue(detail["messages"][-1].get("handoff"))
                self.assertEqual(detail["usage"]["totals_observed"]["input_tokens"], 100)

                (fixture.workspace / "worker-attempts.txt").write_text("0", encoding="utf-8")
                another = request("/api/runs", {})
                second = "/api/runs/" + another["id"]
                open_run = until(partial(request, second), lambda item: (item.get("activity") or {}).get("tool_starts", 0) > 0)
                self.assertEqual(open_run["goal"], "")
                request(second + "/stop", {})
                ended = request(second)
                self.assertEqual((ended["status"], ended["reason"]), ("finished", "user_stop"))
                self.assertTrue(request(second + "/rounds/1")["messages"])
            finally:
                try:
                    stop(first)
                    stop(second)
                finally:
                    server.shutdown()
                    service.join()
