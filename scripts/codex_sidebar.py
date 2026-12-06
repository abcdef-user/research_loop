"""Register existing work threads in the local Codex desktop history."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
from threading import Thread
import time

from handoff import HandoffError, read_json
from run_records import THREAD_ID, stream


@contextmanager
def app_server(executable):
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    with subprocess.Popen([executable, "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", **options) as proc:
        messages = Queue()

        def receive():
            try:
                for line in proc.stdout:
                    messages.put(json.loads(line))
            except (OSError, ValueError):
                pass
            finally:
                messages.put(None)

        reader = Thread(target=receive, daemon=True)
        reader.start()
        request_id = 0

        def send(message):
            proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def call(method, params):
            nonlocal request_id
            request_id += 1
            send({"id": request_id, "method": method, "params": params})
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                try:
                    message = messages.get(timeout=max(0, deadline - time.monotonic()))
                except Empty:
                    break
                if message is None:
                    raise HandoffError("Codex app-server 提前退出")
                if message.get("id") != request_id:
                    continue
                if "error" in message:
                    raise HandoffError(f"{method}: {message['error']['message']}")
                return message["result"]
            raise HandoffError(f"{method}: Codex app-server 未及时响应")

        try:
            call("initialize", {"clientInfo": {"name": "research_loop_history", "version": "1"},
                                "capabilities": {"experimentalApi": True}})
            send({"method": "initialized"})
            yield call
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(timeout=2)


def pages(call, method, params):
    while True:
        page = call(method, {**params, "limit": 100})
        yield from page["data"]
        if not (cursor := page.get("nextCursor")):
            return
        params = {**params, "cursor": cursor}


def work_threads(directory):
    threads = {}
    for target in directory.glob("round-*"):
        if not target.name[6:].isascii() or not target.name[6:].isdecimal():
            continue
        number = int(target.name[6:])
        context_path = target / "context.json"
        role = read_json(context_path).get("role") if context_path.is_file() else None
        for attempt in target.glob("attempt-*/events.jsonl"):
            for _, event in stream(attempt):
                if event.get("type") != "thread.started":
                    continue
                thread = event.get("thread_id")
                if isinstance(thread, str) and THREAD_ID.fullmatch(thread):
                    entry = threads.setdefault(thread, {"rounds": set(), "role": role})
                    entry["rounds"].add(number)
                break
    return sorted(threads.items(), key=lambda pair: (min(pair[1]["rounds"]), pair[0]))


def register_threads(state, call, entries):
    config = state["config"]
    title = " ".join((config.get("goal") or "").split())[:42]
    name = f"研究接力 · {title or '开放研究'} · {state['id'][:8]}"
    report = {"section": None, "threads": [], "unavailable": []}
    readable = []
    for thread_id, entry in entries:
        rounds = sorted(entry["rounds"])
        try:
            thread = call("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
        except HandoffError as exc:
            report["unavailable"].append({"thread_id": thread_id, "rounds": rounds, "reason": str(exc)})
            continue
        if thread.get("source") == "exec" and thread.get("id") == thread_id:
            readable.append((thread, entry["role"], rounds))
        else:
            report["unavailable"].append({"thread_id": thread_id, "rounds": rounds,
                                          "reason": "此会话的来源与工作记录不符"})
    if not readable:
        return report

    section = next((row for row in pages(call, "threadSection/list", {}) if row["name"] == name), None)
    if section is None:
        section = call("threadSection/create", {"name": name})["section"]
    report["section"] = section
    members = {row["id"] for row in pages(call, "thread/list", {"sectionId": section["id"],
                                                               "sourceKinds": ["exec"], "modelProviders": [],
                                                               "sortKey": "section_position"})}
    for thread, role, rounds in readable:
        thread_id = thread["id"]
        try:
            if not thread.get("name"):
                label = {"research": "研究", "review": "评审"}.get(role, "工作会话")
                call("thread/name/set", {"threadId": thread_id, "name": f"{label} · 第 {rounds[0]} 轮起"})
            if thread_id not in members:
                call("thread/section/move", {"threadId": thread_id, "sectionId": section["id"]})
        except HandoffError as exc:
            report["unavailable"].append({"thread_id": thread_id, "rounds": rounds, "reason": str(exc)})
            continue
        report["threads"].append({"thread_id": thread_id, "role": role, "rounds": rounds,
                                  "url": f"codex://threads/{thread_id}"})
    return report


def sidebar(directory: Path, state, executable):
    if state["config"].get("backend", "codex") != "codex":
        raise HandoffError("DSH 任务的历史使用 /research-loop-history")
    with app_server(executable) as call:
        return register_threads(state, call, work_threads(directory))


def index_published_thread(state, body):
    """Index one published Codex thread without loading its work context."""
    entry = {"role": body["role"], "rounds": [body["round"]]}
    with app_server(state["config"]["codex"]) as call:
        report = register_threads(state, call, [(body["worker_thread_id"], entry)])
    if not report["threads"]:
        raise HandoffError(report["unavailable"][0]["reason"])
    return report["section"]["id"]
