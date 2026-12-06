"""Read saved worker context, transcripts, and provider-reported usage."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import uuid

from handoff import HandoffError, read_json


THREAD_ID = re.compile(r"[0-9a-fA-F-]{36}")
USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                "output_tokens", "reasoning_output_tokens", "total_tokens")


def stream(path):
    if not path.is_file():
        return
    with path.open(encoding="utf-8", errors="replace") as source:
        for number, line in enumerate(source, 1):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                yield number, value


def event_type(event):
    payload = event.get("payload")
    return payload.get("type") if isinstance(payload, dict) else None


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def rollout_path(thread_id, home=None):
    if not thread_id or not THREAD_ID.fullmatch(thread_id):
        return None
    home = home or codex_home()
    for folder in (home / "sessions", home / "archived_sessions"):
        for path in folder.rglob(f"*-{thread_id}.jsonl"):
            for _, event in stream(path):
                if event.get("type") == "session_meta":
                    if (event.get("payload") or {}).get("id") == thread_id:
                        return path
                    break
    return None


def continuation_line(path: Path) -> int | None:
    """Locate the next turn in a Codex rollout that has stayed uncompacted."""
    number = 0
    with path.open("rb") as source:
        for number, line in enumerate(source, 1):
            if b'"compacted"' not in line and b'"context_compacted"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and (event.get("type") == "compacted" or (
                    event.get("type") == "event_msg" and event_type(event) == "context_compacted")):
                return None
    return number + 1


def rollout_events(path, first_line, turn_id=None):
    """Select one Codex turn, preserving partial records for an active turn."""
    current = None
    for number, event in stream(path):
        payload = event.get("payload") or {}
        kind = event_type(event)
        if event.get("type") == "event_msg" and kind in ("task_started", "turn_started"):
            if current is not None:
                break
            if number >= first_line and (turn_id is None or payload.get("turn_id") == turn_id):
                current = payload.get("turn_id") or True
        if current is not None:
            yield number, event
            if kind in ("task_complete", "turn_complete", "turn_aborted"):
                break


def usage_record(fields):
    return {field: value if type(value := fields.get(field)) is int and value >= 0 else None
            for field in USAGE_FIELDS}


def usage_report(events, source, *, baseline=None):
    requests = []
    legacy = []
    seen = set()
    last_cumulative = baseline
    window = None
    source_kind = None
    for line, event in events:
        if event.get("type") == "dsh.request":
            source_kind = "dsh_session_events"
            original = event.get("usage") or {}
            requests.append({"source_line": line, "session_seq": event.get("session_seq"),
                             "turn_id": event.get("turn"), "step": event.get("step"),
                             "outcome": event.get("outcome"), "timestamp": event.get("timestamp"),
                             "input_token_basis": original.get("input_token_basis"),
                             "adapter_input_tokens": original.get("adapter_input_tokens"),
                             **usage_record(original)})
            window = event.get("context_window") or window
            continue
        payload = event.get("payload") or {}
        if event.get("type") == "token_usage_record" and isinstance(payload.get("usage"), dict):
            identity = payload.get("response_id")
            if identity and identity in seen:
                continue
            if identity:
                seen.add(identity)
            requests.append({"response_id": identity, "turn_id": payload.get("turn_id"),
                             "source_line": line, "timestamp": event.get("timestamp"),
                             **usage_record(payload["usage"])})
        if event_type(event) == "token_count" and isinstance(info := payload.get("info"), dict):
            window = info.get("model_context_window") or window
            previous = info.get("total_token_usage")
            if previous and previous == last_cumulative:
                continue
            last_cumulative = previous
            if isinstance(usage := info.get("last_token_usage"), dict) and usage.get("input_tokens"):
                legacy.append({"response_id": None, "turn_id": None, "source_line": line,
                               "timestamp": event.get("timestamp"), **usage_record(usage)})
    source_kind = source_kind or ("token_usage_record" if requests else
                                 "token_count_snapshots" if legacy else "unavailable")
    requests = requests or legacy
    known = {field: sum(row[field] is not None for row in requests) for field in USAGE_FIELDS}
    totals = {field: sum(row[field] for row in requests if row[field] is not None)
              if known[field] else None for field in USAGE_FIELDS}
    first = requests[0]["input_tokens"] if requests else None
    return {"source": str(source) if source else None, "source_kind": source_kind,
            "observed_request_count": len(requests), "first_observed_input_tokens": first,
            "requests_without_usage": sum(all(row[field] is None for field in USAGE_FIELDS) for row in requests),
            "model_context_window": window, "totals_observed": totals, "field_coverage": known,
            "requests": requests}


def attempt_records(directory, number, attempt_number=None):
    target = directory / f"round-{number:03d}"
    attempts = sorted((int(path.name[8:]), path) for path in target.glob("attempt-*")
                      if path.name[8:].isdigit() and path.is_dir())
    selected = [path for index, path in attempts if attempt_number in (None, index)]
    if not selected:
        raise HandoffError(f"第 {number} 轮所选尝试暂无记录")
    attempt = selected[-1]
    log = attempt / "events.jsonl"
    threads = [event.get("thread_id") for _, event in stream(log) if event.get("type") == "thread.started"]
    thread = next((entry for entry in reversed(threads) if isinstance(entry, str)), None)
    input_path = attempt / "input.json"
    saved_input = read_json(input_path) if input_path.is_file() else None
    context_path = target / "context.json"
    context = saved_input["context"] if saved_input else read_json(context_path) if context_path.is_file() else None
    transcript_path = attempt / "dsh-session.jsonl"
    rollout = rollout_path(thread) if not transcript_path.is_file() else None
    first_line = 1
    if saved_input and saved_input.get("resume_thread_id"):
        first_line = saved_input.get("rollout_first_line")
        if not isinstance(first_line, int):
            rollout = None
    return attempt, log, thread, saved_input, context, rollout, first_line


def read_usage(log, rollout, first_line, saved_input):
    baseline = None
    if rollout and first_line > 1:
        for line, event in stream(rollout):
            if line >= first_line:
                break
            if event_type(event) == "token_count":
                info = (event["payload"].get("info") or {})
                baseline = info.get("total_token_usage") or baseline
    usage = usage_report(rollout_events(rollout, first_line), rollout, baseline=baseline) if rollout else usage_report(stream(log), log)
    resumed = bool(saved_input and saved_input.get("resume_thread_id"))
    if usage["requests"]:
        if usage["source_kind"] == "token_count_snapshots":
            usage["coverage_note"] = "legacy_snapshots_without_request_ids"
    elif resumed:
        usage["missing_reason"] = "resumed_turn_usage_unavailable"
    else:
        completions = [event.get("usage") for _, event in stream(log) if event.get("type") == "turn.completed"]
        observed = [usage_record(value) for value in completions if isinstance(value, dict)]
        if observed:
            usage["source"] = str(log)
            usage["source_kind"] = "turn_totals_only"
            usage["totals_observed"] = observed[-1]
        else:
            usage["missing_reason"] = "no_provider_usage_observed"
    return usage


def records(directory, number, attempt_number=None, *, include_events=False):
    attempt, log, thread, saved_input, context, rollout, first_line = attempt_records(directory, number, attempt_number)
    transcript_path = attempt / "dsh-session.jsonl"
    usage_path = attempt / "usage.json"
    usage = read_json(usage_path) if usage_path.is_file() else read_usage(log, rollout, first_line, saved_input)
    turn = next(rollout_events(rollout, first_line), None) if rollout else None
    data = {"round": number, "attempt": int(attempt.name[8:]), "worker_thread_id": thread,
            "worker_turn_id": turn[1]["payload"].get("turn_id") if turn else None,
            "worker_turn_source_line": turn[0] if turn else None,
            "codex_thread_url": f"codex://threads/{thread}" if rollout else None,
            "context": context, "prompt": saved_input.get("prompt") if saved_input else None,
            "input_file": str(attempt / "input.json") if saved_input else None,
            "events_file": str(log), "codex_transcript_file": str(rollout) if rollout else None,
            "dsh_transcript_file": str(transcript_path) if transcript_path.is_file() else None,
            "usage": usage, "usage_file": str(usage_path) if usage_path.is_file() else None}
    if include_events:
        visible = []
        for line, event in stream(log):
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") in {"reasoning", "plan", "todo_list"}:
                continue
            if event.get("type") in {"item.started", "item.updated", "item.completed"}:
                visible.append({"line": line, "event": event["type"], "item": item})
        data["events"] = visible
    return data


def register_note(directory, text):
    if read_json(directory / "state.json")["status"] in {"finished", "blocked", "budget"}:
        raise HandoffError("已收束的任务没有后续轮次")
    text = text.strip()
    if not text:
        raise HandoffError("请输入要交给下一轮的想法")
    notes = directory / "notes"
    notes.mkdir(exist_ok=True)
    identifier = uuid.uuid4().hex
    temporary = notes / f".{identifier}.tmp"
    target = notes / f"{identifier}.json"
    note = {"id": identifier, "text": text, "created_at": datetime.now(timezone.utc).isoformat()}
    try:
        with temporary.open("x", encoding="utf-8") as output:
            json.dump(note, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return note


def unseen_notes(directory, settled):
    notes = [read_json(path) for path in (directory / "notes").glob("*.json") if path.stem not in settled]
    return sorted(notes, key=lambda note: (note["created_at"], note["id"]))


def record_text(value):
    usage = value["usage"]
    lines = [f"第 {value['round']} 轮 · 尝试 {value['attempt']}",
             f"工作会话  {value['worker_thread_id'] or '未记录'}",
             f"用量来源  {usage['source_kind']}  {usage['source'] or ''}",
             f"首次可核对输入  {usage['first_observed_input_tokens'] if usage['first_observed_input_tokens'] is not None else '未上报'}",
             f"上下文窗口  {usage['model_context_window'] or '未上报'}",
             f"有记录的请求  {usage['observed_request_count']}"]
    if value.get("codex_thread_url"):
        lines.append(f"Codex 整段会话  {value['codex_thread_url']}")
    if value.get("worker_turn_source_line"):
        turn_id = value['worker_turn_id'] or '未记录会话轮次 ID'
        lines.append(f"本轮原件定位  第 {value['worker_turn_source_line']} 行 · {turn_id}")
    if usage['requests']:
        lines.append("行号\t输入\t输出\t推理\t缓存读\t缓存写\t总量")
        for row in usage['requests']:
            fields = ('source_line', 'input_tokens', 'output_tokens', 'reasoning_output_tokens',
                      'cached_input_tokens', 'cache_write_input_tokens', 'total_tokens')
            lines.append("\t".join(str(row[key]) if row[key] is not None else "未上报" for key in fields))
    lines.extend(("", "本轮累计已上报用量", json.dumps(usage['totals_observed'], ensure_ascii=False),
                  "", "本轮实际发送的提示", value['prompt'] or "这次尝试没有保存提示。"))
    if value['prompt'] is None and value['context'] is not None:
        lines.extend(("", "已保存的结构化交接", json.dumps(value['context'], ensure_ascii=False, indent=2)))
    lines.extend(("", "工作会话原件", value['codex_transcript_file'] or value['dsh_transcript_file']
                  or value['events_file']))
    for entry in value.get('events', []):
        lines.append(f"{entry['line']}  {entry['event']}  {json.dumps(entry['item'], ensure_ascii=False)}")
    return "\n".join(lines)
