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
import tempfile
from urllib.request import urlopen

from .stateio import locked, read_json, write_json


SYSTEM_CLI = Path("/usr/bin/tailscale")
MANAGED_ROOT = Path("/userdata/system/control-freak/tailscale")
MANAGED_CLI = MANAGED_ROOT / "tailscale"
MANAGED_DAEMON = MANAGED_ROOT / "tailscaled"
MANAGED_MANIFEST = MANAGED_ROOT / "install.json"
UPGRADE_JOURNAL = "tailscale-upgrade.json"
UPGRADE_NAME = re.compile(r"\.tailscale-(?:backup|install|failed)-[0-9a-z_-]+")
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
    return SYSTEM_CLI, MANAGED_CLI, Path("/userdata/tailscale/tailscale")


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


def _recover_managed_upgrade(parent_fd: int, *, run=subprocess.run) -> None:
    try:
        journal_fd = os.open(UPGRADE_JOURNAL, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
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
    if (
        not isinstance(journal, dict)
        or set(journal) != {"version", "backup", "staging", "service", "enabled", "running"}
        or journal.get("version") != 1
        or not isinstance(journal.get("backup"), str)
        or journal["backup"] and not UPGRADE_NAME.fullmatch(journal["backup"])
        or not isinstance(journal.get("staging"), str)
        or not UPGRADE_NAME.fullmatch(journal["staging"])
        or any(type(journal.get(key)) is not bool for key in ("service", "enabled", "running"))
        or not journal["service"] and (journal["enabled"] or journal["running"])
    ):
        raise RuntimeError("Invalid managed Tailscale upgrade journal")
    root_exists = _exists_path_at(parent_fd, MANAGED_ROOT.name)
    backup_exists = bool(journal["backup"] and _exists_path_at(parent_fd, journal["backup"]))
    if backup_exists:
        if root_exists:
            failed = f".tailscale-failed-{os.urandom(8).hex()}"
            os.rename(MANAGED_ROOT.name, failed, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            _remove_upgrade_path(parent_fd, failed)
        os.rename(journal["backup"], MANAGED_ROOT.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    elif journal["backup"] and not root_exists:
        raise RuntimeError("Managed Tailscale upgrade lost both current and backup payloads")
    elif root_exists:
        try:
            _managed_manifest(require_current=not bool(journal["backup"]))
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError):
            if not journal["backup"] or not _known_legacy_layout():
                raise
    _remove_upgrade_path(parent_fd, journal["staging"])
    if journal["service"]:
        _restore_service_state((journal["enabled"], journal["running"]), run=run)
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


def _copy_managed_state(destination: Path) -> None:
    source = MANAGED_ROOT / "state"
    if not source.exists():
        destination.mkdir(mode=0o700)
        return
    state_fd = _open_trusted_directory(source)
    os.close(state_fd)
    for path in source.rglob("*"):
        info = path.lstat()
        if path.is_symlink() or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022:
            raise RuntimeError("Unsafe managed Tailscale state")
    shutil.copytree(source, destination, symlinks=False)
    destination.chmod(0o700)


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
    for external in (SYSTEM_CLI, Path("/userdata/tailscale/tailscale")):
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
    prior_service: tuple[bool, bool] | None = None
    completed = False
    try:
        if existing and _read_service() is not None:
            prior_service = _service_state(run=run, require_present=True)
            if prior_service[1]:
                _service_action("stop", run=run)
                if _service_state(run=run, require_present=True) != (prior_service[0], False):
                    raise RuntimeError("Could not stop managed Tailscale for upgrade")
        with tempfile.TemporaryDirectory(prefix=".tailscale-install-", dir=MANAGED_ROOT.parent) as temporary:
            destination = _prepare_payload(Path(temporary), archive, architecture)
            write_json(parent_fd, UPGRADE_JOURNAL, {
                "version": 1, "backup": backup.name if existing else "", "staging": Path(temporary).name,
                "service": prior_service is not None,
                "enabled": prior_service[0] if prior_service is not None else False,
                "running": prior_service[1] if prior_service is not None else False,
            })
            moved_old = False
            installed_new = False
            try:
                if existing:
                    os.rename(MANAGED_ROOT.name, backup.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    moved_old = True
                staging_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.rename(destination.name, MANAGED_ROOT.name, src_dir_fd=staging_fd, dst_dir_fd=parent_fd)
                finally:
                    os.close(staging_fd)
                installed_new = True
                os.fsync(parent_fd)
                _managed_manifest(require_current=True)
                result = _install_service(run=run)
            except BaseException:
                if installed_new:
                    failed = MANAGED_ROOT.with_name(f".tailscale-failed-{os.urandom(8).hex()}")
                    os.rename(MANAGED_ROOT.name, failed.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    shutil.rmtree(failed)
                if moved_old:
                    os.rename(backup.name, MANAGED_ROOT.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                os.fsync(parent_fd)
                raise
            if moved_old:
                shutil.rmtree(backup)
                os.fsync(parent_fd)
            os.unlink(UPGRADE_JOURNAL, dir_fd=parent_fd)
            os.fsync(parent_fd)
            completed = True
            return result
    finally:
        compensation_error: BaseException | None = None
        if prior_service is not None and not completed:
            try:
                _restore_service_state(prior_service, run=run)
            except BaseException as exc:
                compensation_error = exc
        if not completed and compensation_error is None:
            try:
                os.unlink(UPGRADE_JOURNAL, dir_fd=parent_fd)
                os.fsync(parent_fd)
            except FileNotFoundError:
                pass
        os.close(parent_fd)
        if compensation_error is not None:
            raise RuntimeError("Managed Tailscale upgrade failed and prior service state could not be restored") from compensation_error
