import hashlib
import io
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest

import control_freak.tailscale as tailscale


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
    monkeypatch.setattr(tailscale, "MANAGED_CLI", cli)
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
    root = tmp_path / "control-freak/tailscale"
    service = tmp_path / "services/control_freak_tailscale"
    missing = tmp_path / "missing"
    monkeypatch.setattr(tailscale, "SYSTEM_CLI", missing)
    monkeypatch.setattr(tailscale, "MANAGED_ROOT", root)
    monkeypatch.setattr(tailscale, "MANAGED_CLI", root / "tailscale")
    monkeypatch.setattr(tailscale, "MANAGED_DAEMON", root / "tailscaled")
    monkeypatch.setattr(tailscale, "SERVICE", service)
    monkeypatch.setattr(tailscale.platform, "machine", lambda: "x86_64")
    root.parent.mkdir(parents=True)
    root.parent.chmod(0o700)
    service.parent.mkdir(parents=True)
    service.parent.chmod(0o700)
    archive_file = io.BytesIO()
    with tarfile.open(fileobj=archive_file, mode="w:gz") as bundle:
        for name in ("tailscale_9.9.9_amd64/tailscale", "tailscale_9.9.9_amd64/tailscaled"):
            info = tarfile.TarInfo(name)
            info.size = 6
            bundle.addfile(info, io.BytesIO(b"binary"))
    archive = archive_file.getvalue()
    monkeypatch.setitem(tailscale.PINNED_SHA256, "amd64", hashlib.sha256(archive).hexdigest())

    commands = []
    monkeypatch.setattr(tailscale, "_download", lambda _url, _limit: archive)

    result = tailscale.install(run=lambda command, **_kwargs: commands.append(command) or SimpleNamespace(returncode=0, stdout="{}", stderr=""))

    assert result["installed"] is True
    assert (root / "tailscale").stat().st_mode & 0o777 == 0o755
    assert service.read_text() == tailscale.SERVICE_TEXT
    assert [command[1] for command in commands[:2]] == ["enable", "start"]
