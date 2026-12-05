#!/usr/bin/env python3
"""Install an extracted research_loop release for the current user."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent / "plugin/scripts"))
from runtime_paths import app_home, codex_command


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def checked(command):
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "安装命令执行失败。")
    return result.stdout.strip()


def install(source, dsh_only=False):
    home = app_home()
    manifest = json.loads((source / "release.json").read_text(encoding="utf-8"))
    version = manifest["version"]
    payload = manifest["payload"]
    if not all(part.isascii() and part.replace(".", "").isalnum() for part in (version, payload)):
        raise RuntimeError("无效的安装包版本。")

    bundled = (source / "plugin/runtime/python/python.exe").is_file()
    node = source / "runtime/node/node.exe" if bundled else shutil.which("node")
    if not node:
        raise RuntimeError("请先安装 Node.js 24.2 或更新版本。")
    if tuple(map(int, checked([node, "-p", "process.versions.node"]).split("."))) < (24, 2, 0):
        raise RuntimeError("请先升级到 Node.js 24.2 或更新版本。")
    codex = codex_command()
    if not dsh_only and not Path(codex).is_file():
        raise RuntimeError("请先安装 Codex，然后重新运行安装包。")

    versions = home / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    target = versions / f"{version}-{payload}"
    if not target.is_dir():
        with tempfile.TemporaryDirectory(prefix=".setup-", dir=versions) as directory:
            stage = Path(directory) / "payload"
            shutil.copytree(source, stage)
            config_path = stage / "plugin/mcp.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            server = config["mcpServers"]["research_loop_models"]
            server["command"] = "./runtime/python/python.exe" if bundled else Path(sys.executable).name
            server["args"] = ["-E", "-X", "utf8", "-B", "./scripts/model_picker.py"]
            write_json(config_path, config)
            try:
                stage.rename(target)
            except OSError:
                if not (target / "release.json").is_file():
                    raise
    data = home / "data/workspaces"
    data.mkdir(parents=True, exist_ok=True)
    if not dsh_only:
        checked([codex, "plugin", "marketplace", "add", str(target)])
        checked([codex, "plugin", "add", "research-loop@research-loop"])
    receipt = {
        "version": version,
        "python": str(target / "plugin/runtime/python/python.exe" if bundled else Path(sys.executable)),
        "node": str(target / "runtime/node/node.exe" if bundled else Path(node).absolute()),
        "state_server": str(target / "shared-state/server/src/mcp-server.js"),
        "state_root": str(data),
        "plugin": str(target / "plugin"),
    }
    write_json(home / "installation.json", receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsh-only", action="store_true", help="Install files without registering in Codex.")
    args = parser.parse_args()
    try:
        result = install(Path(__file__).resolve().parent, args.dsh_only)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
