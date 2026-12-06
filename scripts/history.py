"""Read the published research history from local checkpoints."""

from pathlib import Path
import re

from codex_worker import read_events
from handoff import HandoffError, read_json, read_worker_result


RUN_ID = re.compile(r"[0-9a-f]{32}")
ATTEMPT = re.compile(r"attempt-(\d+)")
PAGE_SIZE = 10


def run_header(directory, state):
    return {
        "run": str(directory), "run_id": state["id"], "goal": state["config"].get("goal") or "",
        "status": state["status"], "reason": state["reason"], "completed_rounds": state["completed"],
    }


def workspace_history(workspace, page):
    root = workspace / ".research-loop"
    entries = []
    if root.is_dir() and root.resolve() == root:
        for directory in root.iterdir():
            if not RUN_ID.fullmatch(directory.name) or directory.resolve() != directory:
                continue
            checkpoint = directory / "state.json"
            try:
                state = read_json(checkpoint)
                if state["version"] == 1 and state["id"] == directory.name:
                    entries.append((checkpoint.stat().st_mtime_ns, directory.name, run_header(directory, state)))
            except (OSError, ValueError, KeyError, TypeError):
                continue
    entries.sort(reverse=True)
    start = (page - 1) * PAGE_SIZE
    return {"workspace": str(workspace), "page": page, "total_runs": len(entries),
            "has_more": start + PAGE_SIZE < len(entries),
            "runs": [entry[2] for entry in entries[start:start + PAGE_SIZE]]}


def published_round(directory, state, number, *, detail):
    target = directory / f"round-{number:03d}"
    attempts = [(int(match[1]), attempt) for attempt in target.glob("attempt-*")
                if (match := ATTEMPT.fullmatch(attempt.name)) and attempt.is_dir()]
    attempt = max(attempts)[1] if attempts else None
    result = attempt / "result.json" if attempt else None
    entry = {"round": number, "handoff_id": f"research-loop-{state['id']}-{number}",
             "result_file": str(result) if result and result.is_file() else None}

    # The checkpoint's completed count is the publication boundary. Its latest body
    # is authoritative. For older rounds the final attempt is the one that published.
    if number == state["completed"] and state.get("last"):
        return {**entry, **state["last"]["body"]}
    try:
        if result is None:
            raise FileNotFoundError
        body = read_worker_result(result)
        if not isinstance(body, dict) or not isinstance(body.get("question"), str):
            raise HandoffError("missing round question")
        context = read_json(target / "context.json")
        entry = {**entry, **body, "role": context["role"]}
        if detail:
            entry["worker_thread_id"] = read_events(attempt / "events.jsonl").thread_id
        return entry
    except (OSError, ValueError, KeyError, TypeError):
        return {**entry, "unavailable": True}


def run_history(directory, state, page, number):
    count = state["completed"]
    if number is not None and not 1 <= number <= count:
        raise HandoffError(f"第 {number} 轮尚无已发布交接。此任务已有 {count} 轮。")
    # The newest page contains the tail of the run. Each page reads in round order.
    end = max(0, count - (page - 1) * PAGE_SIZE)
    start = max(1, end - PAGE_SIZE + 1)
    numbers = (number,) if number is not None else range(start, end + 1)
    rounds = [published_round(directory, state, i, detail=number is not None) for i in numbers]
    if number is None:
        fields = ("round", "role", "question", "finding", "next", "unavailable")
        rounds = [{field: item[field] for field in fields if field in item} for item in rounds]
    return {**run_header(directory, state), "workspace": state["config"]["workspace"], "page": page,
            "has_more": number is None and start > 1, "rounds": rounds, "detail": number is not None}


def history_text(value):
    statuses = {"ready": "待继续", "running": "进行中", "finished": "已结束", "blocked": "遇到阻塞",
                "paused": "已暂停", "budget": "达到用户设定的限额"}
    roles = {"research": "研究", "review": "评审"}
    if "runs" in value:
        lines = [f"研究接力历史（共 {value['total_runs']} 项任务）"]
        for run in value["runs"]:
            lines.append(f"- {run['goal'] or '开放研究接力'}（{statuses.get(run['status'], run['status'])}，"
                         f"已发布 {run['completed_rounds']} 轮） `{run['run_id']}`")
        if not value["runs"]:
            lines.append("本页没有任务。")
    else:
        lines = [f"{value['goal'] or '开放研究接力'}（{statuses.get(value['status'], value['status'])}，"
                 f"已发布 {value['completed_rounds']} 轮）"]
        if not value["rounds"]:
            lines.append("本页没有已发布的轮次。")
        for item in value["rounds"]:
            heading = f"第 {item['round']} 轮"
            if item.get("unavailable"):
                lines.append(f"- {heading}的交接文件无法读取。")
                continue
            topic = f" · {item['question']}" if item['question'] else ""
            lines.append(f"- {heading} · {roles.get(item.get('role'), '交接')}{topic}")
            if item.get("finding"):
                lines.append(f"  - 发现：{item['finding']}")
            if value["detail"]:
                for key, label in (("interpretation", "解释"), ("next_question", "下一问题"), ("reason", "交接说明")):
                    if item.get(key):
                        lines.append(f"  - {label}：{item[key]}")
                for evidence in item.get("evidence", []):
                    path = Path(value["workspace"]) / evidence["path"]
                    lines.append(f"  - 证据：{evidence['observation']} · {evidence['conditions']} · "
                                 f"`{path}` {evidence['locator']}")
                if item.get("worker_thread_id"):
                    lines.append(f"  - 工作会话 ID `{item['worker_thread_id']}`")
                if item.get("result_file"):
                    lines.append(f"  - 原始交接 `{item['result_file']}`")
    if value["has_more"]:
        lines.append(f"还有更早的记录，可查看第 {value['page'] + 1} 页。")
    return "\n".join(lines)
