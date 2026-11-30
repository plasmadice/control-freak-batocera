from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import tarfile
from urllib.request import urlopen

from .stateio import locked, read_json, write_json


SYSTEM_CLI = Path("/usr/bin/tailscale")
MANAGED_ROOT = Path("/userdata/system/control-freak/tailscale")
MANAGED_CLI = MANAGED_ROOT / "tailscale"
MANAGED_DAEMON = MANAGED_ROOT / "tailscaled"
MANAGED_MANIFEST = MANAGED_ROOT / "install.json"
# Other known locations for an independently managed Tailscale install that Control
# Freak must detect and never replace. /userdata/system/tailscale/bin/tailscale is
# Batocera's own userdata-rooted layout for a hand-installed/managed tailscaled.
EXTERNAL_CLI_CANDIDATES = (
    SYSTEM_CLI,
    Path("/userdata/tailscale/tailscale"),
    Path("/userdata/system/tailscale/bin/tailscale"),
)
UPGRADE_JOURNAL = "tailscale-upgrade.json"
UPGRADE_NAME = re.compile(r"\.tailscale-(?:backup|install|failed)-[0-9a-z_-]+")
UPGRADE_BACKUP = re.compile(r"\.tailscale-backup-[0-9a-z_-]+")
UPGRADE_INSTALL = re.compile(r"\.tailscale-install-[0-9a-z_-]+")
UPGRADE_FAILED = re.compile(r"\.tailscale-failed-[0-9a-z_-]+")
UPGRADE_DISCARD = re.compile(r"\.tailscale-(?:install|failed)-[0-9a-z_-]+")
SERVICE = Path("/userdata/system/services/control_freak_tailscale")
PACKAGE_ROOT = "https://pkgs.tailscale.com/stable/"
PINNED_VERSION = "1.104.7"
PINNED_SHA256 = {
    "amd64": "e56693ff74a64f2591b7e819c280635a100aae1ddfb0ef058fcd052b7cd8d16c",
    "arm64": "d6bed2720310b328b861f943d7b4016c5358a9bad60575eb51e8143b79068484",
    "arm": "1c753fef45d497491081db37552b7a2a42c7932292743bf6936cb1a42b6bceb0",
}
PINNED_RELEASES = {PINNED_VERSION: PINNED_SHA256}
MAX_ARCHIVE = 80 * 1024 * 1024
MAX_STATE_DEPTH = 6
MAX_STATE_ENTRIES = 256
MAX_STATE_FILE = 16 * 1024 * 1024
MAX_STATE_TOTAL = 64 * 1024 * 1024
STATE_COPY_OVERHEAD = 8 * 1024 * 1024
MAX_RECOVERY_ARTIFACTS = 8
MAX_RECOVERY_ENTRIES = 2048
MAX_RECOVERY_DEPTH = 10
MAX_RECOVERY_BYTES = 4 * (MAX_ARCHIVE + MAX_STATE_TOTAL + STATE_COPY_OVERHEAD)
NAME = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,61}[a-zA-Z0-9])?")
TAG = re.compile(r"tag:[a-zA-Z0-9][a-zA-Z0-9-]{0,62}")
SHA256 = re.compile(r"[0-9a-f]{64}")
SERVICE_NAME = "control_freak_tailscale"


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

LEGACY_SERVICE_TEXT = """#!/bin/sh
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


def _service_state(*, run=subprocess.run, require_present: bool) -> tuple[bool, bool]:
    listing = run(["/usr/bin/batocera-services", "list", "user"], check=False, capture_output=True, text=True)
    if listing.returncode:
        raise RuntimeError("Could not inspect managed Tailscale enablement")
    rows: list[str] = []
    for line in listing.stdout.splitlines():
        if line == SERVICE_NAME or line.startswith(SERVICE_NAME + ";"):
            if line.count(";") != 1:
                raise RuntimeError("Malformed managed Tailscale service listing")
            name, marker = line.split(";", 1)
            if name != SERVICE_NAME or marker not in {"*", "-"}:
                raise RuntimeError("Malformed managed Tailscale service listing")
            rows.append(marker)
    if len(rows) > 1 or require_present and len(rows) != 1:
        raise RuntimeError("Ambiguous managed Tailscale service listing")
    status_result = run(["/usr/bin/batocera-services", "status", SERVICE_NAME], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if status_result.returncode not in {0, 1}:
        raise RuntimeError("Could not inspect managed Tailscale runtime state")
    if not rows and status_result.returncode == 0:
        raise RuntimeError("Unlisted managed Tailscale service is running")
    return (rows == ["*"], status_result.returncode == 0)


def _service_action(action: str, *, run=subprocess.run) -> None:
    result = run(["/usr/bin/batocera-services", action, SERVICE_NAME], check=False)
    if result.returncode:
        raise RuntimeError(f"Could not {action} managed Tailscale service")


def _restore_service_state(expected: tuple[bool, bool], *, run=subprocess.run) -> None:
    enabled, running = expected
    _service_action("enable" if enabled else "disable", run=run)
    _service_action("start" if running else "stop", run=run)
    if _service_state(run=run, require_present=True) != expected:
        raise RuntimeError("Managed Tailscale service state restoration could not be verified")


def _atomic_service(service_fd: int, data: bytes) -> None:
    temporary = f".{SERVICE.name}.{os.getpid()}.{os.urandom(8).hex()}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755, dir_fd=service_fd)
    try:
        os.write(fd, data)
        os.fsync(fd)
        os.replace(temporary, SERVICE.name, src_dir_fd=service_fd, dst_dir_fd=service_fd)
        os.fsync(service_fd)
    finally:
        os.close(fd)
        try:
            os.unlink(temporary, dir_fd=service_fd)
        except FileNotFoundError:
            pass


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
    return SYSTEM_CLI, MANAGED_CLI, *EXTERNAL_CLI_CANDIDATES[1:]


def _hash_fd(fd: int) -> str:
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while chunk := os.read(fd, 1024 * 1024):
        digest.update(chunk)
    os.lseek(fd, 0, os.SEEK_SET)
    return digest.hexdigest()


def _managed_manifest(*, require_current: bool = False) -> dict:
    root_fd = _open_trusted_directory(MANAGED_ROOT)
    try:
        fd = os.open(MANAGED_MANIFEST.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o777 != 0o600 or info.st_size > 4096:
                raise RuntimeError("Unsafe managed Tailscale manifest")
            value = json.loads(os.read(fd, info.st_size + 1))
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)
    architecture = _architecture()
    release = value.get("tailscale_version") if isinstance(value, dict) else None
    release_pins = PINNED_RELEASES.get(release) if isinstance(release, str) else None
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "tailscale_version", "architecture", "archive_sha256", "files"}
        or value.get("version") != 1
        or release_pins is None
        or require_current and release != PINNED_VERSION
        or value.get("architecture") != architecture
        or value.get("archive_sha256") != release_pins.get(architecture)
        or not isinstance(value.get("files"), dict)
        or set(value["files"]) != {"tailscale", "tailscaled"}
        or any(not isinstance(item, str) or not SHA256.fullmatch(item) for item in value["files"].values())
    ):
        raise RuntimeError("Invalid managed Tailscale manifest")
    for path in (MANAGED_CLI, MANAGED_DAEMON):
        fd, _info = _open_trusted_executable(path)
        try:
            if not hmac_compare(_hash_fd(fd), value["files"][path.name]):
                raise RuntimeError("Managed Tailscale binary does not match its manifest")
        finally:
            os.close(fd)
    return value


def hmac_compare(left: str, right: str) -> bool:
    """Keep digest comparison timing independent of a matching prefix."""
    import hmac
    return hmac.compare_digest(left, right)


def _candidate_allowed(path: Path) -> bool:
    if path == MANAGED_CLI:
        try:
            _managed_manifest()
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError):
            return False
    return True


def cli_path() -> Path | None:
    for path in _trusted_candidates():
        if not _candidate_allowed(path):
            continue
        try:
            fd, _info = _open_trusted_executable(path)
        except (OSError, PermissionError):
            continue
        os.close(fd)
        return path
    return None


def _run_cli(arguments: list[str], *, run=subprocess.run, **kwargs):
    for path in _trusted_candidates():
        if not _candidate_allowed(path):
            continue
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
    base: dict[str, str | bool | list[str]] = {"installed": cli is not None, "state": "Not installed", "ip": "", "name": "", "dns_name": "", "tags": [], "login_url": ""}
    if cli is None:
        return base
    try:
        result = _run_cli(["status", "--json"], run=run, capture_output=True, text=True, timeout=4, check=False)
        decoded: object = json.loads(result.stdout) if result.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        decoded = {}
    value: dict[str, object] = decoded if isinstance(decoded, dict) else {}
    backend = value.get("BackendState")
    raw_self = value.get("Self")
    self_node: dict[str, object] = raw_self if isinstance(raw_self, dict) else {}
    raw_addresses = self_node.get("TailscaleIPs")
    addresses = raw_addresses if isinstance(raw_addresses, list) else []
    raw_tags = self_node.get("Tags")
    tags = raw_tags if isinstance(raw_tags, list) else []
    hostname = self_node.get("HostName")
    dns_name = self_node.get("DNSName")
    auth_url = value.get("AuthURL")
    return {
        **base,
        "state": backend if isinstance(backend, str) and backend else "Stopped",
        "ip": next((item for item in addresses if isinstance(item, str) and ":" not in item), ""),
        "name": hostname if isinstance(hostname, str) else "",
        "dns_name": dns_name if isinstance(dns_name, str) else "",
        "tags": [item for item in tags if isinstance(item, str)],
        "login_url": auth_url if isinstance(auth_url, str) else "",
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
    original: bytes | None = None
    try:
        try:
            fd = os.open(SERVICE.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=service_fd)
            info = os.fstat(fd)
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                existing = handle.read()
        except FileNotFoundError:
            existing = None
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o777 != 0o755 or existing not in {SERVICE_TEXT, LEGACY_SERVICE_TEXT}:
                raise RuntimeError("Refusing to replace an existing Tailscale service")
            original = existing.encode()
        prior = _service_state(run=run, require_present=existing is not None)
        try:
            if existing != SERVICE_TEXT:
                _atomic_service(service_fd, SERVICE_TEXT.encode())
            _service_action("enable", run=run)
            _service_action("start", run=run)
            if _service_state(run=run, require_present=True) != (True, True):
                raise RuntimeError("Managed Tailscale service did not reach enabled/running state")
        except BaseException as exc:
            restore_error: BaseException | None = None
            try:
                if original is None:
                    _service_action("stop", run=run)
                    _service_action("disable", run=run)
                    os.unlink(SERVICE.name, dir_fd=service_fd)
                    os.fsync(service_fd)
                    if _service_state(run=run, require_present=False) != (False, False):
                        raise RuntimeError("New managed Tailscale service rollback could not be verified")
                else:
                    _atomic_service(service_fd, original)
                    _restore_service_state(prior, run=run)
            except BaseException as compensation:
                restore_error = compensation
            if restore_error is not None:
                raise RuntimeError("Managed Tailscale setup failed and prior state could not be restored") from restore_error
            raise exc
    finally:
        os.close(service_fd)
    return status(run=run)


def install(*, run=subprocess.run) -> dict[str, str | bool | list[str]]:
    with locked(MANAGED_ROOT.with_name("tailscale-install.json"), lock_name="tailscale-install.lock") as (parent_fd, _name):
        _recover_managed_upgrade(parent_fd, run=run)
        return _install_serialized(run=run, parent_fd=parent_fd)


def _remove_upgrade_path(parent_fd: int, name: str) -> None:
    if not UPGRADE_NAME.fullmatch(name):
        raise RuntimeError("Invalid managed Tailscale upgrade path")
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()}:
        raise RuntimeError("Invalid managed Tailscale upgrade path")
    shutil.rmtree(Path(name), dir_fd=parent_fd)


def _recovery_artifact_usage(directory_fd: int, *, depth: int = 0, count: list[int] | None = None) -> int:
    if depth > MAX_RECOVERY_DEPTH:
        raise RuntimeError("Managed Tailscale recovery artifact is too deep")
    entries = [0] if count is None else count
    total = 0
    for name in os.listdir(directory_fd):
        entries[0] += 1
        if entries[0] > MAX_RECOVERY_ENTRIES:
            raise RuntimeError("Too many managed Tailscale recovery entries")
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if info.st_uid != os.geteuid():
            raise RuntimeError("Unsafe managed Tailscale recovery artifact")
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
        elif stat.S_ISDIR(info.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
            try:
                total += _recovery_artifact_usage(child, depth=depth + 1, count=entries)
            finally:
                os.close(child)
        else:
            raise RuntimeError("Unsafe managed Tailscale recovery artifact")
        if total > MAX_RECOVERY_BYTES:
            raise RuntimeError("Managed Tailscale recovery artifacts are too large")
    return total


def _cleanup_upgrade_orphans(parent_fd: int, keep: set[str]) -> None:
    artifacts = sorted(name for name in os.listdir(parent_fd) if UPGRADE_NAME.fullmatch(name))
    if len(artifacts) > MAX_RECOVERY_ARTIFACTS:
        raise RuntimeError("Too many managed Tailscale recovery artifacts")
    total = 0
    for name in artifacts:
        descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            info = os.fstat(descriptor)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise RuntimeError("Unsafe managed Tailscale recovery artifact")
            total += _recovery_artifact_usage(descriptor)
        finally:
            os.close(descriptor)
        if total > MAX_RECOVERY_BYTES:
            raise RuntimeError("Managed Tailscale recovery artifacts are too large")
    removed = False
    for name in artifacts:
        if name in keep:
            continue
        if UPGRADE_BACKUP.fullmatch(name):
            raise RuntimeError("Unjournaled managed Tailscale backup requires manual recovery")
        if not UPGRADE_DISCARD.fullmatch(name):
            raise RuntimeError("Invalid managed Tailscale recovery artifact")
        _remove_upgrade_path(parent_fd, name)
        removed = True
    if removed:
        os.fsync(parent_fd)


def _write_upgrade_journal(parent_fd: int, journal: dict, phase: str) -> dict:
    value = {**journal, "phase": phase}
    write_json(parent_fd, UPGRADE_JOURNAL, value)
    return value


def _recover_managed_upgrade(parent_fd: int, *, run=subprocess.run) -> None:
    try:
        journal_fd = os.open(UPGRADE_JOURNAL, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
        _cleanup_upgrade_orphans(parent_fd, set())
        return
    try:
        info = os.fstat(journal_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o777 != 0o600:
            raise RuntimeError("Invalid managed Tailscale upgrade journal")
    finally:
        os.close(journal_fd)
    try:
        journal = read_json(parent_fd, UPGRADE_JOURNAL)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("Invalid managed Tailscale upgrade journal") from exc
    legacy = isinstance(journal, dict) and journal.get("version") == 1 and set(journal) == {"version", "phase", "backup", "staging", "service", "enabled", "running"}
    if legacy:
        journal = {**journal, "version": 2, "failed": f".tailscale-failed-{os.urandom(8).hex()}"}
        journal = _write_upgrade_journal(parent_fd, journal, journal["phase"])
    if (
        not isinstance(journal, dict)
        or set(journal) != {"version", "phase", "backup", "staging", "failed", "service", "enabled", "running"}
        or journal.get("version") != 2
        or journal.get("phase") not in {"prepared", "service-stopped", "payload-ready", "old-renamed", "new-renamed", "verified", "restoring", "quarantining", "quarantined", "restored", "completed"}
        or not isinstance(journal.get("backup"), str)
        or journal["backup"] and not UPGRADE_BACKUP.fullmatch(journal["backup"])
        or not isinstance(journal.get("staging"), str)
        or not UPGRADE_INSTALL.fullmatch(journal["staging"])
        or not isinstance(journal.get("failed"), str)
        or not UPGRADE_FAILED.fullmatch(journal["failed"])
        or len({journal["staging"], journal["failed"], journal["backup"]} - {""}) != 2 + bool(journal["backup"])
        or any(type(journal.get(key)) is not bool for key in ("service", "enabled", "running"))
        or not journal["service"] and (journal["enabled"] or journal["running"])
    ):
        raise RuntimeError("Invalid managed Tailscale upgrade journal")
    _cleanup_upgrade_orphans(parent_fd, {name for name in (journal["backup"], journal["staging"], journal["failed"]) if name})
    phase = journal["phase"]
    root_exists = _exists_path_at(parent_fd, MANAGED_ROOT.name)
    backup_exists = bool(journal["backup"] and _exists_path_at(parent_fd, journal["backup"]))
    failed_exists = _exists_path_at(parent_fd, journal["failed"])
    if phase == "completed":
        if not root_exists:
            raise RuntimeError("Completed managed Tailscale upgrade is missing its payload")
        _managed_manifest(require_current=True)
        if backup_exists:
            _remove_upgrade_path(parent_fd, journal["backup"])
            os.fsync(parent_fd)
        _remove_upgrade_path(parent_fd, journal["staging"])
        _remove_upgrade_path(parent_fd, journal["failed"])
        os.fsync(parent_fd)
        _restore_service_state((True, True), run=run)
    else:
        if phase not in {"restoring", "quarantining", "quarantined", "restored"}:
            journal = _write_upgrade_journal(parent_fd, journal, "restoring")
            phase = "restoring"
        if backup_exists:
            if root_exists:
                if failed_exists:
                    raise RuntimeError("Managed Tailscale rollback quarantine conflicts with active payload")
                journal = _write_upgrade_journal(parent_fd, journal, "quarantining")
                os.rename(MANAGED_ROOT.name, journal["failed"], src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                os.fsync(parent_fd)
                failed_exists = True
                root_exists = False
                journal = _write_upgrade_journal(parent_fd, journal, "quarantined")
            elif failed_exists and phase == "quarantining":
                journal = _write_upgrade_journal(parent_fd, journal, "quarantined")
            os.rename(journal["backup"], MANAGED_ROOT.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)
            root_exists = True
            backup_exists = False
            journal = _write_upgrade_journal(parent_fd, journal, "restored")
        elif journal["backup"]:
            if root_exists and failed_exists and phase == "quarantined":
                journal = _write_upgrade_journal(parent_fd, journal, "restored")
            elif not root_exists or phase in {"old-renamed", "new-renamed", "verified", "quarantining", "quarantined"}:
                raise RuntimeError("Managed Tailscale upgrade lost its rollback payload")
        elif root_exists:
            if phase in {"new-renamed", "verified", "restoring", "quarantining", "quarantined"}:
                if failed_exists:
                    raise RuntimeError("Managed Tailscale rollback quarantine conflicts with active payload")
                journal = _write_upgrade_journal(parent_fd, journal, "quarantining")
                os.rename(MANAGED_ROOT.name, journal["failed"], src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                os.fsync(parent_fd)
                failed_exists = True
                journal = _write_upgrade_journal(parent_fd, journal, "quarantined")
            else:
                raise RuntimeError("Unexpected managed Tailscale payload during preparation")
        elif failed_exists and phase == "quarantining":
            journal = _write_upgrade_journal(parent_fd, journal, "quarantined")
        _remove_upgrade_path(parent_fd, journal["staging"])
        if failed_exists:
            _remove_upgrade_path(parent_fd, journal["failed"])
        os.fsync(parent_fd)
        if journal["service"]:
            _restore_service_state((journal["enabled"], journal["running"]), run=run)
        elif _read_service() is not None:
            _service_action("stop", run=run)
            _service_action("disable", run=run)
            service_fd = _open_trusted_directory(SERVICE.parent)
            try:
                os.unlink(SERVICE.name, dir_fd=service_fd)
                os.fsync(service_fd)
            finally:
                os.close(service_fd)
            if _service_state(run=run, require_present=False) != (False, False):
                raise RuntimeError("New managed Tailscale service rollback could not be verified")
    os.unlink(UPGRADE_JOURNAL, dir_fd=parent_fd)
    os.fsync(parent_fd)


def _exists_path_at(directory_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _read_service() -> bytes | None:
    service_fd = _open_trusted_directory(SERVICE.parent)
    try:
        try:
            fd = os.open(SERVICE.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=service_fd)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o777 != 0o755 or info.st_size > 4096:
                raise RuntimeError("Unsafe managed Tailscale service")
            return os.read(fd, info.st_size + 1)
        finally:
            os.close(fd)
    finally:
        os.close(service_fd)


def _known_legacy_layout() -> bool:
    if MANAGED_MANIFEST.exists() or MANAGED_MANIFEST.is_symlink() or _read_service() != LEGACY_SERVICE_TEXT.encode():
        return False
    descriptors = []
    try:
        for path in (MANAGED_CLI, MANAGED_DAEMON):
            descriptors.append(_open_trusted_executable(path)[0])
    except OSError:
        return False
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    return True


def _state_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _validated_state_root(info: os.stat_result) -> tuple[int, ...]:
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise RuntimeError("Unsafe managed Tailscale state root")
    return _state_identity(info)


def _state_digest(directory_fd: int, name: str, identity: tuple[int, ...]) -> str:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    try:
        if _state_identity(os.fstat(descriptor)) != identity:
            raise RuntimeError("Managed Tailscale state changed during scan")
        digest = hashlib.sha256()
        remaining = identity[6]
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                raise RuntimeError("Managed Tailscale state changed during scan")
            digest.update(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1) or _state_identity(os.fstat(descriptor)) != identity:
            raise RuntimeError("Managed Tailscale state changed during scan")
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def _scan_managed_state(directory_fd: int, *, prefix: tuple[str, ...] = (), records: dict | None = None) -> tuple[dict, int]:
    result = {} if records is None else records
    total = 0
    for name in sorted(os.listdir(directory_fd)):
        if not name or name in {".", ".."} or "/" in name or "\x00" in name:
            raise RuntimeError("Unsafe managed Tailscale state entry")
        path = (*prefix, name)
        if len(path) > MAX_STATE_DEPTH:
            raise RuntimeError("Managed Tailscale state is too deep")
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022:
            raise RuntimeError("Unsafe managed Tailscale state")
        if len(result) >= MAX_STATE_ENTRIES:
            raise RuntimeError("Managed Tailscale state has too many entries")
        if stat.S_ISDIR(info.st_mode):
            result[path] = ("directory", _state_identity(info))
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
            try:
                _, child_total = _scan_managed_state(child, prefix=path, records=result)
            finally:
                os.close(child)
            total += child_total
            if total > MAX_STATE_TOTAL:
                raise RuntimeError("Managed Tailscale state is too large")
        elif stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1:
                raise RuntimeError("Managed Tailscale state contains a hard link")
            if info.st_size > MAX_STATE_FILE:
                raise RuntimeError("Managed Tailscale state file is too large")
            identity = _state_identity(info)
            result[path] = ("file", identity, _state_digest(directory_fd, name, identity))
            total += info.st_size
            if total > MAX_STATE_TOTAL:
                raise RuntimeError("Managed Tailscale state is too large")
        else:
            raise RuntimeError("Managed Tailscale state contains an unsupported file type")
    return result, total


def _available_capacity(path: Path) -> int:
    value = os.statvfs(path)
    return value.f_bavail * value.f_frsize


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short managed-state write")
        view = view[written:]


def _copy_state_tree(source_fd: int, destination_fd: int, records: dict, *, prefix: tuple[str, ...] = ()) -> None:
    expected = sorted(path[-1] for path in records if path[:-1] == prefix)
    if sorted(os.listdir(source_fd)) != expected:
        raise RuntimeError("Managed Tailscale state changed during copy")
    for name in expected:
        path = (*prefix, name)
        kind, identity, *expected_digest = records[path]
        before = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        if _state_identity(before) != identity:
            raise RuntimeError("Managed Tailscale state changed during copy")
        if kind == "directory":
            os.mkdir(name, stat.S_IMODE(before.st_mode), dir_fd=destination_fd)
            source_child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source_fd)
            destination_child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=destination_fd)
            try:
                _copy_state_tree(source_child, destination_child, records, prefix=path)
                os.fchmod(destination_child, stat.S_IMODE(before.st_mode))
                os.fsync(destination_child)
            finally:
                os.close(destination_child)
                os.close(source_child)
        else:
            source_file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=source_fd)
            destination_file = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, stat.S_IMODE(before.st_mode), dir_fd=destination_fd)
            try:
                if _state_identity(os.fstat(source_file)) != identity:
                    raise RuntimeError("Managed Tailscale state changed during copy")
                remaining = before.st_size
                digest = hashlib.sha256()
                while remaining:
                    chunk = os.read(source_file, min(1024 * 1024, remaining))
                    if not chunk:
                        raise RuntimeError("Managed Tailscale state changed during copy")
                    _write_all(destination_file, chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                if os.read(source_file, 1) or _state_identity(os.fstat(source_file)) != identity or digest.hexdigest() != expected_digest[0]:
                    raise RuntimeError("Managed Tailscale state changed during copy")
                os.fchmod(destination_file, stat.S_IMODE(before.st_mode))
                os.fsync(destination_file)
            finally:
                os.close(destination_file)
                os.close(source_file)
        if _state_identity(os.stat(name, dir_fd=source_fd, follow_symlinks=False)) != identity:
            raise RuntimeError("Managed Tailscale state changed during copy")
        if kind == "file" and _state_digest(source_fd, name, identity) != expected_digest[0]:
            raise RuntimeError("Managed Tailscale state changed during copy")
    if sorted(os.listdir(source_fd)) != expected:
        raise RuntimeError("Managed Tailscale state changed during copy")


def _copy_managed_state(destination: Path) -> None:
    source = MANAGED_ROOT / "state"
    try:
        source_info = source.lstat()
    except FileNotFoundError:
        destination.mkdir(mode=0o700)
        return
    source_identity = _validated_state_root(source_info)
    source_fd = _open_trusted_directory(source)
    try:
        if _validated_state_root(os.fstat(source_fd)) != source_identity:
            raise RuntimeError("Managed Tailscale state changed during copy")
        records, total = _scan_managed_state(source_fd)
        required = total + max(STATE_COPY_OVERHEAD, total // 4)
        if _available_capacity(destination.parent) < required:
            raise RuntimeError("Insufficient capacity for managed Tailscale state upgrade")
        if _validated_state_root(os.fstat(source_fd)) != source_identity or _validated_state_root(source.stat(follow_symlinks=False)) != source_identity:
            raise RuntimeError("Managed Tailscale state changed during copy")
        destination.mkdir(mode=0o700)
        destination_fd = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _copy_state_tree(source_fd, destination_fd, records)
            if _validated_state_root(os.fstat(source_fd)) != source_identity or _validated_state_root(source.stat(follow_symlinks=False)) != source_identity:
                raise RuntimeError("Managed Tailscale state changed during copy")
            os.fchmod(destination_fd, 0o700)
            os.fsync(destination_fd)
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)


def _prepare_payload(staging: Path, archive: bytes, architecture: str) -> Path:
    filename = f"tailscale_{PINNED_VERSION}_{architecture}.tgz"
    archive_path = staging / filename
    archive_path.write_bytes(archive)
    extracted: dict[str, Path] = {}
    with tarfile.open(archive_path, "r:gz") as bundle:
        members = [member for member in bundle.getmembers() if Path(member.name).name in {"tailscale", "tailscaled"}]
        if {Path(member.name).name for member in members} != {"tailscale", "tailscaled"} or len(members) != 2 or any(not member.isfile() or member.size > MAX_ARCHIVE for member in members):
            raise RuntimeError("Invalid Tailscale archive layout")
        for member in members:
            source = bundle.extractfile(member)
            if source is None:
                raise RuntimeError("Invalid Tailscale archive")
            target = staging / Path(member.name).name
            data = source.read(MAX_ARCHIVE + 1)
            if len(data) != member.size:
                raise RuntimeError("Invalid Tailscale archive member")
            target.write_bytes(data)
            target.chmod(0o755)
            extracted[target.name] = target
    destination = staging / "payload"
    destination.mkdir(mode=0o755)
    files: dict[str, str] = {}
    for name in ("tailscale", "tailscaled"):
        files[name] = hashlib.sha256(extracted[name].read_bytes()).hexdigest()
        os.replace(extracted[name], destination / name)
    _copy_managed_state(destination / "state")
    manifest = {
        "version": 1,
        "tailscale_version": PINNED_VERSION,
        "architecture": architecture,
        "archive_sha256": PINNED_SHA256[architecture],
        "files": files,
    }
    manifest_path = destination / MANAGED_MANIFEST.name
    manifest_path.write_text(json.dumps(manifest, sort_keys=True) + "\n")
    manifest_path.chmod(0o600)
    for path in destination.rglob("*"):
        if path.is_file():
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    for path in sorted((item for item in destination.rglob("*") if item.is_dir()), key=lambda item: len(item.parts), reverse=True):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return destination


def _install_serialized(*, run=subprocess.run, parent_fd: int) -> dict[str, str | bool | list[str]]:
    for external in (SYSTEM_CLI, *EXTERNAL_CLI_CANDIDATES[1:]):
        try:
            descriptor, _ = _open_trusted_executable(external)
        except OSError:
            continue
        os.close(descriptor)
        return status(run=run)
    existing = MANAGED_ROOT.exists() or MANAGED_ROOT.is_symlink()
    if existing:
        if MANAGED_ROOT.is_symlink() or not MANAGED_ROOT.is_dir():
            raise RuntimeError("Refusing an incomplete managed Tailscale installation")
        try:
            manifest = _managed_manifest()
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            if not _known_legacy_layout():
                raise RuntimeError("Refusing an unknown managed Tailscale installation") from exc
            manifest = None
        if manifest is not None and manifest["tailscale_version"] == PINNED_VERSION:
            return _install_service(run=run)
    architecture = _architecture()
    filename = f"tailscale_{PINNED_VERSION}_{architecture}.tgz"
    archive = _download(PACKAGE_ROOT + filename, MAX_ARCHIVE)
    expected = PINNED_SHA256[architecture]
    if not hmac_compare(hashlib.sha256(archive).hexdigest(), expected):
        raise RuntimeError("Tailscale archive checksum did not match")
    parent_fd = os.dup(parent_fd)
    backup = MANAGED_ROOT.with_name(f".tailscale-backup-{os.urandom(8).hex()}")
    staging = MANAGED_ROOT.with_name(f".tailscale-install-{os.urandom(8).hex()}")
    failed = MANAGED_ROOT.with_name(f".tailscale-failed-{os.urandom(8).hex()}")
    prior_service: tuple[bool, bool] | None = None
    journal: dict | None = None
    try:
        if _read_service() is not None:
            prior_service = _service_state(run=run, require_present=True)
        journal = {
            "version": 2, "backup": backup.name if existing else "", "staging": staging.name, "failed": failed.name,
            "service": prior_service is not None,
            "enabled": prior_service[0] if prior_service is not None else False,
            "running": prior_service[1] if prior_service is not None else False,
        }
        journal = _write_upgrade_journal(parent_fd, journal, "prepared")
        os.mkdir(staging.name, 0o700, dir_fd=parent_fd)
        os.fsync(parent_fd)
        if prior_service is not None and prior_service[1]:
            _service_action("stop", run=run)
            if _service_state(run=run, require_present=True) != (prior_service[0], False):
                raise RuntimeError("Could not stop managed Tailscale for upgrade")
        journal = _write_upgrade_journal(parent_fd, journal, "service-stopped")
        destination = _prepare_payload(staging, archive, architecture)
        journal = _write_upgrade_journal(parent_fd, journal, "payload-ready")
        if existing:
            os.rename(MANAGED_ROOT.name, backup.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)
        journal = _write_upgrade_journal(parent_fd, journal, "old-renamed")
        staging_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.rename(destination.name, MANAGED_ROOT.name, src_dir_fd=staging_fd, dst_dir_fd=parent_fd)
            os.fsync(staging_fd)
            os.fsync(parent_fd)
        finally:
            os.close(staging_fd)
        journal = _write_upgrade_journal(parent_fd, journal, "new-renamed")
        _managed_manifest(require_current=True)
        result = _install_service(run=run)
        journal = _write_upgrade_journal(parent_fd, journal, "verified")
        journal = _write_upgrade_journal(parent_fd, journal, "completed")
        _recover_managed_upgrade(parent_fd, run=run)
        return result
    except BaseException:
        if journal is not None:
            try:
                _recover_managed_upgrade(parent_fd, run=run)
            except BaseException as compensation:
                raise RuntimeError("Managed Tailscale upgrade failed and prior state could not be restored") from compensation
        else:
            _remove_upgrade_path(parent_fd, staging.name)
            os.fsync(parent_fd)
        raise
    finally:
        os.close(parent_fd)
