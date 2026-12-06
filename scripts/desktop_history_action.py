"""Give the Codex desktop project a model-free research history action."""

import json
import os
from pathlib import Path
import shlex
import sys

from handoff import HandoffError


def powershell_command(arguments):
    quoted = ["'" + arg.replace("'", "''") + "'" for arg in arguments]
    return "& " + " ".join(quoted)


def history_environment(workspace):
    script = Path(__file__).with_name("research_loop.py").resolve()
    command = [sys.executable, "-B", str(script), "browse", "--workspace", str(workspace)]
    if os.name == "nt":
        actions = [("win32", powershell_command(command))]
    else:
        actions = [("darwin" if sys.platform == "darwin" else "linux", shlex.join(command))]
        if distro := os.environ.get("WSL_DISTRO_NAME"):
            actions.append(("win32", powershell_command(["wsl.exe", "--distribution", distro, "--exec", *command])))
    lines = ['version = 1', 'name = "研究接力"', '', '[setup]', 'script = ""']
    for platform, command in actions:
        lines.extend(('', '[[actions]]', 'name = "研究历史"', 'icon = "tool"',
                      f'command = {json.dumps(command, ensure_ascii=False)}', f'platform = "{platform}"'))
    return "\n".join(lines) + "\n"


def install_history_action(workspace):
    if not workspace.is_dir():
        raise HandoffError("workspace must be a directory")
    folder = workspace / ".codex" / "environments"
    folder.mkdir(parents=True, exist_ok=True)
    default = folder / "environment.toml"
    custom = folder / "research-loop-history.toml"
    contents = history_environment(workspace)
    for path in (default, custom):
        if path.is_file() and path.read_text(encoding="utf-8") == contents:
            return {"config": str(path), "action": "研究历史", "default": path == default, "status": "unchanged"}
    path = custom if any(folder.glob("*.toml")) else default
    try:
        with path.open("x", encoding="utf-8", newline="\n") as output:
            output.write(contents)
    except FileExistsError as exc:
        if path.is_file() and path.read_text(encoding="utf-8") == contents:
            return {"config": str(path), "action": "研究历史", "default": path == default, "status": "unchanged"}
        raise HandoffError(f"已存在不同内容的环境配置：{path}") from exc
    return {"config": str(path), "action": "研究历史", "default": path == default, "status": "installed"}
