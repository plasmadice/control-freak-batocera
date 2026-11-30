import hashlib
import io
import json
import os
from pathlib import Path
import socket
import tarfile
import tempfile
from types import SimpleNamespace

import pytest

import control_freak.tailscale as tailscale


def archive_bytes(payload: bytes = b"binary") -> bytes:
    archive_file = io.BytesIO()
    with tarfile.open(fileobj=archive_file, mode="w:gz") as bundle:
        for name in ("tailscale_9.9.9_amd64/tailscale", "tailscale_9.9.9_amd64/tailscaled"):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            bundle.addfile(info, io.BytesIO(payload))
    return archive_file.getvalue()


class ServiceRunner:
    def __init__(self, service: Path, *, enabled: bool = False, running: bool = False):
        self.service = service
        self.enabled = enabled
        self.running = running
        self.fail: dict[str, int] = {}
        self.commands: list[list[str]] = []

    def __call__(self, command, **_kwargs):
        self.commands.append(command)
        if command[0] != "/usr/bin/batocera-services":
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        action = command[1]
        if self.fail.get(action, 0):
            self.fail[action] -= 1
            return SimpleNamespace(returncode=2 if action == "status" else 1, stdout="", stderr="")
        if action == "list":
            row = f"{tailscale.SERVICE_NAME};{'*' if self.enabled else '-'}\n" if self.service.exists() else ""
            return SimpleNamespace(returncode=0, stdout=row, stderr="")
        if action == "status":
            return SimpleNamespace(returncode=0 if self.running else 1, stdout="", stderr="")
        if action == "enable":
            self.enabled = True
        elif action == "disable":
            self.enabled = False
        elif action == "start":
            self.running = True
        elif action == "stop":
            self.running = False
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def managed_paths(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "control-freak/tailscale"
    service = tmp_path / "services/control_freak_tailscale"
    monkeypatch.setattr(tailscale, "SYSTEM_CLI", tmp_path / "missing")
    monkeypatch.setattr(tailscale, "MANAGED_ROOT", root)
    monkeypatch.setattr(tailscale, "MANAGED_CLI", root / "tailscale")
    monkeypatch.setattr(tailscale, "MANAGED_DAEMON", root / "tailscaled")
    monkeypatch.setattr(tailscale, "MANAGED_MANIFEST", root / "install.json")
    monkeypatch.setattr(tailscale, "SERVICE", service)
    monkeypatch.setattr(tailscale.platform, "machine", lambda: "x86_64")
    root.parent.mkdir(parents=True)
    root.parent.chmod(0o700)
    service.parent.mkdir(parents=True)
    service.parent.chmod(0o700)
    return root, service


def test_service_pidfile_operations_require_exact_daemon_identity() -> None:
    assert '-p "$PID" -x "$DAEMON"' in tailscale.SERVICE_TEXT
    assert "kill -0" not in tailscale.SERVICE_TEXT


def test_status_reports_connected_session(monkeypatch, tmp_path: Path) -> None:
    cli = tmp_path / "tailscale"
    cli.write_text("binary")
    cli.chmod(0o755)
    monkeypatch.setattr(tailscale, "SYSTEM_CLI", cli)
    payload = {"BackendState": "Running", "Self": {"HostName": "haku", "DNSName": "haku.tailnet.ts.net.", "TailscaleIPs": ["100.64.0.8"], "Tags": ["tag:arcade"]}}

    result = tailscale.status(run=lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(payload)))

    assert result == {"installed": True, "state": "Running", "ip": "100.64.0.8", "name": "haku", "dns_name": "haku.tailnet.ts.net.", "tags": ["tag:arcade"], "login_url": ""}


def test_userdata_cli_must_be_owned_nonwritable_and_is_executed_by_fd(monkeypatch, tmp_path: Path) -> None:
    cli = tmp_path / "tailscale"
    cli.write_text("binary")
    cli.chmod(0o755)
    monkeypatch.setattr(tailscale, "SYSTEM_CLI", tmp_path / "missing")
    monkeypatch.setattr(tailscale, "MANAGED_CLI", tmp_path / "managed/tailscale")
    monkeypatch.setattr(tailscale, "MANAGED_DAEMON", tmp_path / "tailscaled")
    monkeypatch.setattr(tailscale, "_trusted_candidates", lambda: (cli,))
    seen = {}

    def run(command, **kwargs):
        seen.update(command=command, kwargs=kwargs)
        return SimpleNamespace(returncode=0, stdout='{"BackendState":"Running","Self":{"TailscaleIPs":["100.64.0.9"]}}')

    assert tailscale.status(run=run)["ip"] == "100.64.0.9"
    assert seen["command"][0].startswith("/proc/self/fd/")
    assert len(seen["kwargs"]["pass_fds"]) == 1

    cli.chmod(0o777)
    assert tailscale.cli_path() is None


def test_install_uses_only_pinned_version_and_digest(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "control-freak/tailscale"
    root.parent.mkdir(parents=True, mode=0o700)
    root.parent.chmod(0o700)
    monkeypatch.setattr(tailscale, "SYSTEM_CLI", tmp_path / "missing")
    monkeypatch.setattr(tailscale, "MANAGED_ROOT", root)
    monkeypatch.setattr(tailscale, "MANAGED_CLI", root / "tailscale")
    monkeypatch.setattr(tailscale, "MANAGED_DAEMON", root / "tailscaled")
    monkeypatch.setattr(tailscale.platform, "machine", lambda: "x86_64")
    seen = []
    monkeypatch.setattr(tailscale, "_download", lambda url, _limit: seen.append(url) or b"wrong")

    with pytest.raises(RuntimeError, match="checksum"):
        tailscale.install()
    assert seen == [f"{tailscale.PACKAGE_ROOT}tailscale_{tailscale.PINNED_VERSION}_amd64.tgz"]


def test_all_embedded_archive_pins_are_complete_sha256_values() -> None:
    assert tailscale.PINNED_SHA256 == {
        "amd64": "e56693ff74a64f2591b7e819c280635a100aae1ddfb0ef058fcd052b7cd8d16c",
        "arm64": "d6bed2720310b328b861f943d7b4016c5358a9bad60575eb51e8143b79068484",
        "arm": "1c753fef45d497491081db37552b7a2a42c7932292743bf6936cb1a42b6bceb0",
    }
    assert all(tailscale.SHA256.fullmatch(value) for value in tailscale.PINNED_SHA256.values())


def test_trusted_candidates_recognize_batocera_userdata_tailscale_path() -> None:
    batocera_path = Path("/userdata/system/tailscale/bin/tailscale")
    assert batocera_path in tailscale.EXTERNAL_CLI_CANDIDATES
    assert batocera_path in tailscale._trusted_candidates()


def test_install_recognizes_existing_batocera_userdata_tailscale(monkeypatch, tmp_path: Path) -> None:
    root, _service = managed_paths(monkeypatch, tmp_path)
    cli = tmp_path / "userdata-tailscale"
    cli.write_text("binary")
    cli.chmod(0o755)
    monkeypatch.setattr(tailscale, "EXTERNAL_CLI_CANDIDATES", (tailscale.SYSTEM_CLI, tmp_path / "also-missing", cli))
    called = []
    monkeypatch.setattr(tailscale, "_download", lambda *_args, **_kwargs: called.append("download") or b"")

    result = tailscale.install(run=lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout="{}"))

    assert result["installed"] is True
    assert called == []
    assert not root.exists()


def test_setup_rejects_shell_metacharacters_before_command_execution(monkeypatch, tmp_path: Path) -> None:
    cli = tmp_path / "tailscale"
    cli.write_text("binary")
    cli.chmod(0o755)
    monkeypatch.setattr(tailscale, "SYSTEM_CLI", cli)
    called = []

    with pytest.raises(ValueError):
        tailscale.setup("cabinet;reboot", run=lambda *args, **kwargs: called.append((args, kwargs)))
    with pytest.raises(ValueError):
        tailscale.setup("cabinet", "tag:ok,$bad", run=lambda *args, **kwargs: called.append((args, kwargs)))
    assert called == []


def test_install_verifies_archive_and_creates_managed_service(monkeypatch, tmp_path: Path) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    archive = archive_bytes()
    monkeypatch.setitem(tailscale.PINNED_SHA256, "amd64", hashlib.sha256(archive).hexdigest())
    monkeypatch.setattr(tailscale, "_download", lambda _url, _limit: archive)
    runner = ServiceRunner(service)

    result = tailscale.install(run=runner)

    assert result["installed"] is True
    assert (root / "tailscale").stat().st_mode & 0o777 == 0o755
    manifest = json.loads((root / "install.json").read_text())
    assert manifest["tailscale_version"] == tailscale.PINNED_VERSION
    assert manifest["archive_sha256"] == hashlib.sha256(archive).hexdigest()
    assert service.read_text() == tailscale.SERVICE_TEXT
    assert runner.enabled and runner.running


def test_exact_predecessor_service_migrates_and_retry_is_safe(monkeypatch, tmp_path: Path) -> None:
    _root, service = managed_paths(monkeypatch, tmp_path)
    service.write_text(tailscale.LEGACY_SERVICE_TEXT)
    service.chmod(0o755)
    runner = ServiceRunner(service, enabled=True, running=True)
    runner.fail["start"] = 1

    with pytest.raises(RuntimeError, match="start"):
        tailscale._install_service(run=runner)
    assert service.read_text() == tailscale.LEGACY_SERVICE_TEXT
    assert (runner.enabled, runner.running) == (True, True)

    tailscale._install_service(run=runner)
    assert service.read_text() == tailscale.SERVICE_TEXT
    assert (runner.enabled, runner.running) == (True, True)


def test_service_setup_reports_compensation_failure(monkeypatch, tmp_path: Path) -> None:
    _root, service = managed_paths(monkeypatch, tmp_path)
    service.write_text(tailscale.LEGACY_SERVICE_TEXT)
    service.chmod(0o755)
    runner = ServiceRunner(service, enabled=True, running=True)
    runner.fail["start"] = 2

    with pytest.raises(RuntimeError, match="prior state could not be restored"):
        tailscale._install_service(run=runner)
    assert service.read_text() == tailscale.LEGACY_SERVICE_TEXT


def test_failed_start_restores_disabled_stopped_service(monkeypatch, tmp_path: Path) -> None:
    _root, service = managed_paths(monkeypatch, tmp_path)
    service.write_text(tailscale.LEGACY_SERVICE_TEXT)
    service.chmod(0o755)
    runner = ServiceRunner(service, enabled=False, running=False)
    runner.fail["start"] = 1

    with pytest.raises(RuntimeError, match="start"):
        tailscale._install_service(run=runner)
    assert service.read_text() == tailscale.LEGACY_SERVICE_TEXT
    assert (runner.enabled, runner.running) == (False, False)


def _write_managed_manifest(root: Path, version: str, archive_sha256: str, *, architecture: str = "amd64") -> None:
    files = {}
    for name in ("tailscale", "tailscaled"):
        path = root / name
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (root / "install.json").write_text(json.dumps({
        "version": 1, "tailscale_version": version, "architecture": architecture,
        "archive_sha256": archive_sha256, "files": files,
    }, sort_keys=True) + "\n")
    (root / "install.json").chmod(0o600)


def test_known_manifest_version_is_atomically_upgraded(monkeypatch, tmp_path: Path) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    root.mkdir(mode=0o755)
    for name in ("tailscale", "tailscaled"):
        (root / name).write_bytes(b"old-known")
        (root / name).chmod(0o755)
    (root / "state").mkdir(mode=0o700)
    (root / "state/session").write_text("preserved")
    (root / "state/session").chmod(0o600)
    old_archive = "1" * 64
    monkeypatch.setitem(tailscale.PINNED_RELEASES, "1.0.0", {"amd64": old_archive})
    _write_managed_manifest(root, "1.0.0", old_archive)
    service.write_text(tailscale.SERVICE_TEXT)
    service.chmod(0o755)
    archive = archive_bytes(b"new-pinned")
    monkeypatch.setitem(tailscale.PINNED_SHA256, "amd64", hashlib.sha256(archive).hexdigest())
    monkeypatch.setattr(tailscale, "_download", lambda *_args: archive)
    runner = ServiceRunner(service, enabled=True, running=True)

    tailscale.install(run=runner)

    assert (root / "tailscale").read_bytes() == b"new-pinned"
    assert (root / "state/session").read_text() == "preserved"
    assert json.loads((root / "install.json").read_text())["tailscale_version"] == tailscale.PINNED_VERSION


def test_upgrade_journal_is_durable_before_daemon_stop_and_tracks_all_phases(monkeypatch, tmp_path: Path) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    root.mkdir(mode=0o755)
    for name in ("tailscale", "tailscaled"):
        (root / name).write_bytes(b"old-known")
        (root / name).chmod(0o755)
    old_archive = "9" * 64
    monkeypatch.setitem(tailscale.PINNED_RELEASES, "1.0.0", {"amd64": old_archive})
    _write_managed_manifest(root, "1.0.0", old_archive)
    service.write_text(tailscale.SERVICE_TEXT)
    service.chmod(0o755)
    archive = archive_bytes(b"new-pinned")
    monkeypatch.setitem(tailscale.PINNED_SHA256, "amd64", hashlib.sha256(archive).hexdigest())
    monkeypatch.setattr(tailscale, "_download", lambda *_args: archive)
    runner = ServiceRunner(service, enabled=True, running=True)
    write_journal = tailscale._write_upgrade_journal
    service_action = tailscale._service_action
    mkdir = os.mkdir
    events = []

    def record_journal(parent_fd, journal, phase):
        value = write_journal(parent_fd, journal, phase)
        events.append(("phase", phase))
        return value

    def record_action(action, *, run):
        if action == "stop":
            value = json.loads((root.parent / tailscale.UPGRADE_JOURNAL).read_text())
            assert value["phase"] == "prepared"
        events.append(("action", action))
        return service_action(action, run=run)

    def record_mkdir(path, mode=0o777, *, dir_fd=None):
        if isinstance(path, str) and path.startswith(".tailscale-install-"):
            value = json.loads((root.parent / tailscale.UPGRADE_JOURNAL).read_text())
            assert value["phase"] == "prepared" and value["staging"] == path
            events.append(("mkdir", path))
        return mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(tailscale, "_write_upgrade_journal", record_journal)
    monkeypatch.setattr(tailscale, "_service_action", record_action)
    monkeypatch.setattr(tailscale.os, "mkdir", record_mkdir)
    tailscale.install(run=runner)

    phases = [value for kind, value in events if kind == "phase"]
    assert phases == ["prepared", "service-stopped", "payload-ready", "old-renamed", "new-renamed", "verified", "completed"]
    assert events.index(("phase", "prepared")) < events.index(("action", "stop"))
    assert events.index(("phase", "prepared")) < next(index for index, event in enumerate(events) if event[0] == "mkdir")
    assert not (root.parent / tailscale.UPGRADE_JOURNAL).exists()


def test_exact_pre_manifest_layout_is_migrated_only_with_legacy_service(monkeypatch, tmp_path: Path) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    root.mkdir(mode=0o755)
    for name in ("tailscale", "tailscaled"):
        (root / name).write_bytes(b"pre-manifest")
        (root / name).chmod(0o755)
    service.write_text(tailscale.LEGACY_SERVICE_TEXT)
    service.chmod(0o755)
    archive = archive_bytes(b"new-pinned")
    monkeypatch.setitem(tailscale.PINNED_SHA256, "amd64", hashlib.sha256(archive).hexdigest())
    monkeypatch.setattr(tailscale, "_download", lambda *_args: archive)
    runner = ServiceRunner(service, enabled=False, running=False)

    tailscale.install(run=runner)

    assert (root / "tailscale").read_bytes() == b"new-pinned"
    assert service.read_text() == tailscale.SERVICE_TEXT
    assert (runner.enabled, runner.running) == (True, True)


@pytest.mark.parametrize("condition", ["tampered", "missing", "architecture"])
def test_unknown_or_tampered_managed_install_is_refused(monkeypatch, tmp_path: Path, condition: str) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    root.mkdir(mode=0o755)
    for name in ("tailscale", "tailscaled"):
        (root / name).write_bytes(b"managed")
        (root / name).chmod(0o755)
    service.write_text(tailscale.SERVICE_TEXT)
    service.chmod(0o755)
    if condition != "missing":
        _write_managed_manifest(root, tailscale.PINNED_VERSION, tailscale.PINNED_SHA256["amd64"], architecture="arm64" if condition == "architecture" else "amd64")
    if condition == "tampered":
        (root / "tailscale").write_bytes(b"tampered")

    with pytest.raises(RuntimeError, match="unknown managed"):
        tailscale.install(run=ServiceRunner(service))


def test_partial_managed_upgrade_restores_previous_layout(monkeypatch, tmp_path: Path) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    root.mkdir(mode=0o755)
    for name in ("tailscale", "tailscaled"):
        (root / name).write_bytes(b"old-known")
        (root / name).chmod(0o755)
    old_archive = "2" * 64
    monkeypatch.setitem(tailscale.PINNED_RELEASES, "1.0.0", {"amd64": old_archive})
    _write_managed_manifest(root, "1.0.0", old_archive)
    service.write_text(tailscale.SERVICE_TEXT)
    service.chmod(0o755)
    archive = archive_bytes(b"new-pinned")
    monkeypatch.setitem(tailscale.PINNED_SHA256, "amd64", hashlib.sha256(archive).hexdigest())
    monkeypatch.setattr(tailscale, "_download", lambda *_args: archive)
    monkeypatch.setattr(tailscale, "_install_service", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("start failed")))

    with pytest.raises(RuntimeError, match="start failed"):
        tailscale.install(run=ServiceRunner(service))

    assert (root / "tailscale").read_bytes() == b"old-known"
    assert json.loads((root / "install.json").read_text())["tailscale_version"] == "1.0.0"


def test_interrupted_managed_upgrade_journal_restores_backup(monkeypatch, tmp_path: Path) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    root.mkdir(mode=0o755)
    for name in ("tailscale", "tailscaled"):
        (root / name).write_bytes(b"new")
        (root / name).chmod(0o755)
    _write_managed_manifest(root, tailscale.PINNED_VERSION, tailscale.PINNED_SHA256["amd64"])
    backup = root.with_name(".tailscale-backup-deadbeef")
    backup.mkdir(mode=0o755)
    for name in ("tailscale", "tailscaled"):
        (backup / name).write_bytes(b"old")
        (backup / name).chmod(0o755)
    old_archive = "4" * 64
    monkeypatch.setitem(tailscale.PINNED_RELEASES, "1.0.0", {"amd64": old_archive})
    original_root = tailscale.MANAGED_ROOT
    monkeypatch.setattr(tailscale, "MANAGED_ROOT", backup)
    monkeypatch.setattr(tailscale, "MANAGED_CLI", backup / "tailscale")
    monkeypatch.setattr(tailscale, "MANAGED_DAEMON", backup / "tailscaled")
    monkeypatch.setattr(tailscale, "MANAGED_MANIFEST", backup / "install.json")
    _write_managed_manifest(backup, "1.0.0", old_archive)
    monkeypatch.setattr(tailscale, "MANAGED_ROOT", original_root)
    monkeypatch.setattr(tailscale, "MANAGED_CLI", original_root / "tailscale")
    monkeypatch.setattr(tailscale, "MANAGED_DAEMON", original_root / "tailscaled")
    monkeypatch.setattr(tailscale, "MANAGED_MANIFEST", original_root / "install.json")
    staging = root.with_name(".tailscale-install-deadbeef")
    staging.mkdir(mode=0o700)
    service.write_text(tailscale.SERVICE_TEXT)
    service.chmod(0o755)
    runner = ServiceRunner(service, enabled=False, running=False)
    (root.parent / tailscale.UPGRADE_JOURNAL).write_text(json.dumps({
        "version": 1, "phase": "new-renamed", "backup": backup.name, "staging": staging.name,
        "service": True, "enabled": False, "running": True,
    }) + "\n")
    (root.parent / tailscale.UPGRADE_JOURNAL).chmod(0o600)

    parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        tailscale._recover_managed_upgrade(parent_fd, run=runner)
    finally:
        os.close(parent_fd)
    assert (root / "tailscale").read_bytes() == b"old"
    assert not backup.exists() and not staging.exists()
    assert not (root.parent / tailscale.UPGRADE_JOURNAL).exists()
    assert (runner.enabled, runner.running) == (False, True)


@pytest.mark.parametrize("phase", ["prepared", "service-stopped", "payload-ready", "old-renamed", "new-renamed", "verified", "restoring"])
def test_upgrade_recovery_restores_every_interrupted_phase(monkeypatch, tmp_path: Path, phase: str) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    backup = root.with_name(".tailscale-backup-deadbeef")
    staging = root.with_name(".tailscale-install-deadbeef")
    staging.mkdir(mode=0o700)
    if phase in {"old-renamed", "new-renamed", "verified"}:
        backup.mkdir(mode=0o755)
        (backup / "identity").write_text("old")
    else:
        root.mkdir(mode=0o755)
        (root / "identity").write_text("old")
    if phase in {"new-renamed", "verified"}:
        root.mkdir(mode=0o755)
        (root / "identity").write_text("new")
    service.write_text(tailscale.SERVICE_TEXT)
    service.chmod(0o755)
    runner = ServiceRunner(service, enabled=True, running=False)
    (root.parent / tailscale.UPGRADE_JOURNAL).write_text(json.dumps({
        "version": 1, "phase": phase, "backup": backup.name, "staging": staging.name,
        "service": True, "enabled": False, "running": True,
    }) + "\n")
    (root.parent / tailscale.UPGRADE_JOURNAL).chmod(0o600)

    parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        tailscale._recover_managed_upgrade(parent_fd, run=runner)
        tailscale._recover_managed_upgrade(parent_fd, run=runner)
    finally:
        os.close(parent_fd)

    assert (root / "identity").read_text() == "old"
    assert not backup.exists() and not staging.exists()
    assert (runner.enabled, runner.running) == (False, True)


def test_completed_upgrade_recovery_is_idempotent_after_journal_unlink_failure(monkeypatch, tmp_path: Path) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    root.mkdir(mode=0o755)
    for name in ("tailscale", "tailscaled"):
        (root / name).write_bytes(b"new")
        (root / name).chmod(0o755)
    _write_managed_manifest(root, tailscale.PINNED_VERSION, tailscale.PINNED_SHA256["amd64"])
    backup = root.with_name(".tailscale-backup-deadbeef")
    backup.mkdir(mode=0o755)
    staging = root.with_name(".tailscale-install-deadbeef")
    staging.mkdir(mode=0o700)
    service.write_text(tailscale.SERVICE_TEXT)
    service.chmod(0o755)
    runner = ServiceRunner(service)
    journal_path = root.parent / tailscale.UPGRADE_JOURNAL
    journal_path.write_text(json.dumps({
        "version": 1, "phase": "completed", "backup": backup.name, "staging": staging.name,
        "service": True, "enabled": False, "running": False,
    }) + "\n")
    journal_path.chmod(0o600)
    unlink = os.unlink
    failed = False

    def interrupt_unlink(path, *args, **kwargs):
        nonlocal failed
        if path == tailscale.UPGRADE_JOURNAL and not failed:
            failed = True
            raise OSError("simulated power loss")
        return unlink(path, *args, **kwargs)

    parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        monkeypatch.setattr(tailscale.os, "unlink", interrupt_unlink)
        with pytest.raises(OSError, match="power loss"):
            tailscale._recover_managed_upgrade(parent_fd, run=runner)
        monkeypatch.setattr(tailscale.os, "unlink", unlink)
        tailscale._recover_managed_upgrade(parent_fd, run=runner)
    finally:
        os.close(parent_fd)

    assert (root / "tailscale").read_bytes() == b"new"
    assert not backup.exists() and not staging.exists() and not journal_path.exists()
    assert (runner.enabled, runner.running) == (True, True)


@pytest.mark.parametrize("boundary", ["journal-before-quarantine", "quarantine-rename", "before-restore-rename", "restore-rename", "staging-cleanup", "before-failed-cleanup", "failed-cleanup"])
def test_two_crash_upgrade_recovery_leaves_no_orphan(monkeypatch, tmp_path: Path, boundary: str) -> None:
    root, service = managed_paths(monkeypatch, tmp_path)
    root.mkdir(mode=0o755)
    (root / "identity").write_text("new")
    backup = root.with_name(".tailscale-backup-deadbeef")
    backup.mkdir(mode=0o755)
    (backup / "identity").write_text("old")
    (backup / "state").mkdir(mode=0o700)
    (backup / "state/session").write_text("old-state")
    staging = root.with_name(".tailscale-install-deadbeef")
    staging.mkdir(mode=0o700)
    failed = root.with_name(".tailscale-failed-deadbeef")
    service.write_text(tailscale.SERVICE_TEXT)
    service.chmod(0o755)
    runner = ServiceRunner(service, enabled=True, running=False)
    journal_path = root.parent / tailscale.UPGRADE_JOURNAL
    journal_path.write_text(json.dumps({
        "version": 2, "phase": "new-renamed", "backup": backup.name,
        "staging": staging.name, "failed": failed.name,
        "service": True, "enabled": False, "running": True,
    }) + "\n")
    journal_path.chmod(0o600)
    write_journal = tailscale._write_upgrade_journal
    rename = os.rename
    remove = tailscale._remove_upgrade_path

    def interrupt_journal(parent_fd, journal, phase):
        if boundary == "journal-before-quarantine" and phase == "quarantining":
            write_journal(parent_fd, journal, phase)
            raise KeyboardInterrupt
        return write_journal(parent_fd, journal, phase)

    def interrupt_rename(source, destination, *args, **kwargs):
        if boundary == "quarantine-rename" and source == root.name:
            rename(source, destination, *args, **kwargs)
            raise KeyboardInterrupt
        if boundary == "before-restore-rename" and source == backup.name:
            raise KeyboardInterrupt
        if boundary == "restore-rename" and source == backup.name:
            rename(source, destination, *args, **kwargs)
            raise KeyboardInterrupt
        return rename(source, destination, *args, **kwargs)

    def interrupt_remove(parent_fd, name):
        if boundary == "before-failed-cleanup" and name == failed.name:
            raise KeyboardInterrupt
        remove(parent_fd, name)
        if boundary == "staging-cleanup" and name == staging.name:
            raise KeyboardInterrupt
        if boundary == "failed-cleanup" and name == failed.name:
            raise KeyboardInterrupt

    monkeypatch.setattr(tailscale, "_write_upgrade_journal", interrupt_journal)
    monkeypatch.setattr(tailscale.os, "rename", interrupt_rename)
    monkeypatch.setattr(tailscale, "_remove_upgrade_path", interrupt_remove)
    parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(KeyboardInterrupt):
            tailscale._recover_managed_upgrade(parent_fd, run=runner)
        monkeypatch.setattr(tailscale, "_write_upgrade_journal", write_journal)
        monkeypatch.setattr(tailscale.os, "rename", rename)
        monkeypatch.setattr(tailscale, "_remove_upgrade_path", remove)
        tailscale._recover_managed_upgrade(parent_fd, run=runner)
        tailscale._recover_managed_upgrade(parent_fd, run=runner)
    finally:
        os.close(parent_fd)

    assert (root / "identity").read_text() == "old"
    assert (root / "state/session").read_text() == "old-state"
    assert (runner.enabled, runner.running) == (False, True)
    assert not journal_path.exists()
    assert not any(tailscale.UPGRADE_NAME.fullmatch(path.name) for path in root.parent.iterdir())


def test_prejournal_orphans_are_cleaned_with_count_and_size_bounds(monkeypatch, tmp_path: Path) -> None:
    root, _service = managed_paths(monkeypatch, tmp_path)
    staging = root.with_name(".tailscale-install-deadbeef")
    staging.mkdir(mode=0o700)
    (staging / "partial").write_bytes(b"partial")
    failed = root.with_name(".tailscale-failed-deadbeef")
    failed.mkdir(mode=0o700)
    parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        tailscale._recover_managed_upgrade(parent_fd)
        assert not staging.exists() and not failed.exists()

        staging.mkdir(mode=0o700)
        failed.mkdir(mode=0o700)
        monkeypatch.setattr(tailscale, "MAX_RECOVERY_ARTIFACTS", 1)
        with pytest.raises(RuntimeError, match="Too many"):
            tailscale._recover_managed_upgrade(parent_fd)
        monkeypatch.setattr(tailscale, "MAX_RECOVERY_ARTIFACTS", 8)
        failed.rmdir()
        (staging / "partial").write_bytes(b"x")
        monkeypatch.setattr(tailscale, "MAX_RECOVERY_BYTES", 0)
        with pytest.raises(RuntimeError, match="too large"):
            tailscale._recover_managed_upgrade(parent_fd)
    finally:
        os.close(parent_fd)


def state_copy_paths(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    tmp_path.chmod(0o700)
    root, _service = managed_paths(monkeypatch, tmp_path)
    state = root / "state"
    state.mkdir(parents=True, mode=0o700)
    root.chmod(0o755)
    state.chmod(0o700)
    staging = tmp_path / "staging"
    staging.mkdir(mode=0o700)
    return state, staging / "state"


def test_managed_state_copy_is_bounded_fd_relative_and_preserves_modes(monkeypatch, tmp_path: Path) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    (state / "nested").mkdir(mode=0o700)
    (state / "nested/value").write_bytes(b"session")
    (state / "nested/value").chmod(0o600)

    tailscale._copy_managed_state(destination)

    assert (destination / "nested/value").read_bytes() == b"session"
    assert destination.stat().st_mode & 0o777 == 0o700
    assert (destination / "nested/value").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("mode", [0o720, 0o702, 0o1777])
def test_managed_state_copy_rejects_writable_or_sticky_state_root(monkeypatch, tmp_path: Path, mode: int) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    state.chmod(mode)

    with pytest.raises((RuntimeError, PermissionError), match="state root|parent"):
        tailscale._copy_managed_state(destination)


def test_managed_state_copy_rejects_state_root_owner_mismatch(monkeypatch, tmp_path: Path) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    info = state.lstat()
    mismatched = SimpleNamespace(
        st_dev=info.st_dev, st_ino=info.st_ino, st_mode=info.st_mode,
        st_uid=info.st_uid + 1, st_gid=info.st_gid, st_nlink=info.st_nlink,
        st_size=info.st_size, st_mtime_ns=info.st_mtime_ns, st_ctime_ns=info.st_ctime_ns,
    )
    lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda path: mismatched if path == state else lstat(path))

    with pytest.raises(RuntimeError, match="state root"):
        tailscale._copy_managed_state(destination)


def test_managed_state_copy_accepts_privileged_0700_state_root(monkeypatch, tmp_path: Path) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    state.chmod(0o700)
    (state / "value").write_bytes(b"valid")
    (state / "value").chmod(0o600)

    tailscale._copy_managed_state(destination)

    assert (destination / "value").read_bytes() == b"valid"


@pytest.mark.parametrize("limit", ["depth", "entries", "file", "total", "capacity"])
def test_managed_state_copy_enforces_every_resource_limit(monkeypatch, tmp_path: Path, limit: str) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    if limit == "depth":
        monkeypatch.setattr(tailscale, "MAX_STATE_DEPTH", 1)
        (state / "one").mkdir(mode=0o700)
        (state / "one/two").write_bytes(b"x")
        (state / "one/two").chmod(0o600)
    elif limit == "entries":
        monkeypatch.setattr(tailscale, "MAX_STATE_ENTRIES", 1)
        for name in ("one", "two"):
            (state / name).write_bytes(b"x")
            (state / name).chmod(0o600)
    elif limit == "file":
        monkeypatch.setattr(tailscale, "MAX_STATE_FILE", 1)
        (state / "large").write_bytes(b"xx")
        (state / "large").chmod(0o600)
    elif limit == "total":
        monkeypatch.setattr(tailscale, "MAX_STATE_TOTAL", 3)
        for name in ("one", "two"):
            (state / name).write_bytes(b"xx")
            (state / name).chmod(0o600)
    else:
        (state / "value").write_bytes(b"x")
        (state / "value").chmod(0o600)
        monkeypatch.setattr(tailscale, "_available_capacity", lambda _path: 0)

    with pytest.raises(RuntimeError):
        tailscale._copy_managed_state(destination)


def test_managed_state_copy_rejects_sparse_oversize_and_hard_links(monkeypatch, tmp_path: Path) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    sparse = state / "sparse"
    sparse.touch(mode=0o600)
    os.truncate(sparse, tailscale.MAX_STATE_FILE + 1)
    with pytest.raises(RuntimeError, match="too large"):
        tailscale._copy_managed_state(destination)

    sparse.unlink()
    original = state / "original"
    original.write_bytes(b"x")
    original.chmod(0o600)
    os.link(original, state / "linked")
    with pytest.raises(RuntimeError, match="hard link"):
        tailscale._copy_managed_state(destination)


@pytest.mark.parametrize("entry_type", ["symlink", "fifo", "socket"])
def test_managed_state_copy_rejects_unsupported_entry_types(monkeypatch, tmp_path: Path, entry_type: str) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    entry = state / "unsupported"
    connection = None
    short_root = None
    try:
        if entry_type == "symlink":
            entry.symlink_to("missing")
        elif entry_type == "fifo":
            os.mkfifo(entry, 0o600)
        else:
            short_root = Path(tempfile.mkdtemp(prefix="cf-ts-sock-", dir="/tmp"))
            alias = short_root / "state"
            alias.symlink_to(state, target_is_directory=True)
            connection = socket.socket(socket.AF_UNIX)
            connection.bind(str(alias / entry.name))
            assert entry.lstat().st_dev == state.stat().st_dev
        with pytest.raises((RuntimeError, PermissionError)):
            tailscale._copy_managed_state(destination)
    finally:
        if connection is not None:
            connection.close()
        try:
            entry.unlink()
        except FileNotFoundError:
            pass
        if short_root is not None:
            (short_root / "state").unlink()
            short_root.rmdir()


def test_managed_state_copy_rejects_symlinked_state_root(monkeypatch, tmp_path: Path) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    state.rmdir()
    state.symlink_to(tmp_path / "missing")

    with pytest.raises(RuntimeError, match="Unsafe managed Tailscale state"):
        tailscale._copy_managed_state(destination)


def test_managed_state_copy_detects_source_change_during_copy(monkeypatch, tmp_path: Path) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    source = state / "value"
    source.write_bytes(b"before")
    source.chmod(0o600)
    write = tailscale._write_all
    changed = False

    def mutate(fd, data):
        nonlocal changed
        write(fd, data)
        if not changed:
            changed = True
            source.write_bytes(b"after!")
            source.chmod(0o600)

    monkeypatch.setattr(tailscale, "_write_all", mutate)
    with pytest.raises(RuntimeError, match="changed during copy"):
        tailscale._copy_managed_state(destination)


def test_managed_state_copy_detects_state_root_replacement(monkeypatch, tmp_path: Path) -> None:
    state, destination = state_copy_paths(monkeypatch, tmp_path)
    (state / "value").write_bytes(b"before")
    (state / "value").chmod(0o600)
    copy_tree = tailscale._copy_state_tree

    def replace_root(*args, **kwargs):
        copy_tree(*args, **kwargs)
        state.rename(state.with_name("old-state"))
        state.mkdir(mode=0o700)

    monkeypatch.setattr(tailscale, "_copy_state_tree", replace_root)
    with pytest.raises(RuntimeError, match="changed during copy"):
        tailscale._copy_managed_state(destination)
