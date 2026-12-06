"""Discover research runs from the same workspace registry as Project Workbench."""

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import sys
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from history import RUN_ID, run_header
from runtime_paths import read_config, state_installation


def entry_key(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()[:24]


@dataclass(frozen=True)
class Location:
    workspace: str
    distribution: str = ""

    @classmethod
    def parse(cls, value, distribution=""):
        if not isinstance(value, str):
            return None
        if os.name == "nt":
            windows = PureWindowsPath(value)
            if windows.drive.lower().startswith(("\\\\wsl.localhost\\", "\\\\wsl$\\")):
                return cls(PurePosixPath("/", *windows.parts[1:]).as_posix(), windows.drive.split("\\")[-1])
            if distribution and PurePosixPath(value).is_absolute():
                return cls(PurePosixPath(value).as_posix(), distribution)
        if Path(value).is_absolute():
            return cls(str(Path(value)))
        return None

    @property
    def key(self):
        workspace = self.workspace if self.distribution else os.path.normcase(self.workspace)
        return entry_key(self.distribution.casefold(), workspace)

    @property
    def path(self):
        if self.distribution:
            root = Path(f"\\\\wsl.localhost\\{self.distribution}\\")
            return root.joinpath(*PurePosixPath(self.workspace).parts[1:])
        return Path(self.workspace)

    def host_path(self, path):
        relative = path.relative_to(self.path).parts
        if self.distribution:
            return str(PurePosixPath(self.workspace, *relative))
        return str(path)

    @property
    def source(self):
        if self.distribution:
            return f"WSL · {self.distribution}"
        distro = os.environ.get("WSL_DISTRO_NAME")
        return "Windows" if os.name == "nt" else (f"WSL · {distro}" if distro else "Linux")


def workbench_registries(state_root):
    roots = [(state_root, "")] if state_root else []
    directories = []
    if state_root:
        config = read_config(state_root.parent.parent / "workbench/workbench.json")
        directories.append(Path(config.get("dataDirectory") or state_root.parent / "workbench"))
        for source in config.get("wslSources", []):
            root, distro = source.get("storageRoot"), source.get("distribution")
            if source.get("enabled", True) and isinstance(root, str) and isinstance(distro, str):
                if location := Location.parse(root, distro):
                    roots.append((location.path, distro))
    if os.name == "nt":
        directories.append(Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "ProjectWorkbench")
    for directory in dict.fromkeys(directories):
        yield from ((row.get("workspaceRoot"), "") for row in read_config(directory / "projects.json").get("projects", []))
    for root, distro in roots:
        for metadata in root.glob("*/workspace.json"):
            yield read_config(metadata).get("rootPath"), distro


def published_runs(location):
    root = location.path / ".research-loop"
    if root.is_symlink():
        return
    for folder, directories, _ in os.walk(root, followlinks=False):
        for name in list(directories):
            if not RUN_ID.fullmatch(name):
                continue
            directories.remove(name)
            path = Path(folder) / name
            if path.is_symlink():
                continue
            checkpoint = path / "state.json"
            state = read_config(checkpoint)
            if state.get("id") != name or state.get("version") != 1:
                continue
            try:
                config = state["config"]
                owner = Location.parse(config.get("workspace"), location.distribution)
                if not owner or owner.key != location.key:
                    continue
                yield {**run_header(path, state), "backend": config.get("backend", "codex"),
                       "updated": checkpoint.stat().st_mtime, "run": location.host_path(path)}
            except (OSError, ValueError, KeyError, TypeError):
                continue


class AllWorkspaces:
    def __init__(self, workspace, control):
        self.current = Location(str(workspace))
        self.control = control
        self.lock = Lock()
        self.targets = {}
        self.cached = None
        self.expires = 0

    def catalogue(self):
        with self.lock:
            if monotonic() < self.expires:
                return self.cached
            _, root, _ = state_installation()
            locations = {self.current.key: self.current}
            for value, distro in workbench_registries(Path(root) if root else None):
                if location := Location.parse(value, distro):
                    locations.setdefault(location.key, location)
            runs, workspaces, missing, targets = [], [], [], {}
            for key, location in locations.items():
                if not location.path.is_dir():
                    if location.distribution:
                        missing.append({"source": location.source, "path": location.workspace})
                    continue
                name = location.path.name
                summary = {"key": key, "name": name, "path": location.workspace, "source": location.source}
                targets[key] = (location, None)
                found = list(published_runs(location))
                workspaces.append({**summary, "open": f"/open/{key}", "count": len(found)})
                for run in found:
                    run_key = entry_key(key, run["run"])
                    targets[run_key] = (location, run["run"])
                    runs.append({**run, "workspace": summary, "open": f"/open/{run_key}"})
            self.targets = targets
            self.cached = {"scope": "all", "name": "研究总览", "current": f"/open/{self.current.key}",
                           "runs": sorted(runs, key=lambda item: item["updated"], reverse=True),
                           "workspaces": sorted(workspaces, key=lambda item: (-item["count"], item["name"].casefold())),
                           "unavailable": missing}
            self.expires = monotonic() + 6
            return self.cached

    def open(self, key):
        self.catalogue()
        if key not in self.targets:
            raise FileNotFoundError("找不到该工作区或研究任务。")
        location, run = self.targets[key]
        options = {"capture_output": True, "encoding": "utf-8", "errors": "replace", "timeout": 15,
                   "creationflags": subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0}
        if location.distribution:
            prefix = ["wsl.exe", "-d", location.distribution, "--exec"]
            converted = subprocess.run([*prefix, "wslpath", "-a", "-u", str(self.control)], **options)
            if converted.returncode or not converted.stdout.strip().startswith("/"):
                raise ValueError(f"无法从 {location.source} 打开控制台程序。")
            command = [*prefix, "python3", "-B", converted.stdout.strip()]
        else:
            command = [sys.executable, "-B", str(self.control)]
        command.extend(["open", "--workspace", location.workspace])
        if run:
            command.extend(["--run", run])
        process = subprocess.run(command, **options)
        if process.returncode:
            raise ValueError(process.stderr.strip() or f"无法打开 {location.source} 的研究控制台。")
        url = process.stdout.strip()
        if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/(?:#run/[0-9a-f]{32})?", url):
            raise ValueError("工作区返回了无效的本机控制台地址。")
        if not 1 <= (urlsplit(url).port or 0) <= 65535:
            raise ValueError("工作区返回了无效的本机端口。")
        return url
