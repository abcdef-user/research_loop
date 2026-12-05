"""Build the research_loop release from checked source and runtime inputs."""

import argparse
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PYTHON_SHA = "90905e64a840557d8c1bc4f5b74db3d7ee85e3ffb217611cac1c7813acea4159"
NODE_SHA = "ac51903c4c111815d52280b1fdcc8da067cbb37e2fe1a765097b85c3292c8582"
CROSS_SPAWN = {
    "version": "7.1.2",
    "resolved": "https://registry.npmjs.org/cross-spawn/-/cross-spawn-7.1.2.tgz",
    "integrity": "sha512-8BPK2r+sKWC8sDinRwLwrFMq2lXTBBwzYYEB9LiCznfMurOi4FOvQflq3XOLGG+HPdMSVpe+k/s96+AtDEOgPg==",
}


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def copy_plugin(source, target):
    for name in ("plugin.json", ".codex-plugin/plugin.json", "mcp.json", "LICENSE", "README.md", "DESIGN.md",
                 "installer/README.md"):
        copy(source / name, target / name)
    for folder, pattern in (("scripts", "*.py"), ("scripts", "*.json"), ("skills", "*/SKILL.md"), ("dsh", "*.mjs")):
        for path in sorted((source / folder).glob(pattern)):
            copy(path, target / path.relative_to(source))


def state_service(source, target, scratch):
    for name in ("package.json", "package-lock.json", "core/package.json", "server/package.json",
                 "workbench/package.json", "dsh/package.json"):
        copy(source / name, scratch / name)
    lock_path = scratch / "package-lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    if lock["version"] != "0.1.1" or lock["packages"]["server"]["version"] != "0.5.1":
        raise RuntimeError("The input must be the Project State Workbench v0.1.1 source release.")
    lock["packages"]["node_modules/cross-spawn"].update(CROSS_SPAWN)
    write_json(lock_path, lock)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    subprocess.run([npm, "ci", "--workspace=server", "--omit=dev", "--ignore-scripts",
                    "--no-audit", "--no-fund"], cwd=scratch, check=True)

    for name in ("core", "server/src"):
        shutil.copytree(source / name, target / name, ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
    for name in ("server/package.json", "LICENSE", "THIRD_PARTY_NOTICES.md"):
        copy(source / name, target / name)
    notices = target / "THIRD_PARTY_NOTICES.md"
    notices.write_text(notices.read_text(encoding="utf-8").replace("7.0.6", "7.1.2"), encoding="utf-8")
    for workspace in (Path("."), Path("server")):
        vendor = scratch / workspace / "node_modules"
        if not vendor.exists():
            continue
        for location, dirs, names in vendor.walk():
            dirs[:] = [name for name in dirs if name != ".bin"
                       and not (location / name).is_junction() and not (location / name).is_symlink()]
            for name in names:
                file = location / name
                if file.is_file() and not file.is_symlink() and name != ".package-lock.json":
                    copy(file, target / workspace / "node_modules" / file.relative_to(vendor))


def archive(payload, output, prefix=""):
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for file in sorted(payload.rglob("*")):
            if file.is_file():
                bundle.write(file, prefix + file.relative_to(payload).as_posix())


def stamp(payload, version):
    files = {path.relative_to(payload).as_posix(): digest(path)
             for path in sorted(payload.rglob("*")) if path.is_file() and path.name != "release.json"}
    identifier = sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    write_json(payload / "release.json", {"version": version, "payload": identifier})


def build(args):
    version = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))["version"]
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="research-loop-build-") as directory:
        scratch = Path(directory)
        payload = scratch / "payload"
        copy_plugin(ROOT, payload / "plugin")
        copy(ROOT / "installer/install.py", payload / "install.py")
        copy(ROOT / "installer/README.md", payload / "installer/README.md")
        copy(ROOT / "README.md", payload / "README.md")
        copy(ROOT / "DESIGN.md", payload / "DESIGN.md")
        copy(ROOT / "LICENSE", payload / "LICENSE")
        write_json(payload / ".agents/plugins/marketplace.json", {
            "name": "research-loop", "interface": {"displayName": "research_loop"},
            "plugins": [{
                "name": "research-loop",
                "source": {"source": "local", "path": "./plugin"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": "Productivity",
            }],
        })
        state_service(args.shared_state, payload / "shared-state", scratch / "npm")
        stamp(payload, version)
        portable = args.output / f"research-loop-v{version}-portable.zip"
        archive(payload, portable, f"research-loop-v{version}/")
        outputs = [portable]

        if args.python_zip:
            if digest(args.python_zip) != PYTHON_SHA or digest(args.node) != NODE_SHA:
                raise RuntimeError("The Python or Node.js runtime does not match the pinned SHA-256.")
            python_dir = payload / "plugin/runtime/python"
            with zipfile.ZipFile(args.python_zip) as bundle:
                bundle.extractall(python_dir)
            (python_dir / "python314._pth").write_text(
                "python314.zip\n.\n../../scripts\n", encoding="utf-8")
            copy(args.node, payload / "runtime/node/node.exe")
            copy(args.node_license, payload / "runtime/node/LICENSE")
            stamp(payload, version)
            executable = args.output / f"research-loop-Setup-v{version}-windows-x64.exe"
            embedded = scratch / "payload.zip"
            archive(payload, embedded)
            compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
            subprocess.run([compiler, "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/codepage:65001",
                            "/reference:System.Windows.Forms.dll", "/reference:System.IO.Compression.dll",
                            "/reference:System.IO.Compression.FileSystem.dll", f"/resource:{embedded},payload.zip",
                            f"/out:{executable}", ROOT / "installer/Setup.cs"], check=True)
            outputs.append(executable)

        for output in outputs:
            checksum = output.with_suffix(output.suffix + ".sha256")
            checksum.write_text(f"{digest(output)}  {output.name}\n", encoding="utf-8")
            print(output, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shared-state", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--python-zip", type=Path)
    parser.add_argument("--node", type=Path)
    parser.add_argument("--node-license", type=Path)
    options = parser.parse_args()
    if options.python_zip and (os.name != "nt" or not options.node or not options.node_license):
        parser.error("Windows builds require --python-zip, --node and --node-license on Windows.")
    build(options)
