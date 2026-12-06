"""Exchange one worker round with the DSH host while the controller holds its lock."""

from __future__ import annotations

import json
from pathlib import Path
from queue import Empty, Queue
import sys
from threading import Thread
import time

from handoff import compact


def execute(attempt: Path, prompt: str, timeout: float | None, tool_limit: int | None, pause_request: Path, resume_id=None):
    messages = Queue()

    def receive():
        try:
            for line in sys.stdin:
                message = json.loads(line)
                messages.put(message)
                if message.get("type") == "result":
                    return
        except (AttributeError, ValueError, OSError):
            pass
        messages.put(None)

    def send(message):
        print(compact(message), flush=True)

    deadline = time.monotonic() + timeout if timeout is not None else None
    cancellation = None
    tool_starts = 0
    with ((attempt / "events.jsonl").open("x", encoding="utf-8") as events,
          (attempt / "dsh-session.jsonl").open("x", encoding="utf-8") as transcript):
        def record(event):
            events.write(compact(event) + "\n")
            events.flush()

        Thread(target=receive, daemon=True).start()
        send({"type": "dsh_worker", "prompt": prompt, "resume_thread_id": resume_id})
        while True:
            try:
                if cancellation is None:
                    if pause_request.exists():
                        cancellation = "user_pause"
                    elif deadline is not None and time.monotonic() >= deadline:
                        cancellation = "timeout"
                    elif tool_limit is not None and tool_starts > tool_limit:
                        cancellation = "tool_budget"
                    if cancellation:
                        send({"type": "dsh_cancel", "reason": cancellation})
                message = messages.get(timeout=0.25)
            except Empty:
                continue
            except KeyboardInterrupt:
                if cancellation is None:
                    cancellation = "interrupted"
                    send({"type": "dsh_cancel", "reason": cancellation})
                continue

            if message is None:
                return cancellation or "uncertain_attempt", None
            if message.get("type") == "session_event":
                transcript.write(compact(message["event"]) + "\n")
                transcript.flush()
                continue
            if message.get("type") == "event":
                event = message.get("event")
                if isinstance(event, dict):
                    record(event)
                    tool_starts += event.get("type") == "item.started"
                continue
            if message.get("type") == "result":
                result = message.get("handoff")
                if isinstance(result, dict):
                    (attempt / "result.json").write_text(compact(result) + "\n", encoding="utf-8")
                    record({"type": "turn.completed", "usage": message.get("usage")})
                    return "success_tool_budget" if cancellation == "tool_budget" else "success", None
                detail = message.get("diagnostic")
                if isinstance(detail, str):
                    (attempt / "stderr.log").write_text(detail, encoding="utf-8")
                return cancellation or message.get("outcome") or "worker_failed", None
