"""Launch a bounded worker and interpret runtime events without model calls."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

from shared_state import server_environment


NON_TOOL_ITEMS = {"agent_message", "reasoning", "plan", "todo_list"}


@dataclass
class Usage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0

    def add(self, other: dict):
        for key in asdict(self):
            value = other.get(key)
            if type(value) is int and value >= 0:
                setattr(self, key, getattr(self, key) + value)


@dataclass
class Events:
    completed: bool = False
    context_compacted: bool = False
    usage_reported: bool = False
    possible_effects: bool = False
    thread_id: str | None = None
    tool_starts: int = 0
    last_tool: str | None = None
    last_tool_event: str | None = None
    errors: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)


def read_events(path: Path) -> Events:
    result = Events()
    if not path.is_file():
        return result
    with path.open(encoding="utf-8", errors="replace") as source:
        while line := source.readline(512_001):
            if not line.endswith("\n") and len(line) == 512_001:
                result.possible_effects = True
                while line and not line.endswith("\n"):
                    line = source.readline(512_001)
                continue
            try:
                event = json.loads(line)
                event_type = event["type"]
                if not isinstance(event_type, str):
                    raise ValueError("event type must be a string")
            except (ValueError, KeyError, TypeError):
                result.possible_effects = True
                continue
            if event_type == "thread.started":
                thread_id = event.get("thread_id")
                if isinstance(thread_id, str):
                    result.thread_id = thread_id
            if event_type == "dsh.context_compacted":
                result.context_compacted = True
            if event_type.startswith("item."):
                item = event.get("item")
                if not isinstance(item, dict):
                    item = {}
                item_type = item.get("type")
                if not isinstance(item_type, str) or item_type not in NON_TOOL_ITEMS:
                    result.possible_effects = True
                    result.tool_starts += event_type == "item.started"
                    if isinstance(item_type, str):
                        result.last_tool = item_type
                        result.last_tool_event = event_type
            if event_type == "turn.completed":
                result.completed = True
                if isinstance(event.get("usage"), dict) and all(
                    type(event["usage"].get(key)) is int and event["usage"][key] >= 0
                    for key in ("input_tokens", "output_tokens")
                ):
                    result.usage_reported = True
                    result.usage.add(event["usage"])
            if event_type in ("error", "turn.failed"):
                error = event.get("error") or event.get("message") or ""
                result.errors = [*result.errors[-7:], str(error)[:2_000]]
    return result


def _stderr_tail(path: Path) -> str:
    with path.open("rb") as source:
        source.seek(max(0, path.stat().st_size - 16_384))
        return source.read().decode("utf-8", errors="replace")


def classify(events: Events, stderr: str) -> tuple[str, int | None]:
    text = "\n".join([*events.errors, stderr]).casefold()
    header = re.search(r'\bretry[-_ ]after[" ]*[:=]\s*"?(\d{1,8})(?![\d.])', text)
    duration = re.search(r"\btry again in\s+(\d{1,8})\s*(s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?)\b", text)
    retry_after = int(header.group(1)) if header else None
    if retry_after is None and duration:
        retry_after = int(duration.group(1)) * {"s": 1, "m": 60, "h": 3_600}[duration.group(2)[0]]
    if any(word in text for word in (
        "insufficient_quota", "usage_limit_reached", "usage limit", "quota exceeded", "billing_hard_limit",
    )):
        return "quota", retry_after
    if re.search(r"\b(?:401|403)\b", text) or any(word in text for word in (
        "unauthorized", "not logged in", "invalid api key", "invalid_api_key", "authentication failed",
    )):
        return "authentication", None
    if re.search(r"\b429\b", text) or any(word in text for word in ("rate limit", "rate_limit")):
        return "rate_limit", retry_after
    if any(word in text for word in (
        "project is untrusted", "not inside a trusted directory", "outside a git repository",
        "approval required", "model_not_found",
    )):
        return "configuration", None
    if "research_loop_state" in text and ("mcp" in text or "required" in text):
        return "shared_state:worker_mcp", None
    if re.search(r"\b(?:http|status(?: code)?)\s*[:=]?\s*(408|500|502|503|504)\b", text) or any(
        word in text for word in ("connection reset", "connection refused", "temporarily unavailable",
                                  "service unavailable", "stream disconnected", "timed out connecting")
    ):
        return ("worker_may_have_acted" if events.possible_effects else "transport"), retry_after
    return ("worker_may_have_acted" if events.possible_effects else "worker_failed"), None


def stop_group(process: subprocess.Popen):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        if sig == signal.SIGTERM:
            try:
                process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                pass
    process.wait()


def new_tool_starts(stream) -> int:
    count = 0
    while True:
        position = stream.tell()
        line = stream.readline(512_001)
        if not line:
            return count
        if not line.endswith(b"\n"):
            if len(line) < 512_001:
                stream.seek(position)
                return count
            while line and not line.endswith(b"\n"):
                line = stream.readline(512_001)
            continue
        try:
            event = json.loads(line)
            if event["type"] == "item.started" and event["item"]["type"] not in NON_TOOL_ITEMS:
                count += 1
        except (KeyError, TypeError, ValueError):
            continue


def supervise(
    process: subprocess.Popen, log: Path, prompt: str, timeout: float | None, tool_limit: int | None,
    pause_request: Path, stop=stop_group,
) -> str | None:
    payload = prompt.encode("utf-8")
    deadline = time.monotonic() + timeout if timeout is not None else None
    tool_starts = 0
    try:
        with (log.open("rb") if tool_limit is not None else nullcontext()) as trace:
            while True:
                if pause_request.exists():
                    outcome = "user_pause"
                    break
                wait = 0.5
                if deadline is not None:
                    wait = min(wait, deadline - time.monotonic())
                    if wait <= 0:
                        outcome = "timeout"
                        break
                try:
                    process.communicate(input=payload, timeout=wait)
                except subprocess.TimeoutExpired:
                    payload = None
                if trace is not None:
                    tool_starts += new_tool_starts(trace)
                    if tool_starts > tool_limit:
                        outcome = "tool_budget"
                        break
                if process.returncode is not None:
                    return None
        stop(process)
        return outcome
    except KeyboardInterrupt:
        stop(process)
        return "interrupted"


def execute(
    config: dict, attempt: Path, prompt: str, timeout: float | None, lock_fd: int, pause_request: Path,
) -> tuple[str, int | None]:
    schema = Path(__file__).with_name("handoff.schema.json")
    command = [config["codex"], "exec", "--cd", config["workspace"], "--sandbox", config["sandbox"]]
    thread_id = config.get("resume_worker")
    if thread_id:
        command.append("resume")
    command.extend([
        "--skip-git-repo-check", "--json", "--output-schema", str(schema),
        "--output-last-message", str(attempt / "result.json"), "-c", "agents.max_concurrent_threads_per_session=3",
    ])
    # These overrides bind just this worker to the controller's native service.
    server = "mcp_servers.research_loop_state"
    command.extend([
        "-c", f"{server}.command={json.dumps(config['node'], ensure_ascii=False)}",
        "-c", f"{server}.args={json.dumps([config['state_server']], ensure_ascii=False)}",
        "-c", f"{server}.required=true",
    ])
    for name, value in server_environment(config).items():
        command.extend(["-c", f"{server}.env.{name}={json.dumps(value, ensure_ascii=False)}"])
    if config.get("model"):
        command.extend(["--model", config["model"]])
    if config.get("reasoning_effort"):
        command.extend(["-c", f"model_reasoning_effort={json.dumps(config['reasoning_effort'])}"])
    if thread_id:
        command.append(thread_id)
    command.append("-")
    job = nullcontext()
    process_options = {"start_new_session": True, "pass_fds": (lock_fd,)}
    if os.name == "nt":
        from windows_job import WindowsJob

        job = WindowsJob()
        process_options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    with job as owner, (attempt / "events.jsonl").open("xb") as stdout, (attempt / "stderr.log").open("xb") as stderr:
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
            env={**os.environ, "RESEARCH_LOOP_WORKER": "1"},
            **process_options,
        ) as process:
            if owner is not None:
                try:
                    owner.assign(process)
                except BaseException:
                    process.kill()
                    raise
            try:
                stop = owner.stop if owner is not None else stop_group
                outcome = supervise(process, attempt / "events.jsonl", prompt, timeout, config["tool_limit"], pause_request, stop)
            finally:
                if owner is not None:
                    owner.close()
    events = read_events(attempt / "events.jsonl")
    if process.returncode == 0 and events.completed and (attempt / "result.json").is_file():
        return ("success_tool_budget" if outcome == "tool_budget" else "success"), None
    if outcome:
        return outcome, None
    return classify(events, _stderr_tail(attempt / "stderr.log"))
