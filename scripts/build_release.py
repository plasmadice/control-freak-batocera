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
import stat
import subprocess
import tomllib
import zipfile

ARTIFACT = "control-freak-release.zip"
METADATA = "control-freak-release.json"
RELEASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
GIT_TREE = re.compile(r"[0-9a-f]{40}")
PACKAGE_FILES = (
    "__init__.py", "app.py", "audio.py", "input.py", "model.py", "music.py", "preferences.py", "runtime.py",
    "service.py", "stateio.py", "tailscale.py", "text.py", "ui.py", "updates.py", "web.py",
    "assets/fonts/DejaVuSans.ttf", "assets/fonts/DejaVuSans-Bold.ttf", "assets/fonts/LICENSE.txt",
)
MAX_STAGED_RELEASE = 512 * 1024 * 1024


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


def _release_version(project_data: bytes, runtime_data: bytes) -> str:
    try:
        project = tomllib.loads(project_data.decode("utf-8"))
        project_version = project["project"]["version"]
        module = ast.parse(runtime_data.decode("utf-8"))
        runtime_versions = [
            ast.literal_eval(node.value)
            for node in module.body
            if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "__version__"
        ]
    except (KeyError, TypeError, UnicodeDecodeError, ValueError, SyntaxError) as exc:
        raise RuntimeError("invalid project/runtime release version") from exc
    if (
        not isinstance(project_version, str)
        or not RELEASE_ID.fullmatch(project_version)
        or runtime_versions != [project_version]
    ):
        raise RuntimeError("project and runtime release versions do not agree")
    return project_version


def _directory_identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _validate_release_directory(info: os.stat_result) -> None:
    sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022 and not sticky_root:
        raise RuntimeError("unsafe release output parent")


def _open_output_parent(path: Path, *, create: bool = True) -> tuple[int, tuple[int, int]]:
    absolute = path.absolute()
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in absolute.parts[1:]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise RuntimeError("release output parent changed during build")
                os.mkdir(part, 0o700, dir_fd=descriptor)
                os.fsync(descriptor)
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            except OSError as exc:
                raise RuntimeError("unsafe release output parent") from exc
            try:
                _validate_release_directory(os.fstat(child))
            except BaseException:
                os.close(child)
                raise
            os.close(descriptor)
            descriptor = child
        info = os.fstat(descriptor)
        _validate_release_directory(info)
        return descriptor, _directory_identity(info)
    except BaseException:
        os.close(descriptor)
        raise


def _validate_parent_identity(parent_fd: int, path: Path, expected: tuple[int, int]) -> None:
    current = os.fstat(parent_fd)
    try:
        live_fd, live_identity = _open_output_parent(path, create=False)
    except (OSError, RuntimeError) as exc:
        raise RuntimeError("release output parent changed during build") from exc
    os.close(live_fd)
    _validate_release_directory(current)
    if _directory_identity(current) != expected or live_identity != expected:
        raise RuntimeError("release output parent changed during build")


def _create_staging(parent_fd: int, output_name: str) -> tuple[str, int, tuple[int, int]]:
    for _attempt in range(16):
        name = f".{output_name}-{os.urandom(12).hex()}"
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            continue
        try:
            os.fsync(parent_fd)
            descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            info = os.fstat(descriptor)
            if info.st_uid != os.geteuid() or info.st_mode & 0o777 != 0o700:
                os.close(descriptor)
                raise RuntimeError("unsafe release staging directory")
            return name, descriptor, _directory_identity(info)
        except BaseException:
            os.rmdir(name, dir_fd=parent_fd)
            os.fsync(parent_fd)
            raise
    raise RuntimeError("could not allocate release staging directory")


def _write_staged_file(staging_fd: int, name: str, data: bytes) -> None:
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=staging_fd)
    try:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short release staging write")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read_staged_file(staging_fd: int, name: str) -> bytes:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=staging_fd)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > MAX_STAGED_RELEASE:
            raise RuntimeError("unsafe staged release file")
        data = bytearray()
        while len(data) <= MAX_STAGED_RELEASE:
            chunk = os.read(descriptor, min(1024 * 1024, MAX_STAGED_RELEASE + 1 - len(data)))
            if not chunk:
                return bytes(data)
            data.extend(chunk)
        raise RuntimeError("staged release is too large")
    finally:
        os.close(descriptor)


def _cleanup_staging(parent_fd: int, name: str, expected: tuple[int, int]) -> None:
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    try:
        info = os.fstat(descriptor)
        if _directory_identity(info) != expected or info.st_uid != os.geteuid() or info.st_mode & 0o777 != 0o700:
            raise RuntimeError("release staging directory changed during cleanup")
        entries = os.listdir(descriptor)
        if set(entries) - {ARTIFACT, METADATA}:
            raise RuntimeError("unexpected release staging entry")
        total = 0
        for entry in entries:
            child = os.stat(entry, dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISREG(child.st_mode) or child.st_uid != os.geteuid():
                raise RuntimeError("unsafe release staging entry")
            total += child.st_size
        if total > 2 * MAX_STAGED_RELEASE:
            raise RuntimeError("release staging directory is too large")
    finally:
        os.close(descriptor)
    shutil.rmtree(Path(name), dir_fd=parent_fd)
    os.fsync(parent_fd)


def _fsync_published_parent(parent_fd: int) -> None:
    os.fsync(parent_fd)


def _empty_output_identity(parent_fd: int, name: str) -> tuple[int, int] | None:
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError("release output must be absent or empty") from exc
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or os.listdir(descriptor):
            raise RuntimeError("release output must be absent or empty")
        return _directory_identity(info)
    finally:
        os.close(descriptor)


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
    project_data = _tree_blob(source, source_tree, "pyproject.toml")
    if _source_tree(source) != source_tree:
        raise RuntimeError("release source changed while snapshotting")
    if release_id != _release_version(project_data, snapshot["src/control_freak/__init__.py"]):
        raise ValueError("release_id must match the project and runtime version")
    tailscale = _tailscale_provenance(snapshot["src/control_freak/tailscale.py"])
    trust = snapshot["deploy/release-trust.json"]
    output = output.absolute()
    parent_fd, parent_identity = _open_output_parent(output.parent)
    staging_name = ""
    staging_fd = -1
    staging_identity = (-1, -1)
    published = False
    files = []
    try:
        _validate_parent_identity(parent_fd, output.parent, parent_identity)
        output_identity = _empty_output_identity(parent_fd, output.name)
        staging_name, staging_fd, staging_identity = _create_staging(parent_fd, output.name)
        artifact_fd = os.open(ARTIFACT, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=staging_fd)
        with os.fdopen(artifact_fd, "w+b") as artifact_handle:
            with zipfile.ZipFile(artifact_handle, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
                for relative, data in snapshot.items():
                    name = f"control-freak-release/{relative}"
                    mode = 0o755 if relative == "deploy/control_freak" else 0o444 if relative in {"deploy/release-trust.json", "deploy/release-trust.sig"} else 0o644
                    info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = (0o100000 | mode) << 16
                    info.create_system = 3
                    archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
                    files.append({"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "mode": mode})
            artifact_handle.flush()
            os.fsync(artifact_handle.fileno())
        artifact_data = _read_staged_file(staging_fd, ARTIFACT)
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
        _write_staged_file(staging_fd, METADATA, _canonical(value))
        os.fsync(staging_fd)
        _validate_parent_identity(parent_fd, output.parent, parent_identity)
        if output_identity is not None:
            if _empty_output_identity(parent_fd, output.name) != output_identity:
                raise RuntimeError("release output changed during build")
            os.rmdir(output.name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        os.close(staging_fd)
        staging_fd = -1
        os.rename(staging_name, output.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        published = True
        _fsync_published_parent(parent_fd)
        return output / ARTIFACT, output / METADATA
    except BaseException:
        if not published and staging_name:
            if staging_fd >= 0:
                os.close(staging_fd)
                staging_fd = -1
            _cleanup_staging(parent_fd, staging_name, staging_identity)
        raise
    finally:
        if staging_fd >= 0:
            os.close(staging_fd)
        os.close(parent_fd)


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
