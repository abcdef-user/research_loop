"""Serve the research control plugin from the workspace's own host."""

from __future__ import annotations

import argparse
import hashlib
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import webbrowser


PLUGIN = Path(__file__).resolve().parent
ASSETS = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/app.js": ("app.js", "text/javascript")}


def install_relay(explicit):
    if explicit:
        choices = [explicit.expanduser()]
    else:
        cache = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "plugins/cache"
        installed = sorted(cache.glob("*/research-loop/*/scripts/research_loop.py"), key=lambda path: (
            tuple(int(part) if part.isdigit() else -1 for part in path.parents[1].name.split(".")),
            path.stat().st_mtime,
        ), reverse=True)
        choices = [PLUGIN.parent / "scripts/research_loop.py", *installed]
    relay = next((path.resolve() for path in choices if path.is_file()), None)
    if relay is None:
        raise ValueError("请先安装 Research Loop，再打开研究控制台。")
    sys.path.insert(0, str(relay.parent))
    return relay


def bridge_request(workspace, action, body):
    path = workspace / ".research-loop/.research-control-dsh.json"
    connection = None
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
        connection = HTTPConnection("127.0.0.1", receipt["port"], timeout=15 if body is not None else 0.4)
        headers = {"Authorization": f"Bearer {receipt['key']}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection.request("POST" if body is not None else "GET", f"/{action}",
                           json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        value = json.loads(response.read())
        if response.status != 200:
            raise ValueError(value.get("error") or "DSH 拒绝了这次操作。")
        return value
    except (OSError, KeyError, json.JSONDecodeError) as exc:
        raise ValueError("请在发起任务的 DSH 对话里打开研究控制台（/research-control），再从网页操作。") from exc
    finally:
        if connection:
            connection.close()


def web_text(data, key, limit):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value.strip()) > limit:
        raise ValueError(f"{key} 需要文本，最多 {limit} 个字符。")
    return value.strip()


class Workspace:
    def __init__(self, workspace, root, relay):
        self.path, self.root, self.relay = workspace, root, relay

    def read_run(self, identifier):
        from history import RUN_ID
        from handoff import read_json

        if not RUN_ID.fullmatch(identifier):
            raise FileNotFoundError("无效的研究任务 ID。")
        directory = self.root / identifier
        if directory.resolve() != directory:
            raise FileNotFoundError("研究任务不在这个工作区。")
        state = read_json(directory / "state.json")
        if state.get("version") != 1 or state.get("id") != identifier:
            raise FileNotFoundError("找不到有效的研究任务。")
        return directory, state

    def catalogue(self):
        runs = []
        from history import RUN_ID, run_header

        for entry in self.root.iterdir():
            if not RUN_ID.fullmatch(entry.name):
                continue
            try:
                directory, state = self.read_run(entry.name)
                runs.append({**run_header(directory, state), "backend": state["config"].get("backend", "codex"),
                             "model": state["config"].get("model"), "updated": (directory / "state.json").stat().st_mtime})
            except (OSError, ValueError, KeyError, TypeError):
                continue
        try:
            dsh = bridge_request(self.path, "route", None)
        except ValueError:
            dsh = None
        return {"name": self.path.name, "workspace": str(self.path), "dsh": dsh,
                "runs": sorted(runs, key=lambda item: item["updated"], reverse=True)}

    def detail(self, directory, state):
        from collections import deque
        from handoff import read_json
        from research_loop import summary
        from history import published_round
        from records import attempts
        from run_records import stream

        data = summary(directory, state)
        completed = state["completed"]
        pending = (state.get("pending") or {}).get("number")
        rounds = []
        for number in range(1, max(completed, pending or 0) + 1):
            history = published_round(directory, state, number, detail=False) if number <= completed else {}
            rounds.append({"round": number, "question": history.get("question"), "role": history.get("role"),
                           "published": number <= completed, "attempts": attempts(directory, number)})
        notes = []
        for note_path in (directory / "notes").glob("*.json"):
            note = read_json(note_path)
            note["state"] = ("settled" if note["id"] in state.get("settled_notes", []) else
                             "dispatched" if note["id"] in (state.get("pending") or {}).get("note_ids", []) else "queued")
            notes.append(note)
        activity = data.get("activity")
        if activity and (attempt := activity.get("attempt")):
            log = directory / f"round-{activity['round']:03d}" / f"attempt-{attempt:03d}" / "events.jsonl"
            if log.is_file():
                activity["updated"] = log.stat().st_mtime
                items = [event.get("item") for _, event in reversed(deque(stream(log), maxlen=50))]
                last = next((item for item in items
                             if isinstance(item, dict) and item.get("type") == "agent_message"), None)
                tool = next((item for item in items
                             if isinstance(item, dict) and item.get("type") == activity.get("last_tool")), None)
                if tool:
                    command = tool.get("command") or tool.get("name") or tool.get("query")
                    if isinstance(command, str):
                        activity["last_tool"] = command[:700]
                if last:
                    activity["last_message"] = last.get("text", "")[:400]
        return {**data, "id": state["id"], "goal": state["config"].get("goal") or "",
                "backend": state["config"].get("backend", "codex"), "rounds": rounds,
                "updated": (directory / "state.json").stat().st_mtime,
                "notes": sorted(notes, key=lambda note: note["created_at"])}

    def start(self, body):
        goal = web_text(body, "goal", 1800)
        backend = body.get("backend", "codex")
        if backend == "dsh":
            if self.root != self.path / ".research-loop":
                raise ValueError("切回工作区默认任务目录后，可以从网页启动 DSH。")
            result = bridge_request(self.path, "start", {"goal": goal})
        elif backend == "codex":
            options = ["start", "--background", "--workspace", str(self.path), "--run-root", str(self.root)]
            if goal:
                options.append(f"--goal={goal}")
            for field, limit in (("model", 150), ("reasoning-effort", 60), ("deliverable", 1600)):
                if value := web_text(body, field, limit):
                    options.append(f"--{field}={value}")
            result = self.run_command(options)
        else:
            raise ValueError("请选择 Codex 或 DSH。")
        return {"id": Path(result["run"]).name if "run" in result else result["id"]}

    def run_command(self, options):
        command = [sys.executable, "-B", str(self.relay), *options]
        result = subprocess.run(command, cwd=self.path, capture_output=True, timeout=17, encoding="utf-8",
                                errors="replace", creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if result.returncode:
            raise ValueError(result.stderr.strip()[-1400:] or "研究控制器未接受这次操作。")
        return json.loads(result.stdout)

    def change(self, directory, state, action, body):
        from research_loop import PAUSE_FILE, READY, TERMINAL, finish, lock_run
        import research_loop as relay
        from run_records import register_note
        from handoff import HandoffError, read_json

        if Path(state["config"]["workspace"]).resolve() != self.path:
            raise ValueError("请在运行所属工作区打开控制台以进行操作。")
        if state["status"] in TERMINAL:
            raise ValueError("这次研究已经结束，历史可以继续查看。")
        stop = directory / getattr(relay, "STOP_FILE", ".stop")
        if stop.exists() and action != "stop":
            raise ValueError("正在结束这次研究。")
        if action == "note":
            return register_note(directory, web_text(body, "text", 6000))
        if action == "resume":
            if (directory / PAUSE_FILE).is_file() and state["status"] in READY and state["status"] != "ready":
                raise ValueError("正在等待本轮停止。确认暂停后可以继续。")
            if state["needs_retry_confirmation"] and body.get("confirm") is not True:
                raise ValueError("请先查看被打断的轮次，并确认可以重试。")
            if state["config"].get("backend") == "dsh":
                return bridge_request(self.path, "resume", {"id": state["id"], "confirm": body.get("confirm") is True})
            options = ["resume", "--run", str(directory), "--background"]
            if body.get("confirm") is True:
                options.append("--retry-round")
            return self.run_command(options)
        if action not in {"pause", "stop"}:
            raise FileNotFoundError("未找到该操作。")
        pause = directory / PAUSE_FILE
        if action == "stop":
            stop.touch(mode=0o600)
        pause.touch(mode=0o600)
        deadline = time.monotonic() + (18 if action == "stop" else 0)
        while True:
            try:
                with lock_run(directory):
                    current = read_json(directory / "state.json")
                    if current["status"] not in TERMINAL:
                        if action == "stop":
                            finish(directory, current, "finished", "user_stop")
                        elif current["status"] in READY:
                            confirm = bool((current.get("pending") or {}).get("active_attempt"))
                            finish(directory, current, "paused", "user_pause", confirm=confirm)
                    if action == "stop":
                        pause.unlink(missing_ok=True)
                        stop.unlink(missing_ok=True)
                    return {"status": current["status"], "pause_requested": pause.exists()}
            except HandoffError:
                if time.monotonic() >= deadline:
                    return {"status": "running", "pause_requested": True, "stop_pending": action == "stop"}
                time.sleep(0.2)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, data, kind="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def dispatch(self, *, write):
        from handoff import HandoffError
        from records import round_detail

        origin = self.server.url
        if self.headers.get("Host") != urlsplit(origin).netloc or (
            write and (self.headers.get("Origin") != origin or self.headers.get_content_type() != "application/json")
        ):
            return self.reply(403, {"error": "请从研究控制台本地页面操作。"})
        target = urlsplit(self.path)
        workspace = self.server.workspace
        parts = target.path.strip("/").split("/")
        try:
            if not write and target.path in ASSETS:
                name, kind = ASSETS[target.path]
                return self.reply(200, (PLUGIN / "ui" / name).read_bytes(), kind)
            if not write and target.path == "/api/health":
                return self.reply(200, {"instance": self.server.instance})
            overview = getattr(self.server, "overview", None)
            if overview:
                if not write and target.path == "/api/runs":
                    return self.reply(200, overview.catalogue())
                if not write and len(parts) == 2 and parts[0] == "open":
                    address = overview.open(parts[1])
                    self.send_response(303)
                    self.send_header("Location", address)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                raise FileNotFoundError("请先打开任务所属工作区。")
            if target.path == "/api/runs":
                if write:
                    with self.server.action_lock:
                        value = workspace.start(self.body())
                else:
                    value = workspace.catalogue()
                return self.reply(200, value)
            if len(parts) >= 3 and parts[:2] == ["api", "runs"]:
                directory, state = workspace.read_run(parts[2])
                if len(parts) == 3 and not write:
                    return self.reply(200, workspace.detail(directory, state))
                if len(parts) == 4 and write:
                    with self.server.action_lock:
                        directory, state = workspace.read_run(parts[2])
                        value = workspace.change(directory, state, parts[3], self.body())
                    return self.reply(200, value)
                if len(parts) == 5 and parts[3] == "rounds" and not write:
                    number = int(parts[4])
                    if not 1 <= number <= max(state["completed"], (state.get("pending") or {}).get("number", 0)):
                        raise FileNotFoundError("该研究轮次暂无记录。")
                    selection = parse_qs(target.query).get("attempt")
                    value = round_detail(directory, state, number, int(selection[0]) if selection else None)
                    return self.reply(200, value)
            raise FileNotFoundError("未找到该页面。")
        except FileNotFoundError as exc:
            self.reply(404, {"error": str(exc)})
        except (HandoffError, ValueError, subprocess.TimeoutExpired) as exc:
            self.reply(409, {"error": str(exc)})
        except (OSError, KeyError, TypeError) as exc:
            self.reply(500, {"error": f"无法读取研究状态（{type(exc).__name__}）。"})

    def body(self):
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= 32_000:
            raise ValueError("操作内容过长或为空。")
        value = json.loads(self.rfile.read(size))
        if not isinstance(value, dict):
            raise ValueError("操作参数格式无效。")
        return value

    def do_GET(self):
        self.dispatch(write=False)

    def do_POST(self):
        self.dispatch(write=True)


def live_url(marker):
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            return None
        port = record.get("port")
        instance = record.get("instance")
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(instance, str) or not instance:
            return None
        with_connection = HTTPConnection("127.0.0.1", port, timeout=0.35)
        try:
            with_connection.request("GET", "/api/health")
            response = with_connection.getresponse()
            if response.status == 200 and json.loads(response.read()) == {"instance": instance}:
                return f"http://127.0.0.1:{port}"
        finally:
            with_connection.close()
    except (OSError, HTTPException, ValueError):
        return None


def serve(workspace, marker, port, overview):
    from threading import Lock
    from research_loop import write_json

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        address = server.server_port
        server.url = f"http://127.0.0.1:{address}"
        server.workspace = workspace
        server.overview = overview
        server.instance = uuid4().hex
        server.action_lock = Lock()
        write_json(marker, {"port": address, "instance": server.instance})
        print(server.url, flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("open", "serve"))
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--run", type=Path)
    parser.add_argument("--run-root", type=Path)
    parser.add_argument("--relay", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--browser", action="store_true", help="open the live control page in the default browser")
    parser.add_argument("--all-workspaces", action="store_true", help="show research runs across registered workspaces")
    args = parser.parse_args()
    workspace = args.workspace.resolve(strict=True)
    default_root = workspace / ".research-loop"
    run = args.run.resolve(strict=True) if args.run else None
    if run and args.all_workspaces:
        parser.error("choose either --all-workspaces or --run")
    root = (args.run_root or (run.parent if run else default_root)).resolve()
    if not root.is_relative_to(default_root):
        raise ValueError("运行目录应位于工作区的 .research-loop 中。")
    relay = install_relay(args.relay)
    runtime = Workspace(workspace, root, relay)
    root.mkdir(parents=True, exist_ok=True)
    if run:
        runtime.read_run(run.name)
    identity = hashlib.sha256(str(relay).encode())
    identity.update(Path(__file__).read_bytes())
    identity.update((PLUGIN / "records.py").read_bytes())
    if args.all_workspaces:
        identity.update(b"|all-workspaces|")
        identity.update((PLUGIN / "overview.py").read_bytes())
    key = identity.hexdigest()[:12]
    marker = root / f".research-control-{key}.json"
    if args.action == "serve":
        overview = None
        if args.all_workspaces:
            from overview import AllWorkspaces

            overview = AllWorkspaces(workspace, Path(__file__).resolve())
        serve(runtime, marker, args.port, overview)
        return
    from research_loop import lock_run

    deadline = time.monotonic() + 7
    while not (url := live_url(marker)):
        from handoff import HandoffError

        try:
            with lock_run(root, name=f".research-control-{key}.lock"):
                if not (url := live_url(marker)):
                    url = launch(workspace, root, relay, marker, key, args.port, all_workspaces=args.all_workspaces)
                break
        except HandoffError:
            if time.monotonic() >= deadline:
                raise ValueError("研究控制台正由另一个入口启动，请稍后重试。")
            time.sleep(0.09)
    address = url + (f"/#run/{run.name}" if run else "/")
    print(address, flush=True)
    if args.browser and not webbrowser.open(address, new=2):
        raise ValueError("控制台已启动，但无法打开默认浏览器。请在浏览器打开上面的网址。")


def launch(workspace, root, relay, marker, key, port, *, all_workspaces=False):
    command = [sys.executable, "-B", str(Path(__file__).resolve()), "serve", "--workspace", str(workspace),
               "--run-root", str(root), "--relay", str(relay), "--port", str(port)]
    if all_workspaces:
        command.append("--all-workspaces")
    options = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
               if os.name == "nt" else {"start_new_session": True})
    with (root / f".research-control-{key}.log").open("ab") as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **options)
    deadline = time.monotonic() + 5
    while not (url := live_url(marker)):
        if process.poll() is not None or time.monotonic() >= deadline:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=3)
            raise ValueError("无法连接本机研究控制台。请查看工作区 .research-loop 下的控制台日志。")
        time.sleep(0.06)
    return url


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        sys.exit(str(error))
