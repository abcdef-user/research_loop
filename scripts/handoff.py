"""Bounded handoffs and deterministic selection from the shared surface."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re


class HandoffError(ValueError):
    """A worker result cannot be safely used as a handoff."""


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def parse_worker_result(text: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        blocks = re.findall(r"^```(?:json)?[ \t]*\r?\n([\s\S]*?)^```[ \t]*\r?$", text, re.MULTILINE | re.IGNORECASE)
        if len(blocks) != 1:
            raise
        return json.loads(blocks[0])


def read_worker_result(path: Path):
    return parse_worker_result(path.read_text(encoding="utf-8"))


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def user_question(context: dict) -> str | None:
    question = context.get("user_question")
    if not question and not context.get("previous_handoff"):
        question = context.get("working_question")  # Older round records.
    goal = context.get("goal") or ""
    return question if question not in (goal, goal[:350]) else None


def round_input_topic(context: dict) -> tuple[str | None, str]:
    if previous := context.get("previous_handoff"):
        return previous.get("proposed_question") or None, "上一轮建议"
    if question := user_question(context):
        return question, "用户给出的起始问题"
    return context.get("goal") or None, "用户给出的起始问题"


def digest(value) -> str:
    return hashlib.sha256(compact(value).encode("utf-8")).hexdigest()


def bounded_text(value, label: str, limit: int, *, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise HandoffError(f"invalid {label}: expected text up to {limit} characters")
    return value.strip()


def workspace_file(workspace: Path, value: str) -> str:
    path = workspace / value
    resolved = path.resolve()
    if not resolved.is_relative_to(workspace) or not resolved.is_file():
        raise HandoffError(f"evidence path is not a file in this workspace: {value}")
    return resolved.relative_to(workspace).as_posix()


def _tags(value) -> list[str]:
    if not isinstance(value, list) or len(value) > 6:
        raise HandoffError("focus must contain at most six terms")
    return list(dict.fromkeys(bounded_text(term, "focus term", 60) for term in value))


def validate(value, workspace: Path) -> dict:
    keys = {"question", "finding", "interpretation", "evidence", "next", "next_question", "next_focus", "reason"}
    if not isinstance(value, dict) or value.keys() - {"next_reason"} != keys:
        raise HandoffError("final result does not have the handoff fields")
    result = {
        "question": bounded_text(value["question"], "question", 350, empty=True),
        "finding": bounded_text(value["finding"], "finding", 700, empty=True),
        "interpretation": bounded_text(value["interpretation"], "interpretation", 650, empty=True),
        "next_question": bounded_text(value["next_question"], "next question", 350, empty=True),
        "next_focus": _tags(value["next_focus"]),
        "reason": bounded_text(value["reason"], "reason", 550),
    }
    if "next_reason" in value:
        result["next_reason"] = bounded_text(value["next_reason"], "next suggestion reason", 550, empty=True)
    action = value["next"]
    if action not in ("research", "review", "stop", "blocked"):
        raise HandoffError("invalid continuation")
    result["next"] = action
    evidence = value["evidence"]
    if not isinstance(evidence, list) or len(evidence) > 3:
        raise HandoffError("a handoff may contain at most three evidence items")
    result["evidence"] = []
    for item in evidence:
        item_keys = {"observation", "conditions", "kind", "path", "locator", "focus"}
        if not isinstance(item, dict) or item.keys() != item_keys:
            raise HandoffError("invalid evidence fields")
        kind = item["kind"]
        if kind not in ("derivation", "exploration", "confirmation", "diagnosis", "review"):
            raise HandoffError("unknown evidence kind")
        path = bounded_text(item["path"], "evidence path", 500)
        result["evidence"].append({
            "observation": bounded_text(item["observation"], "observation", 450),
            "conditions": bounded_text(item["conditions"], "conditions", 300),
            "kind": kind,
            "path": workspace_file(workspace, path),
            "locator": bounded_text(item["locator"], "locator", 120, empty=True),
            "focus": _tags(item["focus"]),
        })
    return result


def _candidates(decisions: list[dict], previous_id: str | None):
    for decision in decisions:
        identifier = decision.get("decisionId")
        if not isinstance(identifier, str) or identifier == previous_id or decision.get("status") == "invalidated":
            continue
        try:
            body = json.loads(decision["decision"])
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(body, dict):
            continue
        common = {"id": identifier, "actor": decision.get("actorId"), "revision": decision.get("revision")}
        if body.get("kind") == "research-loop-handoff" and isinstance(body.get("evidence"), list):
            for item in body["evidence"]:
                fields = ("path", "locator", "observation", "conditions", "kind")
                if isinstance(item, dict) and all(isinstance(item.get(key), str) for key in fields):
                    yield {
                        **{key: item[key] for key in fields}, **common, "question": body.get("question"),
                        "focus": item["focus"] if isinstance(item.get("focus"), list) else [],
                    }
        elif body.get("kind") == "project-module" and isinstance(body.get("document"), str):
            yield {
                **common, "kind": "project-module", "path": body["document"],
                "question": body.get("question"), "observation": body.get("gap"), "focus": [body.get("name")],
            }


def select_evidence(decisions: list[dict], question: str, focus: list[str], previous_id: str | None) -> list[dict]:
    terms = {value.casefold() for value in focus if value.strip()}
    question = question.casefold()
    ranked = []
    seen = set()
    for entry in _candidates(decisions, previous_id):
        tags = {tag.casefold() for tag in entry.get("focus", []) if isinstance(tag, str) and tag.strip()}
        haystack = " ".join(str(entry.get(key) or "") for key in ("question", "observation", "conditions", "path")).casefold()
        matches = sorted(term for term in terms if term in tags or term in haystack)
        if not matches:
            matches = sorted(tag for tag in tags if len(tag) > 1 and tag in question)
        key = (entry.get("path"), entry.get("locator"), str(entry.get("observation")))
        if not matches or key in seen:
            continue
        seen.add(key)
        entry["matched_focus"] = matches
        revision = entry.get("revision")
        ranked.append((len(tags.intersection(matches)), len(matches), revision if type(revision) is int else 0, entry))
    ranked.sort(key=lambda item: item[:3], reverse=True)
    selected = []
    for *_, entry in ranked:
        if len(selected) == 4:
            break
        if len(compact([*selected, entry])) <= 3_000:
            selected.append(entry)
    return selected
