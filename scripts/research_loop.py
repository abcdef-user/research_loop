#!/usr/bin/env python3
"""Run one research relay in a local workspace."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict
import errno
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from codex_worker import Usage, execute, read_events
from handoff import (
    HandoffError, bounded_text, compact, digest, read_json, read_worker_result, round_input_topic, select_evidence,
    user_question, validate, workspace_file,
)
from history import RUN_ID, history_text, run_history, workspace_history
from run_records import continuation_line, read_usage, record_text, records, register_note, rollout_path, unseen_notes
from runtime_paths import codex_command, state_installation
from shared_state import SharedError, SharedState


PLUGIN = Path(__file__).resolve().parents[1]
ROLE_FILES = {
    "research": "object-grounded-research",
    "review": "object-grounded-research-review",
}
ROLE_FOLDERS = {"research": "main_research", "review": "verification"}
WORKER_ROUND_LIMIT = 3
READY = {"ready", "running"}
TERMINAL = {"finished", "blocked", "budget"}
PAUSE_FILE = ".pause"
STOP_FILE = ".stop"


def write_json(path: Path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(value, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
            output.close()
            for attempt in range(6):
                try:
                    os.replace(temporary, path)
                    break
                except PermissionError as exc:
                    if os.name != "nt" or exc.winerror not in (5, 32, 33) or attempt == 5:
                        raise
                    time.sleep(0.025)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def lock_run(directory: Path, *, name=".lock"):
    with (directory / name).open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            message = ("this run already has an active controller or worker" if name == ".lock"
                       else "this run already has a history registration in progress")
            raise HandoffError(message) from exc
        # POSIX workers inherit this lock. Windows workers belong to a kill-on-close job.
        yield lock.fileno()


def worker_path(value: str) -> str:
    found = shutil.which(os.path.expanduser(value))
    if not found:
        raise HandoffError(f"executable not found: {value}")
    return str(Path(found).absolute())


def reasoning_effort(value: str | None) -> str | None:
    return None if value in (None, "default") else bounded_text(value, "reasoning effort", 60)


def discover() -> tuple[str, str]:
    server, data, _ = state_installation()
    return server, data


def settings(args) -> dict:
    workspace = Path(args.workspace).expanduser().resolve(strict=True)
    if not workspace.is_dir():
        raise HandoffError("workspace must be a directory")
    if bool(args.state_server) != bool(args.state_root):
        raise HandoffError("supply --state-server and --state-root together")
    server, state_root, node = state_installation()
    installed = (args.state_server, args.state_root) if args.state_server else (server, state_root)
    if not all(installed):
        raise HandoffError("shared-state installation not found; supply --state-server and --state-root")
    server, state_root = (Path(value).expanduser().resolve(strict=True) for value in installed)
    if not server.is_file() or not state_root.is_dir():
        raise HandoffError("expected an existing shared-state server file and data directory")
    codex = None
    if args.backend == "codex":
        codex = worker_path(args.codex or codex_command())
    focus = [bounded_text(term, "focus term", 60) for term in args.focus]
    if len(focus) > 6 or len(args.source) > 8:
        raise HandoffError("use at most six focus terms and eight pinned sources")
    goal = bounded_text(args.goal, "starting point", 1_800, empty=True)
    return {
        "workspace": str(workspace),
        "project": bounded_text(args.project or workspace.name, "project", 200),
        "goal": goal,
        "question": bounded_text(args.question, "question", 350) if args.question else None,
        "focus": list(dict.fromkeys(focus)),
        "sources": list(dict.fromkeys(workspace_file(workspace, path) for path in args.source)),
        "codex": codex,
        "backend": args.backend,
        "node": worker_path(args.node or (node if not args.state_server else "node")),
        "state_server": str(server),
        "state_root": str(state_root),
        "rounds": args.rounds,
        "seconds": args.seconds,
        "round_seconds": args.round_seconds,
        "max_tokens": args.max_tokens,
        "tool_limit": args.tool_limit,
        "pages": args.pages,
        "retry_transient": not args.no_retry,
        "sandbox": args.sandbox,
        "model": args.model,
        "provider": args.provider,
        "reasoning_effort": reasoning_effort(args.reasoning_effort),
        "deliverable": (args.deliverable or "").strip() or None,
    }


def new_state(config: dict) -> dict:
    seconds = config["seconds"]
    return {
        "version": 1, "id": uuid.uuid4().hex, "config": config,
        "deadline": time.time() + seconds if seconds is not None else None, "status": "ready", "reason": None,
        "retry_at": None, "needs_retry_confirmation": False, "completed": 0, "attempts": 0,
        "workers": {}, "settled_notes": [],
        "usage": asdict(Usage()), "unreported_attempts": 0, "pending": None, "last": None,
    }


def round_dir(directory: Path, pending: dict) -> Path:
    return directory / f"round-{pending['number']:03d}"


def previous_context(last: dict | None) -> dict | None:
    if last is None:
        return None
    body = last["body"]
    return {
        "id": last["id"], "revision": last["revision"], "actor": last["actor"],
        "question": body["question"], "finding": body["finding"], "interpretation": body["interpretation"],
        "role": body.get("role"), "worker_model": body.get("worker_model"),
        "worker_provider": body.get("worker_provider"),
        "proposed_question": body["next_question"], "reason": body["reason"],
        "suggestion_reason": body.get("next_reason"),
        "evidence": [{key: item[key] for key in ("observation", "kind", "conditions", "path", "locator")}
                     for item in body["evidence"]],
    }


def project_entries(decisions: list[dict]) -> list[dict]:
    entries = []
    for row in decisions:
        identifier = row.get("decisionId", "")
        if row.get("status") == "invalidated" or not (
                identifier == "PROJECT-STRUCTURE" or identifier.startswith("PROJECT-MODULE-")):
            continue
        sources = []
        for evidence in row.get("evidence", []):
            path = evidence.get("path") if isinstance(evidence, dict) else evidence
            if isinstance(path, str) and path:
                sources.append(path)
                break
        entries.append({"decision_id": identifier, "subject": row.get("subject"), "sources": sources})
        if len(entries) == 8:
            break
    return entries


def recent_judgments(decisions: list[dict], previous_id: str | None) -> list[dict]:
    entries = []
    for row in decisions:
        identifier = row.get("decisionId", "")
        if (not identifier or identifier == previous_id or row.get("status") == "invalidated"
                or identifier == "PROJECT-STRUCTURE" or identifier.startswith("PROJECT-MODULE-")):
            continue
        entries.append({
            "id": identifier, "subject": row.get("subject"), "revision": row.get("revision"),
            "actor": row.get("actorId"), "status": row.get("status"),
        })
        if len(entries) == 5:
            break
    return entries


def prepare(directory: Path, state: dict, shared: SharedState) -> list[dict]:
    config, last = state["config"], state["last"]
    last_id = last["id"] if last else None
    revision, decisions = shared.view(config["pages"], required_decision=last_id)
    if last:
        decision = next(row for row in decisions if row["decisionId"] == last_id)
        last = shared.handoff(decision, last)
    role = last["body"]["next"] if last else "research"
    if role not in ROLE_FILES:
        raise SharedError("HANDOFF_NOT_CONTINUING", "the shared handoff does not schedule another round")
    previous = previous_context(last)
    start = config.get("goal") or ""
    context = {"goal": start, "user_question": config.get("question"), "previous_handoff": previous}
    if not user_question(context):
        context.pop("user_question")
    question, _ = round_input_topic(context)
    focus = last["body"]["next_focus"] if last else config["focus"]
    pending = state["pending"] or {
        "number": state["completed"] + 1,
        "active_attempt": None, "retried": False, "publishing": False, "body": None,
    }
    pending.update(role=role, revision=revision)
    target = round_dir(directory, pending)
    target.mkdir(mode=0o700, exist_ok=True)
    shared_context = {"project_id": config["project"], "workspace": config["workspace"], "revision": revision}
    if last_id:
        shared_context["previous_decision"] = last_id
    if entries := project_entries(decisions):
        shared_context["entries"] = entries
    suggestion_evidence = []
    starting_question = question or ""
    if last:
        starting_question = "\n".join(filter(None, (start, user_question(context))))
        suggestion_evidence = select_evidence(decisions, question or "", focus, last_id)
    project_evidence = select_evidence(decisions, starting_question, config["focus"], last_id)
    write_json(target / "context.json", {
        **context, "focus": focus, "requested_deliverable": config.get("deliverable"),
        "role": role, "read_revision": revision, "pinned_sources": config["sources"],
        "shared_state": shared_context,
        "recent_judgments": recent_judgments(decisions, last_id),
        **({"project_evidence": project_evidence} if project_evidence else {}),
    })
    state["pending"] = pending
    write_json(directory / "state.json", state)
    return suggestion_evidence


def role_reference(workspace: Path, role: str) -> str:
    skill = ROLE_FILES[role]
    for folder in (Path(".agents/skills") / skill, Path("skills") / skill, Path(ROLE_FOLDERS[role])):
        source = folder / "SKILL.md"
        if (workspace / source).is_file():
            return source.as_posix()
    return (PLUGIN / "skills" / skill / "SKILL.md").as_posix()


def prompt_requirements(context: dict) -> dict:
    return {"goal": context.get("goal"), "user_question": user_question(context),
            "requested_deliverable": context.get("requested_deliverable"), "pinned_sources": context.get("pinned_sources")}


def make_prompt(role: str, context: dict, *, workspace: Path, round_number: int, previous_requirements=None, backend="codex") -> str:
    data = {key: context[key] for key in ("shared_state", "project_evidence", "recent_judgments", "user_notes")
            if context.get(key)}
    heading = (
        "本轮由你根据对象的实际状态、原件与工作反馈，形成和修订自己的问题、判断与行动。"
        "用户给出的 goal 和 user_question 可作为起点。共享项目里的判断与交接都可重新检验。"
        "你可以采纳、改写或直接放弃上一轮的问题和关注点，也可以从新发现出发另立问题。"
        "若新的证据改变了什么值得研究，可以在本轮转向。需要时也可以先厘清现有证据，再决定是否提出问题。\n"
    )
    if previous := context.get("previous_handoff"):
        previous_round = {key: previous[key] for key in ("actor", "role", "question") if previous.get(key)}
        if finding := previous.get("finding"):
            first_line = finding.splitlines()[0]
            first_sentence = re.split(r"(?<=[。！？])|(?<=[.!?])\s+", first_line, maxsplit=1)[0]
            previous_round["finding"] = first_sentence if len(first_sentence) <= 180 else first_sentence[:179] + "…"
        if evidence := previous.get("evidence"):
            previous_round["evidence"] = [
                {key: item[key] for key in ("conditions", "path", "locator") if item.get(key)}
                for item in evidence[:2]
            ]
        if record_file := context.get("previous_round_record_file"):
            previous_round["record_file"] = record_file
        suggestion = {key: value for key, value in {
            "question": previous.get("proposed_question"), "topics": context.get("focus"),
        }.items() if value}
        if suggestion:
            if reason := previous.get("suggestion_reason"):
                suggestion["reason"] = reason
            if evidence_file := context.get("suggestion_evidence_file"):
                suggestion["evidence_file"] = evidence_file
            previous_round["optional_suggestion"] = suggestion
        data["previous_round"] = previous_round
    else:
        if topics := context.get("focus"):
            data["initial_topics"] = topics
        if matches := context.get("related_evidence"):
            data["project_evidence"] = matches
    requirements = prompt_requirements(context)
    if previous_requirements is not None:
        updates = {key: value for key, value in requirements.items() if value != previous_requirements.get(key)}
        data.update(updates)
        if updates:
            heading += "本轮附有用户提供材料或交付要求的更新。空值表示用户取消该项。\n"
    else:
        data.update({key: value for key, value in requirements.items() if value})
        guidance = role_reference(workspace, role)
        heading += (
            f"本轮参与{'评审' if role == 'review' else '研究'}。遵循用户约定和工作区指引，按需查阅角色技能 {guidance}。\n"
            "遵守用户约定的操作范围。评审应独立判断，有什么发现就记录什么。\n"
            "按用户要求交付（如有），记录值得接续的观察、解释、分歧及其来源。完整材料保存在原件，"
            "交接可引用至多三条原件证据。没有形成明确问题或缺少新证据时，可以留空并说明实际情况。"
            "选择 next（research、review、stop 或 blocked）并说明 reason，next_question 可留空。\n"
        )
    if "shared_state" in data:
        access = ("使用 research_loop_state 的共享状态工具打开该项目会话（project_open_session），"
                  "显式传入 workspaceRoot 和 projectId，再用 project_get_surface 读取。"
                  if backend == "codex" else "用 shared_state_surface 读取，读写显式指定本轮 projectId，"
                  "工作区由 DSH 会话提供。")
        heading += ("用户启动的研究接力已授权本轮接入 shared_state 指向的工作区和项目。" + access +
                    "核对相关记录与原件，使用原生工具登记值得跨对话保留的观察、判断或文件版本。"
                    "保留署名、依据和原件定位。把历史记录当作有出处的材料来判断。"
                    "无法接入该项目时，报告阻塞原因并结束本轮。\n")
    if previous:
        heading += "previous_round 提供前一轮发现的开头和证据定位。optional_suggestion 保留前一轮留下的建议。\n"
        if context.get("previous_round_record_file"):
            heading += "如需查阅上一轮的发现全文、解释或完整证据条目，可打开 previous_round.record_file 并查看 context.previous_handoff。\n"
        if context.get("suggestion_evidence_file"):
            heading += "optional_suggestion.evidence_file 指向按该建议检索的材料，由你决定是否打开。\n"
    if data.get("recent_judgments") and "shared_state" in data:
        heading += "如需查阅近期判断的正文，可用 recent_judgments 中的 ID 在共享项目中查找。\n"
    if role == "research" and previous:
        heading += ("若问题反复缩到同一特例，考虑继续细分会改变哪条解释，"
                    "或已有机制能否对尚未检验的条件作出可区分的预报。"
                    "交接可用 reason 留下自己选择的依据。\n")
    heading += ("交接的 finding 首句简述最值得接续的发现及其适用范围。reason 说明本轮为何选择 next。"
                "交接另有字符串字段 next_reason。提出可选追问时，用一句话说明它可能改变哪条判断，"
                "或能区分哪些解释。没有这类理由时填空字符串。数值精度和登记依据可随证据或原件保留。\n"
                "中途用简短文字说明进展。形成可交接的认识后收束。"
                "只在本轮工具与登记工作结束后，按 handoff.schema.json 输出一次最终交接 JSON。\n")
    return (
        f"{heading}研究接力 · 第 {round_number} 轮\n"
        "<research_context>\n" + compact(data) + "\n</research_context>\n"
    )


def budget_reason(state: dict) -> str | None:
    config = state["config"]
    rounds = config["rounds"]
    if rounds is not None:
        if state["completed"] >= rounds:
            return "round_budget"
        if state["attempts"] >= rounds + int(config["retry_transient"]):
            return "attempt_budget"
    if state["deadline"] is not None and time.time() >= state["deadline"]:
        return "time_budget"
    # Reported input includes its cached subset; output includes reasoning.
    reported_tokens = state["usage"]["input_tokens"] + state["usage"]["output_tokens"]
    if config["max_tokens"] is not None and reported_tokens >= config["max_tokens"]:
        return "reported_token_budget"
    return None


def finish(directory: Path, state: dict, status: str, reason: str, *, confirm=False, retry_at=None):
    state.update(status=status, reason=reason, retry_at=retry_at, needs_retry_confirmation=confirm)
    write_json(directory / "state.json", state)


def finish_stop_request(directory: Path, state: dict) -> bool:
    stop = directory / STOP_FILE
    if not stop.exists():
        return False
    if state["status"] not in TERMINAL:
        finish(directory, state, "finished", "user_stop")
    (directory / PAUSE_FILE).unlink(missing_ok=True)
    stop.unlink(missing_ok=True)
    return True


def settle_attempt(directory: Path, state: dict, outcome: str, retry_after: int | None) -> bool:
    pending = state["pending"]
    attempt = round_dir(directory, pending) / f"attempt-{pending['active_attempt']:03d}"
    events = read_events(attempt / "events.jsonl")
    pending["context_compacted"] = events.context_compacted
    worker = state.get("workers", {}).get(pending["role"])
    if events.context_compacted and worker and worker["thread_id"] == events.thread_id:
        worker["context_compacted"] = True
    if attempt.is_dir():
        report = records(directory, pending["number"], pending["active_attempt"])["usage"]
        write_json(attempt / "usage.json", report)
    else:
        report = read_usage(attempt / "events.jsonl", None, 1, None)
    measured = report["totals_observed"]
    required = ("input_tokens", "output_tokens")
    accounted = report["observed_request_count"]
    usage_reported = all(measured[field] is not None for field in required) and (
        not accounted or all(report["field_coverage"][field] == accounted for field in required)
    )
    usage = Usage(**state["usage"])
    usage.add(measured)
    state["usage"] = asdict(usage)
    state["unreported_attempts"] += not usage_reported
    pending["active_attempt"] = None
    if outcome in {"success", "success_tool_budget"}:
        try:
            path = attempt / "result.json"
            if path.stat().st_size > 48_000:
                raise HandoffError("worker handoff exceeds 48 KB")
            result = validate(read_worker_result(path), Path(state["config"]["workspace"]))
            pending["body"] = {
                **result, "kind": "research-loop-handoff", "schema_version": 1,
                "run_id": state["id"], "round": pending["number"], "role": pending["role"],
                "input_revision": pending["revision"], "worker_thread_id": events.thread_id,
            }
            if "dispatch" in pending:
                pending["body"].update(pending["dispatch"])
            elif state["config"].get("backend") == "dsh":
                pending["body"]["worker_provider"] = state["config"]["provider"]
                pending["body"]["worker_model"] = state["config"]["model"]
            pending["usage_unreported"] = not usage_reported
            pending["stop_after_publish"] = "tool_budget" if outcome == "success_tool_budget" else None
            write_json(directory / "state.json", state)
            return True
        except (OSError, ValueError):
            finish(directory, state, "paused", "invalid_handoff", confirm=True)
            return False
    delay = max(2, retry_after or 0)
    deadline = state["deadline"]
    if (outcome == "transport" and state["config"]["retry_transient"] and not pending["retried"]
            and delay <= 10 and (deadline is None or time.time() + delay < deadline) and not budget_reason(state)):
        pending["retried"] = True
        write_json(directory / "state.json", state)
        time.sleep(delay)
        return True
    confirm = events.possible_effects or outcome in {
        "timeout", "tool_budget", "interrupted", "user_pause", "uncertain_attempt", "worker_failed", "worker_may_have_acted",
    }
    finish(directory, state, "paused", outcome, confirm=confirm,
           retry_at=time.time() + retry_after if retry_after else None)
    return False


def fingerprint(body: dict) -> str:
    evidence = sorted((item["path"], item["locator"], item["observation"]) for item in body["evidence"])
    fields = ("question", "next_question", "finding", "interpretation", "reason", "role", "next")
    return digest({**{key: body.get(key) for key in fields}, "evidence": evidence})


def publish(directory: Path, state: dict, shared: SharedState):
    pending = state["pending"]
    body = pending["body"]
    identifier = f"research-loop-{state['id']}-{pending['number']}"
    actor = f"research-loop/{state['id'][:10]}/{pending['role']}-{pending['number']}"
    revision = None
    base = pending["revision"]
    if pending["publishing"]:
        revision = shared.receipt(identifier, digest(body))
        if revision is None:
            base, _ = shared.view(1)
    else:
        pending["publishing"] = True
        write_json(directory / "state.json", state)
    if revision is None:
        try:
            revision = shared.publish(identifier, actor, body, base)
        except SharedError as exc:
            if exc.code not in ("REVISION_CONFLICT", "STATE_BUSY"):
                raise
            base, _ = shared.view(1)
            revision = shared.publish(identifier, actor, body, base)
    earlier = state["last"]
    repeated = earlier is not None and fingerprint(earlier["body"]) == fingerprint(body)
    state["last"] = {"id": identifier, "actor": actor, "revision": revision, "body": body}
    route = pending.get("worker_route")
    thread_id = body.get("worker_thread_id")
    if route and thread_id:
        workers = state.setdefault("workers", {})
        previous = workers.get(pending["role"], {})
        worker = {"route": route, "thread_id": thread_id, "dispatches": 1,
                  "requirements": pending.get("requirements"), "context_compacted": pending.get("context_compacted", False)}
        if previous.get("thread_id") == thread_id:
            worker["dispatches"] = previous.get("dispatches", WORKER_ROUND_LIMIT)
            if previous.get("history_section_id"):
                worker["history_section_id"] = previous["history_section_id"]
        workers[pending["role"]] = worker
    state["settled_notes"] = sorted(set(state.get("settled_notes", []) + pending.get("note_ids", [])))
    state["completed"] += 1
    state["pending"] = None
    if body["next"] == "stop":
        finish(directory, state, "finished", "researcher_stop")
    elif body["next"] == "blocked":
        finish(directory, state, "blocked", "researcher_blocked")
    elif pending.get("stop_after_publish"):
        finish(directory, state, "budget", pending["stop_after_publish"])
    elif pending["usage_unreported"] and state["config"]["max_tokens"] is not None:
        finish(directory, state, "paused", "usage_unreported", confirm=True)
    elif repeated:
        finish(directory, state, "finished", "repeated_handoff")
    else:
        write_json(directory / "state.json", state)


def index_latest_work(directory: Path, state: dict):
    body = state["last"]["body"]
    worker = state.get("workers", {}).get(body["role"], {})
    thread_id = body.get("worker_thread_id")
    if (worker.get("route", {}).get("backend") != "codex" or not state["config"].get("codex")
            or worker.get("thread_id") != thread_id or worker.get("history_section_id") or not rollout_path(thread_id)):
        return
    from codex_sidebar import index_published_thread

    try:
        with lock_run(directory, name=".sidebar.lock"):
            worker["history_section_id"] = index_published_thread(state, body)
            write_json(directory / "state.json", state)
    except (HandoffError, OSError, ValueError) as exc:
        print(f"research_loop: 未能登记 Codex 历史分组 ({exc})", file=sys.stderr, flush=True)


def relay(directory: Path, state: dict, lock_fd: int, *, one_round: bool, launch_receipt: Path | None = None):
    config = state["config"]
    deadline = state["deadline"]
    tool_limit = config["tool_limit"]
    pause_request = directory / PAUSE_FILE
    finish(directory, state, "running", "")
    try:
        with SharedState(config, directory / "shared-state.stderr.log") as shared:
            if launch_receipt:
                write_json(launch_receipt, {"run": str(directory), "controller_pid": os.getpid(), "status": "running"})
            if config.get("dsh_continuable"):
                print(compact({"type": "dsh_controller_ready", "run": str(directory)}), flush=True)
            while state["status"] in READY:
                pending = state["pending"]
                if pending and pending["body"] is not None:
                    publish(directory, state, shared)
                    if state["status"] == "running":
                        if pause_request.exists():
                            finish(directory, state, "paused", "user_pause")
                        elif one_round:
                            finish(directory, state, "ready", "round_complete")
                    index_latest_work(directory, state)
                    if one_round:
                        break
                    continue
                if pending and pending["active_attempt"] is not None:
                    attempt = round_dir(directory, pending) / f"attempt-{pending['active_attempt']:03d}"
                    events = read_events(attempt / "events.jsonl")
                    has_result = events.completed and (attempt / "result.json").is_file()
                    if tool_limit is not None and events.tool_starts > tool_limit:
                        outcome = "success_tool_budget" if has_result else "tool_budget"
                    else:
                        outcome = "success" if has_result else "uncertain_attempt"
                    if not settle_attempt(directory, state, outcome, None):
                        break
                    continue
                if pause_request.exists():
                    finish(directory, state, "paused", "user_pause")
                    break
                if reason := budget_reason(state):
                    finish(directory, state, "budget", reason)
                    break
                timeout = config["round_seconds"]
                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        finish(directory, state, "budget", "time_budget")
                        break
                    timeout = remaining if timeout is None else min(timeout, remaining)
                suggestion_evidence = prepare(directory, state, shared)
                pending = state["pending"]
                target = round_dir(directory, pending)
                context = read_json(target / "context.json")
                notes = unseen_notes(directory, state.get("settled_notes", []))
                if notes:
                    context["user_notes"] = notes
                pending["note_ids"] = [note["id"] for note in notes]
                route = {key: config.get(key) for key in ("backend", "provider", "model", "reasoning_effort")}
                if route["backend"] == "dsh":
                    route["host_parent"] = os.environ.get("RESEARCH_LOOP_DSH_PARENT")
                worker = state.get("workers", {}).get(pending["role"]) or {}
                resume_id = None
                if (route == worker.get("route") and worker.get("dispatches", WORKER_ROUND_LIMIT) < WORKER_ROUND_LIMIT
                        and worker.get("requirements") is not None and not worker.get("context_compacted")
                        and not pending["retried"] and not pending.get("retry_fresh")):
                    resume_id = worker.get("thread_id")
                first_line = None
                durable_dsh = route["backend"] == "dsh" and config.get("dsh_continuable")
                if route["backend"] == "dsh" and not durable_dsh:
                    resume_id = None
                elif resume_id and route["backend"] == "codex":
                    rollout = rollout_path(resume_id)
                    first_line = continuation_line(rollout) if rollout else None
                    if first_line is None:
                        resume_id = None
                attempt_number = state["attempts"] + 1
                attempt = target / f"attempt-{attempt_number:03d}"
                input_file = attempt / "input.json"
                if context.get("previous_handoff"):
                    context["previous_round_record_file"] = input_file.as_posix()
                evidence_file = attempt / "suggestion-evidence.json"
                if suggestion_evidence:
                    context["suggestion_evidence_file"] = evidence_file.as_posix()
                prompt = make_prompt(pending["role"], context, workspace=Path(config["workspace"]), backend=route["backend"],
                                     round_number=pending["number"],
                                     previous_requirements=worker["requirements"] if resume_id else None)
                if not resume_id:
                    schema = read_json(PLUGIN / "scripts/handoff.schema.json")
                    prompt += "\n最终交接的 JSON schema：\n" + compact(schema) + "\n"
                if resume_id:
                    worker["dispatches"] += 1
                pending["worker_route"] = route
                pending["requirements"] = prompt_requirements(context)
                state["attempts"] = attempt_number
                pending["active_attempt"] = attempt_number
                pending["dispatch"] = {
                    f"worker_{key}": config[key] for key in ("provider", "model", "reasoning_effort") if config.get(key)
                }
                write_json(directory / "state.json", state)
                attempt.mkdir(mode=0o700)
                if suggestion_evidence:
                    write_json(evidence_file, suggestion_evidence)
                write_json(input_file, {"context": context, "prompt": prompt,
                                        "resume_thread_id": resume_id, "route": route,
                                        "rollout_first_line": first_line})
                try:
                    if config.get("backend") == "dsh":
                        from dsh_worker import execute as execute_dsh

                        outcome, retry_after = execute_dsh(attempt, prompt, timeout, tool_limit, pause_request, resume_id)
                    else:
                        outcome, retry_after = execute({**config, "resume_worker": resume_id}, attempt, prompt, timeout, lock_fd, pause_request)
                except OSError:
                    outcome, retry_after = "configuration", None
                if not settle_attempt(directory, state, outcome, retry_after):
                    break
    except SharedError as exc:
        finish(directory, state, "paused", f"shared_state:{exc.code}")
        print(f"research_loop shared state ({exc.code}): {exc}", file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        finish(directory, state, "paused", "controller_interrupted", confirm=bool(
            state["pending"] and state["pending"]["active_attempt"] is not None))
    finally:
        finish_stop_request(directory, state)


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def menu() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="start an explicitly authorized relay")
    start.add_argument("--workspace", required=True)
    start.add_argument("--project")
    start.add_argument("--starting-question", "--goal", dest="goal", default="",
                       help="optional starting point for the researchers to assess")
    start.add_argument("--question")
    start.add_argument("--deliverable", help="research outputs requested by the user")
    start.add_argument("--focus", action="append", default=[])
    start.add_argument("--source", action="append", default=[])
    start.add_argument("--codex")
    start.add_argument("--node")
    start.add_argument("--state-server")
    start.add_argument("--state-root")
    start.add_argument("--run-root", help="directory for private local execution checkpoints")
    start.add_argument("--rounds", type=int, help="optional limit on completed rounds")
    start.add_argument("--seconds", type=int, help="optional time limit for the entire run")
    start.add_argument("--round-seconds", type=int, help="optional time limit per worker attempt")
    start.add_argument("--max-tokens", type=int, help="optional reported-token limit checked between attempts")
    start.add_argument("--tool-limit", type=int, help="optional limit on tool starts per worker attempt")
    start.add_argument("--pages", type=int, choices=range(1, 6), default=3, help="maximum local decision pages per round")
    start.add_argument("--no-retry", action="store_true")
    start.add_argument("--sandbox", choices=("read-only", "workspace-write"), default="workspace-write")
    start.add_argument("--model", help="Codex model ID for all rounds; defaults to the CLI's configured model")
    start.add_argument("--reasoning-effort", help="reasoning effort supported by this model; default uses host settings")
    start.add_argument("--backend", choices=("codex", "dsh"), default="codex")
    start.add_argument("--dsh-continuable", action="store_true", help=argparse.SUPPRESS)
    start.add_argument("--provider", help="DSH provider ID as selected by the host")
    start.add_argument("--dry-run", action="store_true", help="read and show the first context; spend no model calls")
    start.add_argument("--background", action="store_true", help="detach the Codex relay from the initiating conversation")
    start.add_argument("--one-round", action="store_true", help="return after at most one published handoff")
    for name in ("resume", "status", "view", "pause"):
        command = commands.add_parser(name)
        command.add_argument("--run", required=True, type=Path)
        if name == "resume":
            command.add_argument("--background", action="store_true", help="detach the Codex relay")
            command.add_argument("--launch-id", help=argparse.SUPPRESS)
            command.add_argument("--retry-round", action="store_true", help="confirm retry after inspecting interrupted work")
            command.add_argument("--one-round", action="store_true", help="return after at most one published handoff")
            command.add_argument("--model", help="select the model for future worker dispatches in this run")
            command.add_argument("--dsh-continuable", action="store_true", help=argparse.SUPPRESS)
            command.add_argument("--provider", help="select the DSH provider for the next dispatch")
            command.add_argument("--reasoning-effort", help="set the next worker's effort or default")
            command.add_argument("--deliverable", help="update requested research outputs for future rounds")
    history = commands.add_parser("history", help="read published rounds without starting or resuming research")
    scope = history.add_mutually_exclusive_group()
    scope.add_argument("--workspace", type=Path, help="list tasks in this workspace (defaults to the current directory)")
    scope.add_argument("--run", type=Path, help="show the history of this run")
    selection = history.add_mutually_exclusive_group()
    selection.add_argument("--round", type=positive_int, help="show one published round in detail; requires --run")
    selection.add_argument("--page", type=positive_int, default=1, help="page of tasks or published rounds")
    history.add_argument("--text", action="store_true", help="format for direct reading instead of JSON")
    record = commands.add_parser("record", help="read saved input and usage for an attempt")
    record.add_argument("--run", required=True, type=Path)
    record.add_argument("--round", required=True, type=positive_int)
    record.add_argument("--attempt", type=positive_int)
    record.add_argument("--text", action="store_true", help="format for direct reading")
    record.add_argument("--events", action="store_true", help="include visible worker messages and tool activity")
    browse = commands.add_parser("browse", help="browse research records in this terminal")
    browse_scope = browse.add_mutually_exclusive_group()
    browse_scope.add_argument("--workspace", type=Path, default=Path.cwd())
    browse_scope.add_argument("--run", type=Path, help="open this task directly")
    action = commands.add_parser("history-action", help="add a local Codex desktop action for research history")
    action.add_argument("--workspace", type=Path, default=Path.cwd())
    sidebar = commands.add_parser("sidebar", help="register work threads in Codex desktop history")
    sidebar.add_argument("--run", required=True, type=Path)
    sidebar.add_argument("--codex", help="Codex executable for the host storing these threads")
    note = commands.add_parser("note", help="save a human note for the next research round")
    note.add_argument("--run", required=True, type=Path)
    note.add_argument("text", help="note text, or - to read UTF-8 from standard input")
    return parser


def summary(directory: Path, state: dict) -> dict:
    last = state["last"]
    pending = state["pending"]
    activity = None
    if pending:
        target = round_dir(directory, pending)
        context = read_json(target / "context.json")
        attempt = pending["active_attempt"]
        question, label = round_input_topic(context)
        activity = {"round": pending["number"], "role": pending["role"], "question": question, "question_label": label}
        if attempt is not None:
            events = read_events(target / f"attempt-{attempt:03d}" / "events.jsonl")
            activity.update(attempt=attempt, tool_starts=events.tool_starts,
                            last_tool=events.last_tool, last_tool_event=events.last_tool_event,
                            worker_thread_id=events.thread_id)
    return {
        "run": str(directory), "status": state["status"], "reason": state["reason"],
        "model": state["config"].get("model"), "provider": state["config"].get("provider"), "activity": activity,
        "reasoning_effort": state["config"].get("reasoning_effort"),
        "deliverable": state["config"].get("deliverable"),
        "pause_requested": (directory / PAUSE_FILE).exists(),
        "stop_requested": (directory / STOP_FILE).exists(),
        "completed_rounds": state["completed"], "worker_attempts": state["attempts"],
        "reported_usage": state["usage"], "attempts_without_usage": state["unreported_attempts"],
        "needs_retry_confirmation": state["needs_retry_confirmation"], "retry_at": state["retry_at"],
        "last_handoff": last["id"] if last else None,
        "last_finding": last["body"]["finding"] if last else None,
        "last_evidence": last["body"]["evidence"] if last else [],
        "handoff_summary": last["body"]["reason"] if last else None,
    }


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


def output_history(args, value):
    if args.text:
        print(history_text(value), flush=True)
    else:
        output(value)


def launch_background(directory: Path, options: list[str]):
    launch_id = uuid.uuid4().hex
    receipt = directory / f"launch-{launch_id}.json"
    log_path = directory / f"controller-{launch_id}.log"
    command = [sys.executable, "-B", str(Path(__file__).resolve()), "resume", "--run", str(directory),
               "--launch-id", launch_id, *options]
    detach = {"start_new_session": True}
    if os.name == "nt":
        detach = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    with log_path.open("xb") as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **detach)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if receipt.is_file():
            return {**read_json(receipt), "controller_log": str(log_path)}
        if process.poll() is not None:
            if receipt.is_file():
                return {**read_json(receipt), "controller_log": str(log_path)}
            raise HandoffError(f"background controller failed to start: {log_path.read_text(encoding='utf-8', errors='replace').strip()}")
        time.sleep(0.05)
    return {"run": str(directory), "controller_pid": process.pid, "status": "starting", "controller_log": str(log_path)}


def _interrupt(*_):
    raise KeyboardInterrupt


def main() -> int:
    args = menu().parse_args()
    try:
        if os.environ.get("RESEARCH_LOOP_WORKER") == "1" and args.command in {"start", "resume"}:
            raise HandoffError("a research-loop worker cannot start or resume another controller")
        if args.command == "history" and args.run is None:
            if args.round is not None:
                raise HandoffError("--round requires --run")
            workspace = (args.workspace or Path.cwd()).expanduser().resolve(strict=True)
            if not workspace.is_dir():
                raise HandoffError("workspace must be a directory")
            output_history(args, workspace_history(workspace, args.page))
            return 0
        if args.command == "history-action":
            from desktop_history_action import install_history_action

            output(install_history_action(args.workspace.expanduser().resolve(strict=True)))
            return 0
        if args.command == "browse":
            from terminal_history import browse, browse_run

            if args.run:
                try:
                    browse_run(args.run.expanduser().resolve(strict=True))
                except (EOFError, KeyboardInterrupt):
                    print()
            else:
                browse(args.workspace.expanduser().resolve(strict=True))
            return 0
        if args.command == "start":
            if args.background and (args.backend == "dsh" or args.dry_run):
                raise HandoffError("background launch requires a live Codex run")
            if args.backend == "dsh" and (not args.provider or not args.model):
                raise HandoffError("DSH start requires an exact provider/model selection")
            limits = (args.rounds, args.seconds, args.round_seconds, args.max_tokens, args.tool_limit)
            if any(limit is not None and limit < 1 for limit in limits):
                raise HandoffError("explicit limits must be positive")
            config = settings(args)
            config["dsh_continuable"] = args.dsh_continuable
            state = new_state(config)
            root = Path(args.run_root or (Path(config["workspace"]) / ".research-loop")).expanduser().resolve()
            directory = root / state["id"]
            directory.mkdir(mode=0o700, parents=True)
            write_json(directory / "state.json", state)
            print(f"research_loop run: {directory}", file=sys.stderr, flush=True)
            if args.background:
                output(launch_background(directory, ["--one-round"] if args.one_round else []))
                return 0
            if args.dry_run:
                with lock_run(directory), SharedState(config, directory / "shared-state.stderr.log") as shared:
                    prepare(directory, state, shared)
                output({"run": str(directory), "context": read_json(round_dir(directory, state["pending"]) / "context.json")})
                return 0
        else:
            directory = args.run.expanduser().resolve(strict=True)
            state = read_json(directory / "state.json")
            if state.get("version") != 1:
                raise HandoffError("unsupported checkpoint version")
            if args.command == "history":
                output_history(args, run_history(directory, state, args.page, args.round))
                return 0
            if args.command == "sidebar":
                from codex_sidebar import sidebar

                if state["config"].get("backend", "codex") != "codex":
                    raise HandoffError("DSH tasks use /research-loop-history")
                executable = worker_path(args.codex or state["config"].get("codex") or codex_command())
                with lock_run(directory, name=".sidebar.lock"):
                    result = sidebar(directory, state, executable)
                output(result)
                return 0 if result["threads"] and not result["unavailable"] else 2
            if args.command == "record":
                value = records(directory, args.round, args.attempt, include_events=args.events)
                if args.text:
                    print(record_text(value))
                else:
                    output(value)
                return 0
            if args.command == "note":
                if state["status"] in TERMINAL:
                    raise HandoffError("已收束的任务没有后续轮次")
                text = sys.stdin.buffer.read().decode("utf-8") if args.text == "-" else args.text
                output(register_note(directory, text))
                return 0
            if args.command == "status":
                output(summary(directory, state))
                return 0
            if args.command == "pause":
                if state["status"] not in TERMINAL:
                    (directory / PAUSE_FILE).touch(mode=0o600)
                output(summary(directory, state))
                return 0
            if args.command == "view":
                number = state["pending"]["number"] if state["pending"] else state["completed"]
                path = round_dir(directory, {"number": number}) / "context.json"
                output(read_json(path) if path.is_file() else summary(directory, state))
                return 0
            if args.command == "resume" and args.background:
                if state["config"].get("backend") == "dsh" or args.launch_id:
                    raise HandoffError("background launch requires a Codex run")
                options = [item for item, enabled in (("--one-round", args.one_round), ("--retry-round", args.retry_round))
                           if enabled]
                for key in ("model", "provider", "reasoning_effort", "deliverable"):
                    if (value := getattr(args, key)) is not None:
                        options.append(f"--{key.replace('_', '-')}={value}")
                output(launch_background(directory, options))
                return 0
        with lock_run(directory) as lock_fd:
            state = read_json(directory / "state.json")
            if finish_stop_request(directory, state):
                output(summary(directory, state))
                return 0
            if state["status"] in TERMINAL:
                output(summary(directory, state))
                return 0 if state["status"] == "finished" else 2
            if state["needs_retry_confirmation"] and not getattr(args, "retry_round", False):
                raise HandoffError("inspect the prior attempt, then resume with --retry-round")
            if (state["retry_at"] or 0) > time.time():
                raise HandoffError(f"retry is available in {int(state['retry_at'] - time.time()) + 1} seconds")
            if args.command == "resume":
                if args.retry_round and state["pending"]:
                    state["pending"]["retry_fresh"] = True
                config = state["config"]
                if config.get("backend") == "dsh" and (
                    not args.provider or not args.model
                ):
                    raise HandoffError("DSH resume requires an exact provider/model selection")
                config["dsh_continuable"] = args.dsh_continuable
                route_changed = (
                    args.model is not None and args.model != config.get("model")
                    or args.provider is not None and args.provider != config.get("provider")
                )
                if args.reasoning_effort is not None:
                    config["reasoning_effort"] = reasoning_effort(args.reasoning_effort)
                elif route_changed:
                    config["reasoning_effort"] = None
                if args.deliverable is not None:
                    config["deliverable"] = args.deliverable.strip() or None
                (directory / PAUSE_FILE).unlink(missing_ok=True)
                if args.model is not None:
                    config["model"] = args.model
                if args.provider is not None:
                    config["provider"] = args.provider
                if state["attempts"] == 0 and state["pending"]:
                    state["pending"] = None  # Refresh a preview's context before starting its first worker.
            launch_id = getattr(args, "launch_id", None)
            if launch_id and not RUN_ID.fullmatch(launch_id):
                raise HandoffError("invalid launcher id")
            receipt = directory / f"launch-{launch_id}.json" if launch_id else None
            signal.signal(signal.SIGTERM, _interrupt)
            relay(directory, state, lock_fd, one_round=args.one_round, launch_receipt=receipt)
        output(summary(directory, state))
        return 0 if state["status"] in {"ready", "finished"} else 2
    except (HandoffError, SharedError, OSError, ValueError) as exc:
        print(f"research_loop: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
