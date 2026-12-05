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


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from codex_worker import Events, classify
from handoff import HandoffError, read_json, select_evidence
from research_loop import discover, lock_run, write_json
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

def emit(event, **fields):
    print(json.dumps({"type": event, **fields}), flush=True)

model = args[args.index("--model") + 1] if "--model" in args else None
effort = next((arg.split("=", 1)[1].strip('"') for arg in args if arg.startswith("model_reasoning_effort=")), None)
assert "agents.max_concurrent_threads_per_session=3" in args
emit("thread.started", thread_id=f"fake-{count}", model=model, effort=effort)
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
    assert "不同窗还出现相同的弱线组合吗" in prompt
    assert "前一位观测到弱线残差" in prompt

next_step = "stop"
if mode == "normal" and count == 1:
    next_step = "review"
elif mode in ("tokens", "tool_budget_finished") or (mode == "without_limits" and count < 4):
    next_step = "research"

handoff = {
    "question": "弱线相消的条件",
    "finding": "前一位观测到弱线残差" if count == 1 else "新窗口给出可区分的结果",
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
result.write_text(json.dumps(handoff, ensure_ascii=False), encoding="utf-8")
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
        env = {**os.environ, "RESEARCH_LOOP_TEST_MODE": mode}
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

    def test_two_fresh_workers_and_readback(self):
        summary = self.run_cli(self.start_args)
        self.assertEqual(summary["completed_rounds"], 2)
        self.assertEqual(summary["worker_attempts"], 2)
        self.assertEqual(summary["reported_usage"], {"input_tokens": 200, "cached_input_tokens": 80, "output_tokens": 40})
        directory = self.run_directory()
        context = read_json(directory / "round-002/context.json")
        self.assertEqual(context["role"], "review")
        self.assertEqual(context["working_question"], "不同窗还出现相同的弱线组合吗")
        with self.open_shared(directory) as shared:
            revision, records = shared.view(1)
        self.assertEqual(revision, 4)
        bodies = [json.loads(record["decision"]) for record in records]
        self.assertEqual([body["worker_thread_id"] for body in bodies], ["fake-2", "fake-1"])
        self.assertTrue(all(record["status"] == "proposed" for record in records))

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
        self.assertEqual(first["last_finding"], "前一位观测到弱线残差")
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
            self.assertTrue(self.run_cli(["pause", "--run", directory])["pause_requested"])
            paused = running.result(timeout=5)
        self.assertEqual((paused["status"], paused["reason"], paused["completed_rounds"]), ("paused", "user_pause", 0))
        self.assertTrue(paused["needs_retry_confirmation"])
        continued = self.run_cli([*resume, "--retry-round", "--model", "after-pause"], mode="pause")
        self.assertEqual((continued["status"], continued["model"]), ("finished", "after-pause"))
        self.assertFalse(continued["pause_requested"])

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
