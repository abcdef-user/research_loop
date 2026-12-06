"""Check Codex project action installation and local history browsing."""

import json
from pathlib import Path
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from desktop_history_action import install_history_action


class HistoryActionTests(unittest.TestCase):
    def test_native_action_browses_and_saves_a_note(self):
        import tomllib

        with TemporaryDirectory() as temp:
            workspace = Path(temp) / "work space's 根"
            run = workspace / ".research-loop" / uuid4().hex
            run.mkdir(parents=True)
            state = {"version": 1, "id": run.name, "status": "ready", "reason": "",
                     "completed": 0, "last": None, "pending": None,
                     "config": {"workspace": str(workspace), "goal": "History action test"}}
            (run / "state.json").write_text(json.dumps(state), encoding="utf-8")
            receipt = install_history_action(workspace)
            self.assertEqual(receipt["status"], "installed")
            self.assertTrue(receipt["default"])
            self.assertEqual(install_history_action(workspace)["status"], "unchanged")
            config = tomllib.loads(Path(receipt["config"]).read_text(encoding="utf-8"))
            action = next(row for row in config["actions"]
                          if row["platform"] == ("win32" if os.name == "nt" else sys.platform))
            self.assertEqual(action["name"], "研究历史")
            launcher = ["powershell.exe", "-NoProfile", "-Command"] if os.name == "nt" else ["sh", "-c"]
            reply = subprocess.run([*launcher, action["command"]], cwd=workspace, capture_output=True,
                                   input="1\nn\ntry a competing explanation\n\n\n", encoding="utf-8",
                                   timeout=10, check=True)
            self.assertIn("History action test", reply.stdout)
            note, = (run / "notes").glob("*.json")
            self.assertEqual(json.loads(note.read_text(encoding="utf-8"))["text"], "try a competing explanation")
            self.assertEqual(json.loads((run / "state.json").read_text(encoding="utf-8")), state)

    def test_existing_environment_is_preserved(self):
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            original = workspace / ".codex/environments/environment.toml"
            original.parent.mkdir(parents=True)
            original.write_text('name = "Original"\n', encoding="utf-8")
            receipt = install_history_action(workspace)
            self.assertFalse(receipt["default"])
            self.assertEqual(original.read_text(encoding="utf-8"), 'name = "Original"\n')


if __name__ == "__main__":
    unittest.main()
