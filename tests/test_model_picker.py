"""Keep similarly named entries distinct through the user's structured choice."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import model_picker


class ModelPickerTests(unittest.TestCase):
    def select(self, *replies, model_id=None):
        catalog = {
            "gpt-6.2-sol": (["low", "ultra"], "low"),
            "ccs-wsl/gpt-6.2-sol": (["medium", "high"], "high"),
            "ccs-gpt/gpt-6.2-sol": ([], None),
        }
        arguments = {} if model_id is None else {"model_id": model_id}
        requests = [{"method": "tools/call", "id": 90, "params": {"name": "choose_model", "arguments": arguments}}]
        requests.extend({"id": f"model-picker-{index}", "result": reply} for index, reply in enumerate(replies, 1))
        stream = StringIO("\n".join(json.dumps(message) for message in requests))
        output = StringIO()
        with patch.object(model_picker, "model_catalog", return_value=catalog), patch("sys.stdin", stream):
            with redirect_stdout(output):
                model_picker.serve()
        *forms, result = (json.loads(line) for line in output.getvalue().splitlines())
        self.assertTrue(all(form["method"] == "elicitation/create" for form in forms))
        self.assertEqual(result["id"], 90)
        return [form["params"]["requestedSchema"]["properties"] for form in forms], result["result"]

    def test_selects_the_exact_platform_route_and_only_its_supported_efforts(self):
        model = "ccs-wsl/gpt-6.2-sol"
        forms, result = self.select(
            {"action": "accept", "content": {"model_id": model}},
            {"action": "accept", "content": {"reasoning_effort": "medium"}},
        )
        self.assertEqual(forms[0]["model_id"]["enum"], ["gpt-6.2-sol", model, "ccs-gpt/gpt-6.2-sol"])
        self.assertEqual(forms[1]["reasoning_effort"]["enum"], ["medium", "high"])
        self.assertEqual(forms[1]["reasoning_effort"]["default"], "high")
        self.assertEqual(result["structuredContent"], {"status": "selected", "model_id": model,
                                                        "reasoning_effort": "medium"})

    def test_existing_route_can_change_effort_without_choosing_a_model_again(self):
        model = "ccs-wsl/gpt-6.2-sol"
        forms, result = self.select({"action": "accept", "content": {"reasoning_effort": "high"}}, model_id=model)
        self.assertEqual(list(forms[0]), ["reasoning_effort"])
        self.assertEqual(result["structuredContent"]["model_id"], model)
        _, invalid = self.select({"action": "accept", "content": {"reasoning_effort": "ultra"}}, model_id=model)
        self.assertEqual(invalid["structuredContent"], {"status": "invalid_selection"})

    def test_catalog_entry_without_efforts_needs_only_one_form(self):
        model = "ccs-gpt/gpt-6.2-sol"
        forms, result = self.select({"action": "accept", "content": {"model_id": model}})
        self.assertEqual(len(forms), 1)
        self.assertEqual(result["structuredContent"], {"status": "selected", "model_id": model,
                                                       "reasoning_effort": None})

    def test_cancel_and_short_alias_return_no_model(self):
        for reply, status in [
            ({"action": "cancel", "content": None}, "cancelled"),
            ({"action": "accept", "content": {"model_id": "sol"}}, "invalid_selection"),
        ]:
            with self.subTest(reply=reply):
                self.assertEqual(self.select(reply)[1]["structuredContent"], {"status": status})
