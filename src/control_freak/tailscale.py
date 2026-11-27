from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen

from .stateio import locked


SYSTEM_CLI = Path("/usr/bin/tailscale")
MANAGED_ROOT = Path("/userdata/system/control-freak/tailscale")
MANAGED_CLI = MANAGED_ROOT / "tailscale"
MANAGED_DAEMON = MANAGED_ROOT / "tailscaled"
SERVICE = Path("/userdata/system/services/control_freak_tailscale")
PACKAGE_ROOT = "https://pkgs.tailscale.com/stable/"
PINNED_VERSION = "1.104.7"
PINNED_SHA256 = {
    "amd64": "e56693ff74a64f2591b7e819c280635a100aae1ddfb0ef058fcd052b7cd8d16c",
    "arm64": "6bed2720310b328b861f943d7b4016c5358a9bad60575eb51e8143b790684841c",
    "arm": "753fef45d497491081db37552b7a2a42c7932292743bf6936cb1a42b6bceb0",
}
MAX_ARCHIVE = 80 * 1024 * 1024
NAME = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,61}[a-zA-Z0-9])?")
TAG = re.compile(r"tag:[a-zA-Z0-9][a-zA-Z0-9-]{0,62}")


SERVICE_TEXT = """#!/bin/sh
DAEMON=/userdata/system/control-freak/tailscale/tailscaled
STATE=/userdata/system/control-freak/tailscale/state
PID=/var/run/control-freak-tailscaled.pid
case "$1" in
start) mkdir -p "$STATE" /var/run/tailscale; start-stop-daemon -S -q -b -m -p "$PID" -x "$DAEMON" -- --state="$STATE/tailscaled.state" --socket=/var/run/tailscale/tailscaled.sock ;;
stop) start-stop-daemon -K -q -p "$PID" -x "$DAEMON" --remove-pidfile ;;
restart) "$0" stop; "$0" start ;;
status) start-stop-daemon -K -t -q -p "$PID" -x "$DAEMON" ;;
*) exit 2 ;;
esac
"""


def _open_trusted_directory(path: Path) -> int:
    absolute = path.absolute()
    directory_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
            info = os.fstat(child)
            allowed_sticky = bool(info.st_mode & stat.S_ISVTX and info.st_uid == 0)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022 and not allowed_sticky:
                os.close(child)
                raise PermissionError("Unsafe Tailscale executable parent")
            os.close(directory_fd)
            directory_fd = child
        return directory_fd
    except BaseException:
        os.close(directory_fd)
        raise


def _open_trusted_executable(path: Path) -> tuple[int, os.stat_result]:
    """Open an executable without following path-component symlinks."""
    directory_fd = _open_trusted_directory(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022 or not info.st_mode & 0o111:
        os.close(fd)
        raise PermissionError("Unsafe Tailscale executable")
    return fd, info


def _trusted_candidates() -> tuple[Path, ...]:
    return SYSTEM_CLI, MANAGED_CLI, Path("/userdata/tailscale/tailscale")


def cli_path() -> Path | None:
    for path in _trusted_candidates():
        try:
            fd, _info = _open_trusted_executable(path)
        except (OSError, PermissionError):
            continue
        os.close(fd)
        return path
    return None


def _run_cli(arguments: list[str], *, run=subprocess.run, **kwargs):
    for path in _trusted_candidates():
        try:
            fd, before = _open_trusted_executable(path)
        except (OSError, PermissionError):
            continue
        try:
            current = os.fstat(fd)
            if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
                raise RuntimeError("Tailscale executable changed before execution")
            return run([f"/proc/self/fd/{fd}", *arguments], pass_fds=(fd,), **kwargs)
        finally:
            os.close(fd)
    raise RuntimeError("Tailscale is not safely installed")


def status(*, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    cli = cli_path()
    base: dict[str, str | bool | list[str]] = {"installed": cli is not None, "state": "Not installed", "ip": "", "name": "", "tags": [], "login_url": ""}
    if cli is None:
        return base
    try:
        result = _run_cli(["status", "--json"], run=run, capture_output=True, text=True, timeout=4, check=False)
        value = json.loads(result.stdout) if result.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    backend = value.get("BackendState")
    self_node = value.get("Self") if isinstance(value.get("Self"), dict) else {}
    addresses = self_node.get("TailscaleIPs") if isinstance(self_node.get("TailscaleIPs"), list) else []
    tags = self_node.get("Tags") if isinstance(self_node.get("Tags"), list) else []
    return {
        **base,
        "state": backend if isinstance(backend, str) and backend else "Stopped",
        "ip": next((item for item in addresses if isinstance(item, str) and ":" not in item), ""),
        "name": self_node.get("HostName", "") if isinstance(self_node.get("HostName"), str) else "",
        "tags": [item for item in tags if isinstance(item, str)],
        "login_url": value.get("AuthURL", "") if isinstance(value.get("AuthURL"), str) else "",
    }


def validate_setup(device_name: str, tags: str = "") -> list[str]:
    if not NAME.fullmatch(device_name):
        raise ValueError("Device name must contain only letters, numbers, dots, and hyphens")
    selected_tags = [item.strip() for item in tags.split(",") if item.strip()]
    if len(selected_tags) > 10 or any(not TAG.fullmatch(item) for item in selected_tags):
        raise ValueError("Tags must be comma-separated tag:name values")
    return selected_tags


def setup(device_name: str, tags: str = "", *, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    if cli_path() is None:
        raise RuntimeError("Tailscale is not installed")
    selected_tags = validate_setup(device_name, tags)
    command = ["up", f"--hostname={device_name}"]
    if selected_tags:
        command.append(f"--advertise-tags={','.join(selected_tags)}")
    result = _run_cli(command, run=run, capture_output=True, text=True, timeout=30, check=False)
    output = (result.stdout + "\n" + result.stderr).strip()
    login = next((word for word in output.split() if word.startswith("https://login.tailscale.com/")), "")
    if result.returncode and not login:
        raise RuntimeError("Tailscale setup failed")
    return {**status(run=run), "login_url": login}


def _architecture() -> str:
    machine = platform.machine().lower()
    mapping = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64", "armv7l": "arm", "armv6l": "arm"}
    try:
        return mapping[machine]
    except KeyError as exc:
        raise RuntimeError(f"Unsupported Tailscale architecture: {machine}") from exc


def _download(url: str, limit: int) -> bytes:
    with urlopen(url, timeout=30) as response:
        if response.geturl() != url or response.status != 200:
            raise RuntimeError("Unexpected Tailscale download redirect")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError("Tailscale download is too large")
    return data


def _install_service(*, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    service_fd = _open_trusted_directory(SERVICE.parent)
    try:
        try:
            fd = os.open(SERVICE.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=service_fd)
            info = os.fstat(fd)
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                existing = handle.read()
        except FileNotFoundError:
            fd = os.open(SERVICE.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755, dir_fd=service_fd)
            try:
                os.write(fd, SERVICE_TEXT.encode())
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(service_fd)
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022 or existing != SERVICE_TEXT:
                raise RuntimeError("Refusing to replace an existing Tailscale service")
    finally:
        os.close(service_fd)
    for action in ("enable", "start"):
        result = run(["/usr/bin/batocera-services", action, "control_freak_tailscale"], check=False)
        if result.returncode:
            raise RuntimeError(f"Could not {action} managed Tailscale service")
    return status(run=run)


def install(*, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    with locked(MANAGED_ROOT.with_name("tailscale-install.json"), lock_name="tailscale-install.lock"):
        return _install_serialized(run=run)


def _install_serialized(*, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    if any(cli_path() == path for path in (SYSTEM_CLI, Path("/userdata/tailscale/tailscale"))):
        return status(run=run)
    if MANAGED_CLI.exists() or MANAGED_DAEMON.exists():
        try:
            cli_fd, _ = _open_trusted_executable(MANAGED_CLI)
            daemon_fd, _ = _open_trusted_executable(MANAGED_DAEMON)
            os.close(cli_fd)
            os.close(daemon_fd)
        except OSError as exc:
            raise RuntimeError("Refusing an incomplete managed Tailscale installation") from exc
        return _install_service(run=run)
    if MANAGED_ROOT.exists() or MANAGED_ROOT.is_symlink():
        raise RuntimeError("Refusing an incomplete managed Tailscale installation")
    architecture = _architecture()
    filename = f"tailscale_{PINNED_VERSION}_{architecture}.tgz"
    archive = _download(PACKAGE_ROOT + filename, MAX_ARCHIVE)
    expected = PINNED_SHA256[architecture]
    if not hashlib.sha256(archive).hexdigest() == expected:
        raise RuntimeError("Tailscale archive checksum did not match")
    parent_fd = _open_trusted_directory(MANAGED_ROOT.parent)
    os.close(parent_fd)
    with tempfile.TemporaryDirectory(prefix=".tailscale-install-", dir=MANAGED_ROOT.parent) as temporary:
        staging = Path(temporary)
        archive_path = staging / filename
        archive_path.write_bytes(archive)
        with tarfile.open(archive_path, "r:gz") as bundle:
            members = [member for member in bundle.getmembers() if Path(member.name).name in {"tailscale", "tailscaled"}]
            if {Path(member.name).name for member in members} != {"tailscale", "tailscaled"} or len(members) != 2 or any(not member.isfile() or member.size > MAX_ARCHIVE for member in members):
                raise RuntimeError("Invalid Tailscale archive layout")
            for member in members:
                source = bundle.extractfile(member)
                if source is None:
                    raise RuntimeError("Invalid Tailscale archive")
                target = staging / Path(member.name).name
                target.write_bytes(source.read(MAX_ARCHIVE + 1))
                target.chmod(0o755)
        destination = staging / "payload"
        destination.mkdir(mode=0o755)
        destination.chmod(0o755)
        for name in ("tailscale", "tailscaled"):
            os.replace(staging / name, destination / name)
        (destination / "state").mkdir(mode=0o700)
        os.replace(destination, MANAGED_ROOT)
    return _install_service(run=run)
