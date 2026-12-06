"""Exercise the real shared-state service in a temporary workspace, with a fake worker."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from codex_worker import Events, classify
from handoff import HandoffError, read_json, select_evidence
from research_loop import discover, lock_run, make_prompt, prepare, write_json
from shared_state import SharedState


WORKER = r'''
import json, os, pathlib, sys, time

args = sys.argv[1:]
workspace = pathlib.Path(args[args.index("--cd") + 1])
result = pathlib.Path(args[args.index("--output-last-message") + 1])
counter = workspace / "worker-attempts.txt"
count = int(counter.read_text(encoding="utf-8")) + 1 if counter.exists() else 1
counter.write_text(str(count), encoding="utf-8")
sys.stdin.reconfigure(encoding="utf-8")
prompt = sys.stdin.read()
mode = os.environ.get("RESEARCH_LOOP_TEST_MODE", "normal")
assert "--output-schema" not in args

def emit(event, **fields):
    print(json.dumps({"type": event, **fields}), flush=True)

model = args[args.index("--model") + 1] if "--model" in args else None
effort = next((arg.split("=", 1)[1].strip('"') for arg in args if arg.startswith("model_reasoning_effort=")), None)
assert "agents.max_concurrent_threads_per_session=3" in args
assert "mcp_servers.research_loop_state.required=true" in args
if mode in ("reuse", "rotation", "compaction", "legacy"):
    new_session = {"reuse": 3, "rotation": 4, "compaction": 3, "legacy": 2}[mode]
    session_start = 1 if count < new_session else new_session
    thread = f"31a2453b-5cf6-7cd1-8690-{session_start:012d}"
    resumed = count != session_start
    assert ("resume" in args) == resumed
    assert f"研究接力 · 第 {count} 轮\n<research_context>" in prompt
    context = json.loads(prompt.split("<research_context>\n", 1)[1].split("\n</research_context>", 1)[0])
    assert ("按用户要求交付" in prompt) == (not resumed)
    assert ("goal" in context) == (not resumed)
    assert ("pinned_sources" in context) == (not resumed)
    if count > 1:
        previous = context["previous_round"]
        proposal = previous["optional_suggestion"]
        assert proposal["question"] == "不同窗还出现相同的弱线组合吗"
        assert proposal["topics"] == ["弱快线"]
        if mode == "legacy":
            assert "reason" not in proposal
        else:
            assert proposal["reason"] == "区分整体与局部相消"
        assert "interpretation" not in previous and "observation" not in previous["evidence"][0]
        assert "先比较窗口条件" not in prompt and "数值余量详见报告" not in prompt
        source = pathlib.Path(previous["record_file"])
        assert source.parent == result.parent
        original = json.loads(source.read_text(encoding="utf-8"))["context"]["previous_handoff"]
        assert "数值余量详见报告" in original["finding"]
        assert original["interpretation"] == "先比较窗口条件"
        assert original["evidence"][0]["observation"] == f"第 {count - 1} 次结果"
        assert "focus" not in context
        assert "直接放弃上一轮的问题和关注点" in prompt
    if mode == "reuse" and count == 2:
        assert thread in args and "follow-up from user" in prompt
        assert context["requested_deliverable"] == "更新后的交付要求"
        assert "按建议检索的测试观察" not in prompt
        evidence_file = pathlib.Path(proposal["evidence_file"])
        assert evidence_file.parent == result.parent
        evidence, = json.loads(evidence_file.read_text(encoding="utf-8"))
        assert (evidence["observation"], evidence["actor"], evidence["path"], evidence["locator"]) == (
            "按建议检索的测试观察", "older-worker", "evidence.md", "第 1 行",
        )
    elif resumed:
        assert "requested_deliverable" not in context
    rollouts = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions"
    rollouts.mkdir(parents=True, exist_ok=True)
    items = []
    if not resumed:
        items.append({"type": "session_meta", "payload": {"id": thread}})
    turn = f"turn-{count}"
    items += [
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn}},
        {"type": "token_usage_record", "payload": {"turn_id": turn, "response_id": f"response-{count}",
            "usage": {"input_tokens": 100 * count, "output_tokens": 20 * count, "cached_input_tokens": 40 * count}}},
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn}},
    ]
    if mode == "compaction" and count == 2:
        items.insert(-1, {"type": "compacted", "payload": {"message": "Saved replacement context"}})
    with (rollouts / f"rollout-{thread}.jsonl").open("a", encoding="utf-8") as output:
        for item in items:
            print(json.dumps(item), file=output)
else:
    thread = f"fake-{count}"
emit("thread.started", thread_id=thread, model=model, effort=effort)
if mode == "rate":
    emit("turn.failed", error={"message": "HTTP 429 rate limit, Retry-After: 60"})
    sys.exit(1)
if mode == "transient" and count == 1:
    emit("turn.failed", error={"message": "HTTP 503 temporarily unavailable"})
    sys.exit(1)
if mode == "effects":
    emit("item.started", item={"type": "command_execution", "id": "executed"})
    emit("turn.failed", error={"message": "HTTP 503 service unavailable"})
    sys.exit(1)
if mode == "timeout":
    time.sleep(60)
if mode == "pause" and count == 1:
    emit("item.started", item={"type": "command_execution", "id": "running"})
    time.sleep(60)
if mode == "without_limits":
    assert model == "selected-test-model"
if mode in ("tool_budget", "tool_budget_finished", "without_limits"):
    for item in range(25 if mode == "without_limits" else 5):
        emit("item.started", item={"type": "command_execution", "id": str(item)})
    if mode == "tool_budget":
        time.sleep(60)
if mode == "conflict":
    deadline = time.monotonic() + 10
    while not (workspace / "concurrent-write-done").exists():
        if time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(0.025)

if mode == "normal" and count == 2:
    assert prompt.count("不同窗还出现相同的弱线组合吗") == 1
    assert "前一位观测到弱线残差" in prompt

next_step = "stop"
if mode == "normal" and count == 1:
    next_step = "review"
elif count < {"reuse": 2, "rotation": 4, "compaction": 4, "legacy": 2}.get(mode, 0):
    next_step = "research"
elif mode in ("tokens", "tool_budget_finished") or (mode == "without_limits" and count < 4):
    next_step = "research"

handoff = {
    "question": "弱线相消的条件",
    "finding": ("前一位观测到弱线残差" if count == 1 else "新窗口给出可区分的结果") + "。数值余量详见报告。",
    "interpretation": "先比较窗口条件",
    "evidence": [{
        "observation": f"第 {count} 次结果", "conditions": "弱场和中央两站",
        "kind": "diagnosis", "path": "evidence.md" if mode != "bad_path" else "../outside.md",
        "locator": f"行 {count}", "focus": ["弱快线"],
    }],
    "next": next_step,
    "next_question": "不同窗还出现相同的弱线组合吗",
    "next_focus": ["弱快线"],
    "reason": "进入一项可区分的比较" if count == 1 else "已记录本轮的边界",
}
if mode != "legacy":
    handoff["next_reason"] = "区分整体与局部相消"
if mode == "open_start":
    sys.path.insert(0, os.environ["RESEARCH_LOOP_TEST_SCRIPTS"])
    from shared_state import SharedState
    context = json.loads(prompt.split("<research_context>\n", 1)[1].split("\n</research_context>", 1)[0])
    assert "goal" not in context
    assert "research_loop_state" in prompt
    assert "已有项目观察" not in prompt
    assert all("summary" not in entry for entry in context["recent_judgments"])
    judgments = {entry["id"] for entry in context["recent_judgments"]}
    assert "earlier-judgment" in judgments
    assert ("worker-judgment" in judgments) == (count > 1)
    overrides = dict(arg.split("=", 1) for arg in args if arg.startswith("mcp_servers.research_loop_state."))
    key = "mcp_servers.research_loop_state."
    shared_config = {"node": json.loads(overrides[key + "command"]),
        "state_server": json.loads(overrides[key + "args"])[0],
        "state_root": json.loads(overrides[key + "env.PROJECT_STATE_ROOT"]),
        "workspace": str(workspace), "project": context["shared_state"]["project_id"]}
    with SharedState(shared_config, result.parent / "worker-state.log") as shared:
        revision, decisions = shared.view(1)
        assert any(row["decisionId"] == "earlier-judgment" for row in decisions)
        if count == 1:
            shared.call("project_record_decision", decisionId="worker-judgment", subject="另一个对象关系",
                        decision="观察到的关系值得核对", actorId="open-start-worker", expectedRevision=revision)
    handoff.update(question="", evidence=[], next_question="", next_focus=[], next_reason="",
                   next="review" if count == 1 else "stop")
payload = json.dumps(handoff, ensure_ascii=False)
if mode == "open_start":
    payload = "```json\n" + payload + "\n```\n"
result.write_text(payload, encoding="utf-8")
if mode == "without_limits" and count == 1:
    emit("turn.completed")
else:
    input_tokens = 300_000 if mode == "without_limits" else 100
    emit("turn.completed", usage={"input_tokens": input_tokens, "cached_input_tokens": 40, "output_tokens": 20})
'''


class RelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = os.environ.get("RESEARCH_LOOP_TEST_SERVER") or discover()[0]
        if not cls.server:
            raise unittest.SkipTest("set RESEARCH_LOOP_TEST_SERVER to a Project Shared State MCP server")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.workspace = self.base / "quantum thermalization"
        self.workspace.mkdir()
        (self.workspace / "evidence.md").write_text("具备原始观察的测试文件\n", encoding="utf-8")
        (self.base / "outside.md").write_text("outside\n", encoding="utf-8")
        self.database = self.base / "db"
        self.database.mkdir()
        if os.name == "nt":
            self.worker = self.base / "fake-codex.cmd"
            (self.base / "fake-codex.py").write_text(WORKER, encoding="utf-8")
            self.worker.write_text(f'@echo off\n"{sys.executable}" -B "%~dp0fake-codex.py" %*\n', encoding="utf-8")
        else:
            self.worker = self.base / "fake-codex"
            self.worker.write_text(f"#!{sys.executable}\n" + WORKER, encoding="utf-8")
            self.worker.chmod(0o700)
        self.start_args = [
            "start", "--workspace", str(self.workspace), "--project", "test-research",
            "--goal", "以证据推进量子热化研究的一条问题", "--focus", "弱快线", "--source", "evidence.md",
            "--codex", str(self.worker), "--state-server", self.server, "--state-root", str(self.database),
        ]

    def run_cli(self, args, *, mode="normal", ok=True):
        env = {**os.environ, "RESEARCH_LOOP_TEST_MODE": mode, "RESEARCH_LOOP_TEST_SCRIPTS": str(SCRIPTS)}
        if mode in ("reuse", "rotation", "compaction", "legacy"):
            env["CODEX_HOME"] = str(self.base / "codex")
        child = subprocess.run([sys.executable, "-B", str(SCRIPTS / "research_loop.py"), *args],
                               env=env, capture_output=True, text=True, encoding="utf-8", timeout=55)
        if ok:
            self.assertEqual(child.returncode, 0, child.stderr)
        else:
            self.assertEqual(child.returncode, 2, child.stderr)
        return json.loads(child.stdout) if child.stdout else child.stderr

    def run_directory(self) -> Path:
        return next((self.workspace / ".research-loop").iterdir())

    def open_shared(self, directory: Path) -> SharedState:
        state = read_json(directory / "state.json")
        return SharedState(state["config"], self.base / "mcp.log")

    def test_open_start_can_register_and_resume_without_proposing_a_question(self):
        args = self.start_args.copy()
        index = args.index("--goal")
        del args[index:index + 2]
        preview = self.run_cli([*args, "--dry-run"])
        self.assertEqual(preview["context"]["goal"], "")
        with self.open_shared(Path(preview["run"])) as shared:
            shared.call("project_record_decision", decisionId="earlier-judgment", subject="先前的判断",
                        decision="已有项目观察", actorId="earlier-researcher")
        summary = self.run_cli(["resume", "--run", preview["run"]], mode="open_start")
        self.assertEqual((summary["status"], summary["completed_rounds"]), ("finished", 2))
        history = self.run_cli(["history", "--run", preview["run"]])
        self.assertEqual(history["goal"], "")
        self.assertEqual([row["question"] for row in history["rounds"]], ["", ""])

    def test_two_fresh_workers_and_readback(self):
        summary = self.run_cli(self.start_args)
        self.assertEqual(summary["completed_rounds"], 2)
        self.assertEqual(summary["worker_attempts"], 2)
        self.assertEqual(summary["reported_usage"], {"input_tokens": 200, "cached_input_tokens": 80, "output_tokens": 40})
        directory = self.run_directory()
        context = read_json(directory / "round-002/context.json")
        self.assertEqual(context["role"], "review")
        self.assertEqual(context["previous_handoff"]["proposed_question"], "不同窗还出现相同的弱线组合吗")
        self.assertNotIn("working_question", context)
        with self.open_shared(directory) as shared:
            revision, records = shared.view(1)
        self.assertEqual(revision, 4)
        bodies = [json.loads(record["decision"]) for record in records]
        self.assertEqual([body["worker_thread_id"] for body in bodies], ["fake-2", "fake-1"])
        self.assertTrue(all(record["status"] == "proposed" for record in records))

        listing = self.run_cli(["history", "--workspace", str(self.workspace)])
        self.assertEqual([Path(run["run"]) for run in listing["runs"]], [directory])
        checkpoint = directory / "state.json"
        before = checkpoint.read_bytes()
        history = self.run_cli(["history", "--run", str(directory)])
        self.assertEqual([(item["round"], item["role"]) for item in history["rounds"]], [(1, "research"), (2, "review")])
        detail = self.run_cli(["history", "--run", str(directory), "--round", "1"])["rounds"][0]
        self.assertEqual(detail["finding"], "前一位观测到弱线残差。数值余量详见报告。")
        self.assertEqual(detail["worker_thread_id"], "fake-1")
        latest = self.run_cli(["history", "--run", str(directory), "--round", "2"])["rounds"][0]
        self.assertEqual(latest["worker_thread_id"], "fake-2")
        self.assertEqual(detail["evidence"][0]["path"], "evidence.md")
        self.assertEqual(Path(detail["result_file"]), directory / "round-001/attempt-001/result.json")
        self.assertEqual(checkpoint.read_bytes(), before)

    def test_resumed_codex_round_excludes_prior_usage_and_delivers_human_note(self):
        args = self.start_args.copy()
        args[args.index("--focus") + 1] = "区域记忆"
        first = self.run_cli([*args, "--one-round"], mode="reuse")
        directory = first["run"]
        with self.open_shared(Path(directory)) as shared:
            shared.call("project_record_decision", decisionId="earlier-evidence", subject="旧窗观察",
                        actorId="older-worker", decision=json.dumps({
                            "kind": "research-loop-handoff", "question": "旧窗观察",
                            "evidence": [{"observation": "按建议检索的测试观察", "conditions": "弱场",
                                          "kind": "diagnosis", "path": "evidence.md", "locator": "第 1 行",
                                          "focus": ["弱快线"]}],
                        }, ensure_ascii=False))
        note = self.run_cli(["note", "--run", directory, "follow-up from user"])
        final = self.run_cli(["resume", "--run", directory, "--one-round", "--deliverable", "更新后的交付要求"], mode="reuse")
        self.assertEqual(final["completed_rounds"], 2)
        self.assertEqual(final["reported_usage"], {"input_tokens": 300, "cached_input_tokens": 120, "output_tokens": 60})
        records = [self.run_cli(["record", "--run", directory, "--round", str(n)], mode="reuse") for n in (1, 2)]
        self.assertEqual(records[0]["worker_thread_id"], records[1]["worker_thread_id"])
        self.assertEqual([r["usage"]["first_observed_input_tokens"] for r in records], [100, 200])
        self.assertTrue(all(Path(r["usage_file"]).is_file() for r in records))
        evidence_file = Path(records[1]["context"]["suggestion_evidence_file"])
        self.assertTrue(evidence_file.is_file())
        self.assertNotIn("按建议检索的测试观察", json.dumps(records[1]["context"], ensure_ascii=False))
        self.assertIsNone(records[1]["usage"]["totals_observed"]["cache_write_input_tokens"])
        self.assertIn(note["id"], read_json(Path(directory) / "state.json")["settled_notes"])

    def test_codex_reuses_at_most_three_dispatches(self):
        result = self.run_cli(self.start_args, mode="rotation")
        self.assertEqual((result["status"], result["completed_rounds"], result["worker_attempts"]), ("finished", 4, 4))
        records = [read_json(Path(result["run"]) / f"round-{n:03d}/attempt-{n:03d}/input.json") for n in range(1, 5)]
        thread = records[1]["resume_thread_id"]
        self.assertTrue(thread)
        self.assertEqual([r["resume_thread_id"] for r in records], [None, thread, thread, None])

    def test_codex_rotates_after_recorded_context_compaction(self):
        result = self.run_cli(self.start_args, mode="compaction")
        self.assertEqual((result["status"], result["completed_rounds"]), ("finished", 4))
        records = [read_json(Path(result["run"]) / f"round-{n:03d}/attempt-{n:03d}/input.json") for n in range(1, 5)]
        first = records[1]["resume_thread_id"]
        second = records[3]["resume_thread_id"]
        self.assertTrue(first and second and first != second)
        self.assertEqual([r["resume_thread_id"] for r in records], [None, first, None, second])

    def test_legacy_worker_with_unknown_dispatch_count_starts_a_fresh_session(self):
        result = self.run_cli([*self.start_args, "--one-round"], mode="legacy")
        directory = Path(result["run"])
        state_path = directory / "state.json"
        state = read_json(state_path)
        worker = state["workers"]["research"]
        del worker["dispatches"], worker["requirements"]
        write_json(state_path, state)
        final = self.run_cli(["resume", "--run", str(directory)], mode="legacy")
        self.assertEqual((final["status"], final["completed_rounds"]), ("finished", 2))
        self.assertIsNone(read_json(directory / "round-002/attempt-002/input.json")["resume_thread_id"])

    def test_background_controller_survives_the_launcher_and_keeps_the_run_lock(self):
        receipt = self.run_cli([*self.start_args, "--background"], mode="pause")
        directory = Path(receipt["run"])
        deadline = time.monotonic() + 10
        while not (self.workspace / "worker-attempts.txt").is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        try:
            self.assertTrue((self.workspace / "worker-attempts.txt").is_file())
            self.assertEqual(self.run_cli(["status", "--run", str(directory)])["status"], "running")
            duplicate = self.run_cli(["resume", "--background", "--run", str(directory)], ok=False)
            self.assertIn("already has an active controller", duplicate)
        finally:
            self.run_cli(["pause", "--run", str(directory)])
            deadline = time.monotonic() + 10
            while read_json(directory / "state.json")["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertEqual(read_json(directory / "state.json")["status"], "paused")
        if os.name == "nt":
            from ctypes import WinDLL, wintypes

            kernel = WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            process = kernel.OpenProcess(0x00100000, False, receipt["controller_pid"])
            if process:
                try:
                    self.assertEqual(kernel.WaitForSingleObject(process, 10000), 0)
                finally:
                    kernel.CloseHandle(process)

    def test_rate_limit_pauses_and_preserves_reset_delay(self):
        summary = self.run_cli(self.start_args, mode="rate", ok=False)
        self.assertEqual((summary["reason"], summary["worker_attempts"]), ("rate_limit", 1))
        self.assertGreater(summary["retry_at"] - time.time(), 50)
        error = self.run_cli(["resume", "--run", str(self.run_directory())], ok=False)
        self.assertIn("retry is available", error)
        with self.open_shared(self.run_directory()) as shared:
            self.assertEqual(shared.view(1), (0, []))

    def test_default_run_continues_without_limits_and_uses_selected_model(self):
        summary = self.run_cli([*self.start_args, "--model", "selected-test-model"], mode="without_limits")
        self.assertEqual((summary["reason"], summary["completed_rounds"]), ("researcher_stop", 4))
        self.assertEqual(summary["worker_attempts"], 4)
        self.assertEqual(summary["attempts_without_usage"], 1)
        self.assertEqual(summary["reported_usage"]["input_tokens"], 900_000)
        state = read_json(self.run_directory() / "state.json")
        self.assertIsNone(state["deadline"])
        for option in ("rounds", "seconds", "round_seconds", "max_tokens", "tool_limit"):
            self.assertIsNone(state["config"][option], option)

    def test_choose_a_new_model_for_the_next_round_in_the_same_run(self):
        first_model = "gpt-6.2-sol"
        next_model = "ccs-wsl/gpt-6.2-sol"
        first = self.run_cli([*self.start_args, "--one-round", "--model", first_model, "--reasoning-effort", "high",
                              "--deliverable", "保留竞争解释"])
        self.assertEqual((first["status"], first["reason"], first["completed_rounds"]), ("ready", "round_complete", 1))
        self.assertEqual(first["model"], first_model)
        self.assertEqual(first["reasoning_effort"], "high")
        self.assertEqual(first["last_finding"], "前一位观测到弱线残差。数值余量详见报告。")
        directory = Path(first["run"])
        self.assertFalse((directory / "round-002").exists())
        second = self.run_cli(["resume", "--run", str(directory), "--one-round", "--model", next_model,
                               "--reasoning-effort", "medium", "--deliverable", "补全交叉项复算"])
        self.assertEqual((second["status"], second["completed_rounds"], second["worker_attempts"]), ("finished", 2, 2))
        self.assertEqual(second["run"], first["run"])
        self.assertEqual(second["deliverable"], "补全交叉项复算")
        self.assertEqual(read_json(directory / "round-001/context.json")["requested_deliverable"], "保留竞争解释")
        self.assertEqual(read_json(directory / "round-002/context.json")["requested_deliverable"], "补全交叉项复算")
        for round_number, (expected_model, effort) in enumerate(((first_model, "high"), (next_model, "medium")), 1):
            log = directory / f"round-{round_number:03}" / f"attempt-{round_number:03}" / "events.jsonl"
            with log.open(encoding="utf-8") as events:
                started = json.loads(next(events))
                self.assertEqual((started["model"], started["effort"]), (expected_model, effort))
        with self.open_shared(directory) as shared:
            self.assertEqual(shared.view(1)[0], 4)

    def test_pause_active_worker_and_report_progress(self):
        preview = self.run_cli([*self.start_args, "--dry-run"])
        directory = preview["run"]
        resume = ["resume", "--run", directory, "--one-round"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(self.run_cli, resume, mode="pause", ok=False)
            deadline = time.monotonic() + 8
            while True:
                progress = self.run_cli(["status", "--run", directory])
                if progress["activity"] and progress["activity"].get("last_tool") == "command_execution":
                    break
                self.assertLess(time.monotonic(), deadline, "worker never reported its current command")
                time.sleep(0.025)
            self.assertEqual(progress["activity"]["last_tool_event"], "item.started")
            self.assertEqual(progress["activity"]["worker_thread_id"], "fake-1")
            history = self.run_cli(["history", "--run", directory])
            self.assertEqual((history["status"], history["rounds"]), ("running", []))
            self.assertTrue(self.run_cli(["pause", "--run", directory])["pause_requested"])
            paused = running.result(timeout=5)
        self.assertEqual((paused["status"], paused["reason"], paused["completed_rounds"]), ("paused", "user_pause", 0))
        self.assertTrue(paused["needs_retry_confirmation"])
        with self.open_shared(Path(directory)) as shared:
            shared.call("project_record_decision", decisionId="PROJECT-MODULE-example", subject="Example research topic",
                        decision="Long topic body " * 300, evidence=["evidence.md"], actorId="researcher", expectedRevision=0)
        continued = self.run_cli([*resume, "--retry-round", "--model", "after-pause"], mode="pause")
        self.assertEqual((continued["status"], continued["model"]), ("finished", "after-pause"))
        self.assertFalse(continued["pause_requested"])
        first = read_json(Path(directory) / "round-001/attempt-001/input.json")
        retried = read_json(Path(directory) / "round-001/attempt-002/input.json")
        self.assertEqual(first["context"]["shared_state"]["revision"], 0)
        self.assertEqual(retried["context"]["shared_state"]["revision"], 1)
        self.assertEqual(retried["context"]["shared_state"]["entries"], [
            {"decision_id": "PROJECT-MODULE-example", "subject": "Example research topic", "sources": ["evidence.md"]},
        ])
        self.assertIn("project_open_session", retried["prompt"])
        self.assertIn("project_get_surface", retried["prompt"])

    def test_reads_the_published_handoff_after_a_local_checkpoint_diverges(self):
        started = self.run_cli([*self.start_args, "--one-round"])
        directory = Path(started["run"])
        path = directory / "state.json"
        state = read_json(path)
        last = state["last"]
        last["body"]["next_question"] = "陈旧检查点中的问题"
        write_json(path, state)
        with self.open_shared(directory) as shared:
            _, rows = shared.view(1)
            metadata = {key: value for key, value in rows[0].items() if key != "decision"}
            verified = shared.handoff(metadata, last)
        self.assertEqual(verified["body"]["next_question"], "不同窗还出现相同的弱线组合吗")
        result = self.run_cli(["resume", "--run", str(directory)])
        self.assertEqual(result["completed_rounds"], 2)
        sent = read_json(directory / "round-002/attempt-002/input.json")
        self.assertEqual(sent["context"]["previous_handoff"]["proposed_question"], "不同窗还出现相同的弱线组合吗")
        self.assertEqual(sent["context"]["shared_state"]["previous_decision"], last["id"])

    def test_dsh_rounds_publish_through_the_same_controller(self):
        def dispatch(args, following, expected_prompt):
            handoff = {
                "question": "弱线相消的条件",
                "finding": "同一原件支持新的比较",
                "interpretation": "先比较窗口条件",
                "evidence": [{"observation": "一次有出处的观察", "conditions": "中央两站",
                              "kind": "diagnosis", "path": "evidence.md", "locator": "行 1", "focus": ["弱快线"]}],
                "next": following, "next_question": "核对第二个窗口", "next_focus": [], "reason": "按证据接力",
            }
            worker_reply = [
                {"type": "event", "event": {"type": "thread.started", "thread_id": f"dsh-{following}"}},
                {"type": "result", "handoff": handoff},
            ]
            child = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "research_loop.py"), *args],
                input="".join(json.dumps(event) + "\n" for event in worker_reply),
                capture_output=True, encoding="utf-8", timeout=20,
            )
            self.assertEqual(child.returncode, 0, child.stderr or child.stdout)
            request, summary = child.stdout.split("\n", 1)
            frame = json.loads(request)
            self.assertEqual(frame["type"], "dsh_worker")
            self.assertIn(expected_prompt, frame["prompt"])
            return json.loads(summary)

        first = dispatch([*self.start_args, "--backend", "dsh", "--one-round",
                          "--provider", "provider-a", "--model", "same-model"], "review", "以证据推进")
        self.assertEqual((first["status"], first["completed_rounds"], first["attempts_without_usage"]), ("ready", 1, 1))
        second = dispatch(["resume", "--run", first["run"], "--one-round",
                           "--provider", "provider-b", "--model", "same-model"], "stop", "核对第二个窗口")
        self.assertEqual((second["status"], second["completed_rounds"], second["run"]), ("finished", 2, first["run"]))
        with self.open_shared(Path(first["run"])) as shared:
            revision, records = shared.view(1)
        self.assertEqual(revision, 4)
        self.assertEqual([json.loads(record["decision"])["worker_provider"] for record in records],
                         ["provider-b", "provider-a"])

    def test_early_transient_gets_one_bounded_retry(self):
        summary = self.run_cli(self.start_args, mode="transient")
        self.assertEqual((summary["completed_rounds"], summary["worker_attempts"]), (1, 2))
        self.assertEqual(summary["attempts_without_usage"], 1)
        self.assertEqual(len(list((self.run_directory() / "round-001").glob("attempt-*"))), 2)

    def test_after_tool_failure_requires_a_deliberate_resume(self):
        summary = self.run_cli(self.start_args, mode="effects", ok=False)
        self.assertEqual((summary["reason"], summary["worker_attempts"]), ("worker_may_have_acted", 1))
        self.assertTrue(summary["needs_retry_confirmation"])
        error = self.run_cli(["resume", "--run", str(self.run_directory())], ok=False)
        self.assertIn("--retry-round", error)

    def test_token_gate_preserves_completed_handoff(self):
        summary = self.run_cli([*self.start_args, "--max-tokens", "110"], mode="tokens", ok=False)
        self.assertEqual(summary["reason"], "reported_token_budget")
        self.assertEqual(summary["completed_rounds"], 1)
        self.assertEqual(summary["worker_attempts"], 1)
        self.assertIsNotNone(summary["last_handoff"])

    def test_revision_conflict_reuses_the_worker_result(self):
        self.run_cli([*self.start_args, "--dry-run"])
        directory = self.run_directory()
        self.assertFalse((self.workspace / "worker-attempts.txt").exists())
        with ThreadPoolExecutor(max_workers=1) as pool:
            relay = pool.submit(self.run_cli, ["resume", "--run", str(directory)], mode="conflict")
            deadline = time.monotonic() + 8
            while not (self.workspace / "worker-attempts.txt").exists():
                self.assertLess(time.monotonic(), deadline, "worker never started")
                time.sleep(0.025)
            with self.open_shared(directory) as shared:
                shared.call("project_record_decision", subject="Concurrent update", decision="A separate observation",
                            actorId="separate-researcher", expectedRevision=0)
            (self.workspace / "concurrent-write-done").touch()
            summary = relay.result(timeout=12)
        self.assertEqual(summary["worker_attempts"], 1)
        with self.open_shared(directory) as shared:
            revision, records = shared.view(1)
        self.assertEqual(revision, 3)
        self.assertEqual(len(records), 2)

    def test_published_round_is_recovered_without_a_new_event(self):
        self.run_cli(self.start_args, mode="transient")
        directory = self.run_directory()
        state = read_json(directory / "state.json")
        # Represent a crash after the atomic state transaction, before its local checkpoint.
        state["pending"] = {
            "number": 1, "role": "research", "revision": 0, "active_attempt": None,
            "retried": True, "publishing": True, "body": state["last"]["body"], "usage_unreported": False,
        }
        state.update(status="paused", completed=0, last=None)
        write_json(directory / "state.json", state)
        summary = self.run_cli(["resume", "--run", str(directory)])
        self.assertEqual(summary["worker_attempts"], 2)
        with self.open_shared(directory) as shared:
            revision, records = shared.view(1)
        self.assertEqual(revision, 2)
        self.assertEqual(len(records), 1)

    def test_worker_timeout_and_invalid_source(self):
        stopped = self.run_cli([*self.start_args, "--round-seconds", "1"], mode="timeout", ok=False)
        self.assertEqual(stopped["reason"], "timeout")
        invalid = self.run_cli(self.start_args, mode="bad_path", ok=False)
        self.assertEqual(invalid["reason"], "invalid_handoff")
        self.assertIsNone(invalid["last_handoff"])

    def test_tool_start_gate_interrupts_the_worker(self):
        summary = self.run_cli([*self.start_args, "--tool-limit", "3"], mode="tool_budget", ok=False)
        self.assertEqual(summary["reason"], "tool_budget")
        self.assertTrue(summary["needs_retry_confirmation"])
        self.assertEqual(summary["completed_rounds"], 0)

    def test_completed_result_at_tool_gate_is_preserved(self):
        summary = self.run_cli([*self.start_args, "--tool-limit", "3"], mode="tool_budget_finished", ok=False)
        self.assertEqual(summary["reason"], "tool_budget")
        self.assertEqual(summary["completed_rounds"], 1)
        self.assertIsNotNone(summary["last_handoff"])


class LocalPolicyTests(unittest.TestCase):
    def test_continuation_keeps_project_evidence_when_suggestion_narrows(self):
        def evidence(path, focus):
            return {"path": path, "locator": "§2", "kind": "diagnosis", "focus": [focus],
                    "observation": "观察", "conditions": "有限链"}

        previous = {"id": "previous", "revision": 3, "actor": "worker", "body": {
            "question": "末态投影", "finding": "读数发生改变", "interpretation": "传播相位改变",
            "evidence": [], "next": "research", "next_question": "同一末态的相位从何处产生？",
            "next_focus": ["末态相位"], "reason": "已有路径分解",
        }}
        decisions = [{"decisionId": "previous"}]
        for revision, path, focus in ((1, "bulk.md", "区域记忆"), (2, "phase.md", "末态相位"),
                                      (3, "both.md", "区域记忆")):
            item = evidence(path, focus)
            if path == "both.md":
                item["focus"].append("末态相位")
            body = {"kind": "research-loop-handoff", "evidence": [item]}
            decisions.append({"decisionId": f"earlier-{revision}", "revision": revision,
                              "decision": json.dumps(body)})
        shared = Mock()
        shared.view.return_value = (3, decisions)
        shared.handoff.return_value = previous

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            state = {"last": previous, "pending": None, "completed": 1, "config": {
                "pages": 1, "goal": "解释区域记忆", "focus": [], "workspace": temporary,
                "project": "research", "sources": [],
            }}
            suggestion_evidence = prepare(directory, state, shared)
            context = read_json(directory / "round-002/context.json")
            self.assertEqual({item["path"] for item in context["project_evidence"]}, {"bulk.md", "both.md"})
            self.assertEqual({item["path"] for item in suggestion_evidence}, {"phase.md", "both.md"})
            prompt = make_prompt("research", context, workspace=directory, round_number=2, previous_requirements={})
            self.assertIn("尚未检验的条件", prompt)
            self.assertIn("bulk.md", prompt)
            self.assertIn("both.md", prompt)
            self.assertNotIn("phase.md", prompt)
            self.assertIn(previous["body"]["next_question"], prompt)

    def test_each_run_has_its_own_lock(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as locks:
            runs = [Path(temporary) / f"run-{number}" for number in range(6)]
            for run in runs:
                run.mkdir()
                locks.enter_context(lock_run(run))
            with self.assertRaisesRegex(HandoffError, "already has an active"):
                with lock_run(runs[0]):
                    self.fail("the same run acquired a second lock")

    def test_known_api_failures_are_not_transport_retries(self):
        self.assertEqual(classify(Events(), "HTTP 401: unauthorized"), ("authentication", None))
        self.assertEqual(classify(Events(), "HTTP 429 insufficient_quota"), ("quota", None))
        self.assertEqual(classify(Events(possible_effects=True), "HTTP 503 service unavailable")[0],
                         "worker_may_have_acted")
        self.assertEqual(classify(Events(), "HTTP 503, try again in 5 minutes"), ("transport", 300))

    def test_retrieval_prefers_relevant_older_evidence(self):
        body = {"kind": "research-loop-handoff", "question": "有限窗", "evidence": [{
            "observation": "弱快线相消", "conditions": "弱场", "kind": "diagnosis",
            "path": "report.md", "locator": "§2", "focus": ["弱快线"],
        }]}
        records = [
            {"decisionId": "new", "revision": 10, "decision": json.dumps({
                "kind": "project-module", "name": "畴取向", "document": "new.md", "gap": "边界条件",
            })},
            {"decisionId": "old", "revision": 1, "decision": json.dumps(body)},
        ]
        self.assertEqual([entry["id"] for entry in select_evidence(records, "有限窗涨落", ["弱快线"], None)], ["old"])


if __name__ == "__main__":
    unittest.main()
