"""Locate the host and state service for source and packaged installs."""

import json
import os
from pathlib import Path
import shutil


def app_home():
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        return local / "Programs/ResearchLoop"
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return data / "research-loop"


def codex_command():
    executable = shutil.which("codex")
    if executable:
        return executable
    home = Path.home()
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
        return str(local / "Programs/OpenAI/Codex/bin/codex.exe")
    return str(home / ".npm-global/bin/codex")


def read_config(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def state_installation():
    home = Path.home()
    cache = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "plugins/cache"
    roots = []
    for name in ("personal", "project-state-workbench"):
        versions = (cache / name / "project-shared-state").glob("*")
        roots.extend(sorted(versions, key=lambda path: (
            tuple(int(part) if part.isdigit() else -1 for part in path.name.split(".")),
            path.name,
        ), reverse=True))
    roots.append(home / ".local/share/project-shared-state")
    for root in roots:
        servers = read_config(root / ".mcp.json").get("mcpServers", {})
        if not isinstance(servers, dict):
            continue
        for entry in servers.values():
            if not isinstance(entry, dict):
                continue
            env = entry.get("env") or {}
            data = env.get("PROJECT_STATE_ROOT") if isinstance(env, dict) else None
            if not isinstance(data, str) or not Path(data).is_absolute() or not Path(data).is_dir():
                continue
            server = root / "server/src/mcp-server.js"
            if not server.is_file():
                args = entry.get("args") or []
                if not isinstance(args, list):
                    continue
                cwd = root / (entry.get("cwd") or ".")
                server = next((cwd / arg for arg in args if isinstance(arg, str)
                               and Path(arg).name == "mcp-server.js"), server)
            if server.is_file():
                return str(server), data, entry.get("command") or "node"

    installed = read_config(app_home() / "installation.json")
    server = installed.get("state_server")
    data = installed.get("state_root")
    if isinstance(server, str) and isinstance(data, str) and Path(server).is_file() and Path(data).is_dir():
        return server, data, installed.get("node") or "node"
    return "", "", "node"
