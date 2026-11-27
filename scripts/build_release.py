#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import zipfile

ARTIFACT = "control-freak-release.zip"
METADATA = "control-freak-release.json"
RELEASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
GIT_TREE = re.compile(r"[0-9a-f]{40}")
PACKAGE_FILES = (
    "__init__.py", "app.py", "audio.py", "input.py", "model.py", "preferences.py", "runtime.py",
    "service.py", "stateio.py", "tailscale.py", "text.py", "ui.py", "updates.py", "web.py",
    "assets/fonts/DejaVuSans.ttf", "assets/fonts/DejaVuSans-Bold.ttf", "assets/fonts/LICENSE.txt",
)


def _canonical(value: dict) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def _sources(source: Path) -> list[Path]:
    fixed = [
        "deploy/control_freak", "deploy/control-freak.pygame", "deploy/install_batocera.py",
        "deploy/release-public.pem", "deploy/release-trust.json", "deploy/release-trust.sig",
        "assets/control-freak-image.png", *[f"assets/control-freak-logo-{number}.png" for number in range(1, 7)],
    ]
    package = source / "src/control_freak"
    actual = {
        path.relative_to(package).as_posix()
        for path in package.rglob("*")
        if (path.is_file() or path.is_symlink())
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
    }
    if actual - set(PACKAGE_FILES):
        raise RuntimeError("release source contains an unexpected package file")
    paths = [source / name for name in fixed]
    paths.extend(package / name for name in PACKAGE_FILES)
    if any(path.is_symlink() or not path.is_file() for path in paths):
        raise RuntimeError("release source is incomplete or contains a symlink")
    return paths


def _source_tree(source: Path) -> str:
    result = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD^{tree}"], capture_output=True, text=True, check=False)
    candidate = result.stdout.strip()
    top = subprocess.run(["git", "-C", str(source), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    dirty = subprocess.run(["git", "-C", str(source), "status", "--porcelain", "--untracked-files=all"], capture_output=True, text=True, check=False)
    index_tree = subprocess.run(["git", "-C", str(source), "write-tree"], capture_output=True, text=True, check=False)
    submodules = subprocess.run(["git", "-C", str(source), "submodule", "status", "--recursive"], capture_output=True, text=True, check=False)
    if (
        result.returncode
        or not GIT_TREE.fullmatch(candidate)
        or top.returncode
        or Path(top.stdout.strip()).resolve() != source
        or dirty.returncode
        or dirty.stdout
        or index_tree.returncode
        or index_tree.stdout.strip() != candidate
        or submodules.returncode
        or submodules.stdout
    ):
        raise RuntimeError("release source must be the clean final Git tree without submodules")
    return candidate


def _tree_blob(source: Path, tree: str, relative: str) -> bytes:
    result = subprocess.run(["git", "-C", str(source), "show", f"{tree}:{relative}"], capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError("release input is not present in the resolved Git tree")
    return result.stdout


def _tailscale_provenance(data: bytes) -> dict:
    module = ast.parse(data.decode("utf-8"))
    constants: dict[str, object] = {}
    for node in module.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id in {"PINNED_VERSION", "PINNED_SHA256"}:
            constants[node.targets[0].id] = ast.literal_eval(node.value)
    version, archives = constants.get("PINNED_VERSION"), constants.get("PINNED_SHA256")
    if not isinstance(version, str) or not RELEASE_ID.fullmatch(version) or not isinstance(archives, dict) or set(archives) != {"amd64", "arm64", "arm"} or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in archives.values()):
        raise RuntimeError("invalid pinned Tailscale provenance policy")
    return {"policy": "signed-source-pinned-version-and-architecture-sha256", "version": version, "archives": archives}


def build_release(source: Path, output: Path, release_id: str, channel: str, batocera: list[str], sequence: int, notes: str) -> tuple[Path, Path]:
    if not RELEASE_ID.fullmatch(release_id) or channel not in {"stable", "nightly"} or not batocera or len(batocera) != len(set(batocera)) or set(batocera) - {"43", "44"} or type(sequence) is not int or sequence < 1 or len(notes.encode()) > 16384:
        raise ValueError("invalid release metadata")
    source = source.resolve()
    paths = _sources(source)
    source_tree = _source_tree(source)
    snapshot: dict[str, bytes] = {}
    for path in paths:
        relative = path.relative_to(source).as_posix()
        snapshot[relative] = _tree_blob(source, source_tree, relative)
    if _source_tree(source) != source_tree:
        raise RuntimeError("release source changed while snapshotting")
    tailscale = _tailscale_provenance(snapshot["src/control_freak/tailscale.py"])
    trust = snapshot["deploy/release-trust.json"]
    output = output.absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.is_symlink() or output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise RuntimeError("release output must be absent or empty")
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}-", dir=output.parent))
    artifact = staging / ARTIFACT
    files = []
    try:
        with zipfile.ZipFile(artifact, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for relative, data in snapshot.items():
                name = f"control-freak-release/{relative}"
                mode = 0o755 if relative == "deploy/control_freak" else 0o444 if relative in {"deploy/release-trust.json", "deploy/release-trust.sig"} else 0o644
                info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (0o100000 | mode) << 16
                info.create_system = 3
                archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
                files.append({"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "mode": mode})
        artifact_data = artifact.read_bytes()
        inputs_sha256 = hashlib.sha256(_canonical({"files": files})).hexdigest()
        value = {
            "version": 2,
            "release_id": release_id,
            "channel": channel,
            "sequence": sequence,
            "artifact": {"filename": ARTIFACT, "size": len(artifact_data), "sha256": hashlib.sha256(artifact_data).hexdigest()},
            "compatibility": {"python": ">=3.12,<3.15", "batocera": batocera},
            "notes": notes,
            "runtime": {
                "trust_sha256": hashlib.sha256(trust).hexdigest(),
                "source_tree": source_tree,
                "inputs_sha256": inputs_sha256,
                "tailscale": tailscale,
            },
            "files": files,
        }
        metadata = staging / METADATA
        metadata.write_bytes(_canonical(value))
        for path in (artifact, metadata):
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        staging_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(staging_fd)
        finally:
            os.close(staging_fd)
        if output.exists():
            output.rmdir()
        os.rename(staging, output)
        parent_fd = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        return output / ARTIFACT, output / METADATA
    except BaseException:
        if staging.exists():
            shutil.rmtree(staging)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="Build deterministic signed-update inputs")
    parser.add_argument("--source", type=Path, default=Path("."))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--channel", choices=("stable", "nightly"), required=True)
    parser.add_argument("--batocera", nargs="+", required=True)
    parser.add_argument("--sequence", type=int, required=True)
    parser.add_argument("--notes-file", type=Path, required=True)
    args = parser.parse_args()
    artifact, metadata = build_release(args.source, args.output, args.release_id, args.channel, args.batocera, args.sequence, args.notes_file.read_text())
    print(artifact)
    print(metadata)


if __name__ == "__main__":
    main()
