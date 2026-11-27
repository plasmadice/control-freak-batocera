import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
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
    payload = {"BackendState": "Running", "Self": {"HostName": "haku", "TailscaleIPs": ["100.64.0.8"], "Tags": ["tag:arcade"]}}

    result = tailscale.status(run=lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(payload)))

    assert result == {"installed": True, "state": "Running", "ip": "100.64.0.8", "name": "haku", "tags": ["tag:arcade"], "login_url": ""}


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
    staging.mkdir()
    service.write_text(tailscale.SERVICE_TEXT)
    service.chmod(0o755)
    runner = ServiceRunner(service, enabled=False, running=False)
    (root.parent / tailscale.UPGRADE_JOURNAL).write_text(json.dumps({
        "version": 1, "backup": backup.name, "staging": staging.name,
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
