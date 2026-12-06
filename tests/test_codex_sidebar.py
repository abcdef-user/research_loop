"""Check native Codex history against disposable work records and stores."""

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from uuid import uuid4


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from codex_sidebar import work_threads
from run_records import records


def write_attempt(directory, number, thread_id):
    target = directory / f"round-{number:03d}"
    target.mkdir()
    (target / "context.json").write_text('{"role":"research"}', encoding="utf-8")
    attempt = target / "attempt-001"
    attempt.mkdir()
    event = {"type": "thread.started", "thread_id": thread_id}
    (attempt / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")


def write_rollout(home, directory, thread_id):
    now = datetime.now().astimezone()
    stamp = now.isoformat(timespec="milliseconds")
    folder = home / "sessions" / now.strftime("%Y/%m/%d")
    folder.mkdir(parents=True, exist_ok=True)
    turn_id = str(uuid4())
    rows = [
        ("session_meta", {"session_id": thread_id, "id": thread_id, "timestamp": stamp,
                          "cwd": str(directory), "originator": "codex_exec", "cli_version": "0.173.0",
                          "source": "exec", "model_provider": "openai"}),
        ("event_msg", {"type": "task_started", "turn_id": turn_id, "model_context_window": 10000}),
        ("event_msg", {"type": "user_message", "message": "Stored research input", "images": [],
                       "local_images": [], "text_elements": []}),
        ("event_msg", {"type": "task_complete", "turn_id": turn_id, "last_agent_message": "Stored handoff"}),
    ]
    path = folder / f"rollout-{now:%Y-%m-%dT%H-%M-%S}-{thread_id}.jsonl"
    with path.open("w", encoding="utf-8") as output:
        for kind, body in rows:
            output.write(json.dumps({"timestamp": stamp, "type": kind, "payload": body}) + "\n")
    return path, turn_id


class SidebarTests(unittest.TestCase):
    def test_reused_threads_are_listed_once_with_all_rounds(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            researcher, other = (str(uuid4()) for _ in range(2))
            write_attempt(directory, 1000, researcher)
            write_attempt(directory, 2, other)
            write_attempt(directory, 1, researcher)
            write_attempt(directory, 3, "invalid")
            mapped = work_threads(directory)
            self.assertEqual([thread for thread, _ in mapped], [researcher, other])
            self.assertEqual(mapped[0][1]["rounds"], {1, 1000})

    @unittest.skipUnless(os.environ.get("RESEARCH_LOOP_TEST_CODEX"), "requires a Codex app-server binary")
    def test_native_section_registration_is_idempotent_and_read_only_for_history(self):
        from codex_sidebar import app_server

        binary = os.environ["RESEARCH_LOOP_TEST_CODEX"]
        with TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            home = root / "codex"
            directory = root / uuid4().hex
            directory.mkdir()
            thread_id = str(uuid4())
            path, turn_id = write_rollout(home, directory, thread_id)
            original = path.read_bytes()
            for number in (1, 2):
                write_attempt(directory, number, thread_id)
            (directory / "state.json").write_text(json.dumps({"version": 1, "id": directory.name,
                "config": {"goal": "Research history test", "backend": "codex"}}), encoding="utf-8")
            env = {**os.environ, "CODEX_HOME": str(home)}
            command = [sys.executable, "-B", str(SCRIPTS / "research_loop.py"), "sidebar", "--run", str(directory),
                       "--codex", binary]
            results = [json.loads(subprocess.run(command, env=env, encoding="utf-8", capture_output=True,
                                                 check=True, timeout=20).stdout) for _ in range(2)]
            section = results[0]["section"]["id"]
            self.assertEqual(results[1]["section"]["id"], section)
            self.assertEqual(results[0]["threads"], results[1]["threads"])
            self.assertEqual(results[1]["threads"][0]["rounds"], [1, 2])
            with mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}):
                with app_server(binary) as call:
                    rows = call("thread/list", {"sectionId": section, "sourceKinds": ["exec"], "modelProviders": [],
                                                "sortKey": "section_position", "useStateDbOnly": True})["data"]
                    self.assertEqual([row["id"] for row in rows], [thread_id])
                    history = call("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]
                    self.assertEqual([turn["id"] for turn in history["turns"]], [turn_id])
                    self.assertEqual(history["status"]["type"], "notLoaded")
                record = records(directory, 1)
                self.assertEqual(record["worker_turn_id"], turn_id)
                self.assertEqual(record["worker_turn_source_line"], 2)
                self.assertEqual(record["codex_thread_url"], f"codex://threads/{thread_id}")
            current = path.read_bytes()
            self.assertTrue(current.startswith(original))
            self.assertNotIn(b'"token_count"', current[len(original):])


if __name__ == "__main__":
    unittest.main()
