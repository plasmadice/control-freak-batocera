import hashlib
import io
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest

import control_freak.tailscale as tailscale


def test_status_reports_connected_session(monkeypatch, tmp_path: Path) -> None:
    cli = tmp_path / "tailscale"
    cli.write_text("binary")
    cli.chmod(0o755)
    monkeypatch.setattr(tailscale, "SYSTEM_CLI", cli)
    payload = {"BackendState": "Running", "Self": {"HostName": "haku", "TailscaleIPs": ["100.64.0.8"], "Tags": ["tag:arcade"]}}

    result = tailscale.status(run=lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(payload)))

    assert result == {"installed": True, "state": "Running", "ip": "100.64.0.8", "name": "haku", "tags": ["tag:arcade"], "login_url": ""}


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
    archive_file = io.BytesIO()
    with tarfile.open(fileobj=archive_file, mode="w:gz") as bundle:
        for name in ("tailscale_9.9.9_amd64/tailscale", "tailscale_9.9.9_amd64/tailscaled"):
            info = tarfile.TarInfo(name)
            info.size = 6
            bundle.addfile(info, io.BytesIO(b"binary"))
    archive = archive_file.getvalue()
    checksum = hashlib.sha256(archive).hexdigest().encode()

    def download(url: str, _limit: int) -> bytes:
        if url == tailscale.INDEX:
            return b'<a href="tailscale_9.9.9_amd64.tgz">build</a>'
        return checksum + b"  archive\n" if url.endswith(".sha256") else archive

    commands = []
    monkeypatch.setattr(tailscale, "_download", download)

    result = tailscale.install(run=lambda command, **_kwargs: commands.append(command) or SimpleNamespace(returncode=0, stdout="{}"))

    assert result["installed"] is True
    assert (root / "tailscale").stat().st_mode & 0o777 == 0o755
    assert service.read_text() == tailscale.SERVICE_TEXT
    assert [command[1] for command in commands[:2]] == ["enable", "start"]
