from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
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
INDEX = "https://pkgs.tailscale.com/stable/"
MAX_ARCHIVE = 80 * 1024 * 1024
NAME = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,61}[a-zA-Z0-9])?")
TAG = re.compile(r"tag:[a-zA-Z0-9][a-zA-Z0-9-]{0,62}")


SERVICE_TEXT = """#!/bin/sh
DAEMON=/userdata/system/control-freak/tailscale/tailscaled
STATE=/userdata/system/control-freak/tailscale/state
PID=/var/run/control-freak-tailscaled.pid
case "$1" in
start) mkdir -p "$STATE" /var/run/tailscale; start-stop-daemon -S -q -b -m -p "$PID" -x "$DAEMON" -- --state="$STATE/tailscaled.state" --socket=/var/run/tailscale/tailscaled.sock ;;
stop) start-stop-daemon -K -q -p "$PID" --remove-pidfile ;;
restart) "$0" stop; "$0" start ;;
status) test -s "$PID" && kill -0 "$(cat "$PID")" ;;
*) exit 2 ;;
esac
"""


def cli_path() -> Path | None:
    for path in (SYSTEM_CLI, MANAGED_CLI, Path("/userdata/tailscale/tailscale")):
        if path.is_file() and not path.is_symlink() and os.access(path, os.X_OK):
            return path
    return None


def status(*, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    cli = cli_path()
    base: dict[str, str | bool | list[str]] = {"installed": cli is not None, "state": "Not installed", "ip": "", "name": "", "tags": [], "login_url": ""}
    if cli is None:
        return base
    try:
        result = run([str(cli), "status", "--json"], capture_output=True, text=True, timeout=4, check=False)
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


def setup(device_name: str, tags: str = "", *, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    cli = cli_path()
    if cli is None:
        raise RuntimeError("Tailscale is not installed")
    if not NAME.fullmatch(device_name):
        raise ValueError("Device name must contain only letters, numbers, dots, and hyphens")
    selected_tags = [item.strip() for item in tags.split(",") if item.strip()]
    if len(selected_tags) > 10 or any(not TAG.fullmatch(item) for item in selected_tags):
        raise ValueError("Tags must be comma-separated tag:name values")
    command = [str(cli), "up", f"--hostname={device_name}"]
    if selected_tags:
        command.append(f"--advertise-tags={','.join(selected_tags)}")
    result = run(command, capture_output=True, text=True, timeout=30, check=False)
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
    SERVICE.parent.mkdir(parents=True, exist_ok=True)
    if SERVICE.exists() or SERVICE.is_symlink():
        if SERVICE.is_symlink() or not SERVICE.is_file() or SERVICE.read_text() != SERVICE_TEXT:
            raise RuntimeError("Refusing to replace an existing Tailscale service")
    else:
        fd = os.open(SERVICE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755)
        try:
            os.write(fd, SERVICE_TEXT.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
    for action in ("enable", "start"):
        result = run(["/usr/bin/batocera-services", action, "control_freak_tailscale"], check=False)
        if result.returncode:
            raise RuntimeError(f"Could not {action} managed Tailscale service")
    return status(run=run)


def install(*, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    with locked(MANAGED_ROOT.with_name("tailscale-install.json"), lock_name="tailscale-install.lock"):
        return _install_serialized(run=run)


def _install_serialized(*, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    if any(path.is_file() and not path.is_symlink() and os.access(path, os.X_OK) for path in (SYSTEM_CLI, Path("/userdata/tailscale/tailscale"))):
        return status(run=run)
    if MANAGED_CLI.is_file() and MANAGED_DAEMON.is_file() and not MANAGED_CLI.is_symlink() and not MANAGED_DAEMON.is_symlink():
        return _install_service(run=run)
    if MANAGED_ROOT.exists() or MANAGED_ROOT.is_symlink():
        raise RuntimeError("Refusing an incomplete managed Tailscale installation")
    architecture = _architecture()
    index = _download(INDEX, 2 * 1024 * 1024).decode("utf-8", "strict")
    matches = re.findall(rf'tailscale_([0-9]+(?:\.[0-9]+)+)_{architecture}\.tgz', index)
    if not matches:
        raise RuntimeError("Official Tailscale static build was not found")
    version = max(matches, key=lambda value: tuple(int(part) for part in value.split(".")))
    filename = f"tailscale_{version}_{architecture}.tgz"
    archive = _download(INDEX + filename, MAX_ARCHIVE)
    checksum_text = _download(INDEX + filename + ".sha256", 1024).decode("ascii", "strict")
    expected = checksum_text.split()[0] if checksum_text.split() else ""
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or not hashlib.sha256(archive).hexdigest() == expected:
        raise RuntimeError("Tailscale archive checksum did not match")
    MANAGED_ROOT.parent.mkdir(parents=True, exist_ok=True)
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
        destination.mkdir()
        for name in ("tailscale", "tailscaled"):
            os.replace(staging / name, destination / name)
        (destination / "state").mkdir(mode=0o700)
        os.replace(destination, MANAGED_ROOT)
    return _install_service(run=run)
