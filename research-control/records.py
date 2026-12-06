"""Turn saved Codex and DSH events into browser conversation messages."""

import json

from history import ATTEMPT, published_round
from run_records import attempt_records, read_usage, rollout_events, stream


def attempts(directory, number):
    folder = directory / f"round-{number:03d}"
    return sorted(int(match[1]) for entry in folder.glob("attempt-*")
                  if (match := ATTEMPT.fullmatch(entry.name)) and entry.is_dir())


def text_blocks(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return text_blocks(value.get("content") or value.get("text"))
    if isinstance(value, list):
        return "\n".join(filter(None, (
            text_blocks(block) for block in value
            if not isinstance(block, dict) or block.get("type") in {None, "text", "input_text", "output_text"}
        )))
    return ""


def json_object(text):
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except (TypeError, ValueError):
        return None


def tool_text(value):
    if isinstance(value, str):
        parsed = json_object(value)
        return tool_text(parsed) if parsed is not None else value
    if isinstance(value, dict):
        return "\n".join(f"{key}  {item}" for key, item in value.items())
    return text_blocks(value)


def message(role, text, *, label=None, timestamp=None):
    return {"role": role, "text": text, "label": label, "time": timestamp}


def worker_reply(text, timestamp=None):
    parsed = json_object(text.removeprefix("```json").removesuffix("```").strip())
    if parsed and isinstance(parsed.get("finding"), str) and "interpretation" in parsed:
        return {**message("assistant", parsed["finding"], label="研究交接", timestamp=timestamp),
                "handoff": parsed}
    return message("assistant", text, timestamp=timestamp)


def codex_messages(log):
    positions = {}
    output = []
    for _, event in stream(log):
        item = event.get("item")
        if not isinstance(item, dict):
            continue
        kind, identifier = item.get("type"), item.get("id")
        if kind == "agent_message" and isinstance(item.get("text"), str):
            value = worker_reply(item["text"])
        elif kind == "command_execution":
            value = {**message("tool", item.get("aggregated_output") or "", label="终端"),
                     "input": item.get("command"), "state": item.get("status"),
                     "exit_code": item.get("exit_code")}
        elif kind == "file_change":
            changes = [{"path": change["path"], "kind": change.get("kind")}
                       for change in (item.get("changes") or [])
                       if isinstance(change, dict) and isinstance(change.get("path"), str) and change["path"]]
            if not changes and identifier in positions:
                changes = output[positions[identifier]].get("file_changes", [])
            value = {**message("tool", tool_text(item.get("error")), label="文件修改"),
                     "file_changes": changes, "state": item.get("status")}
        elif kind in {"mcp_tool_call", "web_search", "dsh_tool"}:
            label = item.get("tool") or item.get("name") or ("网页搜索" if kind == "web_search" else kind)
            value = {**message("tool", tool_text(item.get("result") or item.get("error")), label=label),
                     "input": tool_text(item.get("arguments") or item.get("query") or item.get("changes")),
                     "state": item.get("status")}
        else:
            continue
        if identifier and identifier in positions:
            output[positions[identifier]] = value
        else:
            if identifier:
                positions[identifier] = len(output)
            output.append(value)
    return output


def dsh_messages(path):
    output = []
    for _, event in stream(path):
        data = event.get("data", {})
        kind, time = event.get("type"), event.get("time")
        text = text_blocks(data.get("message") or data.get("content"))
        if kind == "assistant/message" and text:
            output.append(worker_reply(text, time))
        elif kind == "tool/call":
            output.append({**message("tool", "", label=data.get("name") or "工具", timestamp=time),
                           "input": tool_text(data.get("arguments"))})
        elif kind == "tool/result" and text:
            output.append(message("tool", text, label="工具结果", timestamp=time))
        elif kind == "assistant/attempt" and text:
            output.append(worker_reply(text, time))
    return output


def round_detail(directory, state, number, selected):
    available = attempts(directory, number)
    if not available:
        return {"round": number, "attempts": [], "messages": [], "usage": None}
    selected = available[-1] if selected is None else selected
    attempt, log, thread, saved, context, rollout, first_line = attempt_records(directory, number, selected)
    dsh = attempt / "dsh-session.jsonl"
    usage_file = attempt / "usage.json"
    usage = (json.loads(usage_file.read_text(encoding="utf-8")) if usage_file.is_file()
             else read_usage(log, rollout, first_line, saved))
    context = context or {}
    messages = []
    previous = context.get("previous_handoff") or {}
    topic = (context.get("working_question") or previous.get("proposed_question")
             or context.get("user_question") or context.get("goal"))
    label = "上一轮建议" if previous.get("proposed_question") == topic else "用户给出的起始问题"
    sent = (saved or {}).get("prompt")
    if topic or sent:
        messages.append({**message("user", topic or "本轮收到的上下文", label=label if topic else "轮次输入"),
                         "input": sent})
    for note in context.get("user_notes", []):
        messages.append(message("user", note["text"], label="你补充的想法", timestamp=note.get("created_at")))
    dsh_output = dsh_messages(dsh) if dsh.is_file() else []
    messages.extend(dsh_output or codex_messages(log))
    handoff = published_round(directory, state, number, detail=False) if number <= state["completed"] else {}
    if selected == available[-1] and handoff.get("finding") and not any("handoff" in item for item in messages):
        messages.append({**message("assistant", handoff["finding"], label="研究交接"), "handoff": handoff})
    route = dict((saved or {}).get("route") or {})
    turn = None
    if rollout:
        for record in rollout_events(rollout, first_line):
            if turn is None:
                turn = record
            payload = record[1].get("payload") or {}
            if record[1].get("type") == "turn_context":
                if isinstance(payload.get("model"), str):
                    route["model"] = payload["model"]
                if isinstance(payload.get("effort"), str):
                    route["reasoning_effort"] = payload["effort"]
                break
    return {
        "round": number, "attempt": selected, "attempts": available, "messages": messages,
        "thread": thread, "turn": turn[1]["payload"].get("turn_id") if turn else None,
        "native_url": f"codex://threads/{thread}" if rollout else None,
        "route": route,
        "question": topic, "role": context.get("role"),
        "usage": usage,
    }
