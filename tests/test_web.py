from __future__ import annotations

import http.client
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
from threading import Barrier, Lock, Thread
from typing import Any, cast
from urllib.parse import urlencode

import control_freak.web as web
import pytest
from control_freak.web import BoundedTLSServer, csrf_token, ensure_tls, make_server, read_state, request_allowed, update_state


def test_tls_material_is_persistent_private_and_covers_device_addresses(tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"

    certificate, key = ensure_tls(state_path, ["192.168.1.50", "100.64.0.50"])
    first_key = key.read_bytes()
    certificate2, key2 = ensure_tls(state_path, ["192.168.1.50", "100.64.0.50"])

    assert (certificate2, key2) == (certificate, key)
    assert key.read_bytes() == first_key
    assert key.stat().st_mode & 0o777 == 0o600
    assert certificate.stat().st_mode & 0o777 == 0o600
    details = subprocess.run(
        ["openssl", "x509", "-in", str(certificate), "-noout", "-ext", "subjectAltName"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "IP Address:192.168.1.50" in details
    assert "IP Address:100.64.0.50" in details
    assert "IP Address:127.0.0.1" in details

    ensure_tls(state_path, ["192.168.1.51"])
    assert key.read_bytes() == first_key
    changed_details = subprocess.run(
        ["openssl", "x509", "-in", str(certificate), "-noout", "-ext", "subjectAltName"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "IP Address:192.168.1.51" in changed_details
    assert "IP Address:192.168.1.50" not in changed_details


def test_bounded_tls_server_times_out_raw_clients_before_request_parsing() -> None:
    server = object.__new__(BoundedTLSServer)
    left, right = socket.socketpair()
    server.socket = cast(Any, type("Listener", (), {"accept": lambda self: (left, ("local", 1))})())
    try:
        request, _address = server.get_request()
        assert request.gettimeout() == BoundedTLSServer.request_timeout
    finally:
        left.close()
        right.close()


def test_web_state_rejects_symlinked_parent(tmp_path: Path) -> None:
    redirected = tmp_path / "redirected"
    redirected.mkdir()
    parent = tmp_path / "control-freak"
    parent.symlink_to(redirected, target_is_directory=True)

    with pytest.raises(OSError):
        update_state(parent / "web.json", enabled=True, tailscale=False)

    assert not (redirected / "web.json").exists()


def request(server, path: str, cookie: str = "") -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPSConnection(
        "127.0.0.1", server.server_port, timeout=2, context=ssl._create_unverified_context()
    )
    headers = {"Cookie": cookie} if cookie else {}
    connection.request("GET", path, headers=headers)
    response = connection.getresponse()
    body = response.read()
    result = response.status, {key.lower(): value for key, value in response.getheaders()}, body
    connection.close()
    return result


def post(server, path: str, values: dict[str, str], cookie: str = "") -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPSConnection("127.0.0.1", server.server_port, timeout=2, context=ssl._create_unverified_context())
    body = urlencode(values)
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if cookie:
        headers["Cookie"] = cookie
    connection.request("POST", path, body, headers)
    response = connection.getresponse()
    result = response.status, {key.lower(): value for key, value in response.getheaders()}, response.read()
    connection.close()
    return result


def authenticated(server, state: dict) -> tuple[str, str]:
    status, headers, _body = request(server, f'/pair?token={state["pairing_token"]}')
    assert status == 303
    cookie = headers["set-cookie"].split(";", 1)[0]
    token = cookie.split("=", 1)[1]
    return cookie, csrf_token(token)


def uninstall_operation(body: bytes) -> str:
    match = re.search(rb'name="operation" value="([^"]+)"', body)
    assert match is not None
    return match.group(1).decode()


def test_pin_login_opens_dashboard_without_consuming_pairing_route(tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert state["pin"].isdigit() and len(state["pin"]) == 6
        assert state["pin"] not in state_path.read_text()
        persisted = read_state(state_path)
        assert persisted["pin_kdf"] == web.PIN_KDF
        assert persisted["pin_iterations"] == web.PIN_ITERATIONS
        assert persisted["pin_hash"] != web._credential_hash(persisted["pin_salt"], state["pin"])
        status, headers, _body = post(server, "/login", {"pin": state["pin"]})
        assert status == 303
        assert headers["location"] == "/"
        cookie = headers["set-cookie"].split(";", 1)[0]
        assert request(server, "/", cookie)[0] == 200
        assert request(server, f'/pair?token={state["pairing_token"]}')[0] == 303
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_batocera_settings_are_allowlisted_and_only_visible_after_pin_login(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "batocera.conf"
    config.write_text(
        "#system.timezone=commented\nsystem.timezone=America/New_York\n"
        "audio.bgmusic=0\nupdates.type=<custom>\nwifi.key=never-display-this\n"
    )
    monkeypatch.setattr(web, "BATOCERA_CONFIG", config)
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        login = request(server, "/")[2]
        assert b"America/New_York" not in login
        assert b"saved six-digit PIN" in login and b"Reset Web app PIN" in login
        status, headers, _ = post(server, "/login", {"pin": state["pin"]})
        assert status == 303
        cookie = headers["set-cookie"].split(";", 1)[0]
        status, headers, page = request(server, "/settings", cookie)
        assert status == 200
        assert headers["cache-control"] == "private, no-store"
        assert b'aria-current="page" href="/settings"' in page
        assert b"Batocera settings" in page
        assert b"America/New_York" in page and b"Disabled" in page
        assert b"&lt;custom&gt;" in page and b"<custom>" not in page
        assert b"wifi.key" not in page and b"never-display-this" not in page
        config.unlink()
        config.symlink_to(tmp_path / "missing")
        assert b"Batocera settings are unavailable" in request(server, "/settings", cookie)[2]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_music_workspace_uses_native_profiles_and_requires_authentication(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "userdata"
    active = root / "music-profiles" / "Default"
    other = root / "music-profiles" / "Late night"
    (active / "Album").mkdir(parents=True)
    other.mkdir()
    (root / "music").symlink_to("music-profiles/Default", target_is_directory=True)
    track = active / "Album" / "Midnight & Snow.mp3"
    track.touch()
    (active / "favorites.m3u").write_text(f"#EXTM3U\n{track};Midnight <Snow>\n/var/private.mp3;Do not show\n")
    (active / "Arcade mix.m3u").touch()
    (other / "Quiet.mp3").touch()
    (other / "hidden.mp3").symlink_to(track)
    proc = tmp_path / "proc"
    (proc / "10" / "fd").mkdir(parents=True)
    (proc / "10" / "exe").symlink_to("/usr/bin/emulationstation")
    (proc / "10" / "fd" / "3").symlink_to(track)
    monkeypatch.setattr(web, "USERDATA", root)
    monkeypatch.setattr(web, "MUSIC_PROC", proc, raising=False)
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert b"Midnight" not in request(server, "/music")[2]
        cookie, _ = authenticated(server, state)
        status, headers, page = request(server, "/music", cookie)
        assert status == 200 and headers["cache-control"] == "private, no-store"
        assert b'aria-current="page" href="/music"' in page
        assert b"Now playing" in page and b"Midnight &amp; Snow" in page
        assert b"Midnight &lt;Snow&gt;" in page and b"Arcade mix" in page
        assert b"Do not show" not in page
        status, _, filtered = request(server, "/music?profile=Late+night&q=quiet", cookie)
        assert status == 200 and b"Quiet.mp3" in filtered
        assert b"hidden.mp3" not in filtered
        assert (root / "music").readlink() == Path("music-profiles/Default")
        status, _, profiles = request(server, "/music?view=profiles", cookie)
        assert status == 200 and b"Active on the cabinet" in profiles and b"Late night" in profiles
        assert request(server, "/music?profile=..%2F..%2Fetc", cookie)[0] == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_pin_login_is_rate_limited(tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert post(server, "/login", {"pin": "999999"})[0] == 401
        status, headers, _body = post(server, "/login", {"pin": "999999"})
        assert status == 429
        assert int(headers["retry-after"]) >= 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_login_throttle_persists_across_server_restart(tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    update_state(state_path, enabled=True, tailscale=False)
    for attempt in range(2):
        server = make_server(("127.0.0.1", 0), state_path)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status = post(server, "/login", {"pin": "999999"})[0]
            assert status == (401 if attempt == 0 else 429)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def test_existing_browser_and_pin_survive_service_restart_after_two_days(tmp_path: Path, monkeypatch) -> None:
    state_path = tmp_path / "web.json"
    now = [1_000_000.0]
    monkeypatch.setattr(web.time, "time", lambda: now[0])
    state = update_state(state_path, enabled=True, tailscale=False)
    first = make_server(("127.0.0.1", 0), state_path)
    worker = Thread(target=first.serve_forever, daemon=True)
    worker.start()
    try:
        status, headers, _ = post(first, "/login", {"pin": state["pin"]})
        assert status == 303
        cookie = headers["set-cookie"].split(";", 1)[0]
    finally:
        first.shutdown()
        first.server_close()
        worker.join(timeout=2)
    before = read_state(state_path)
    now[0] += 2 * 24 * 60 * 60
    replacement = make_server(("127.0.0.1", 0), state_path)
    worker = Thread(target=replacement.serve_forever, daemon=True)
    worker.start()
    try:
        status, headers, page = request(replacement, "/", cookie)
        assert status == 200 and b"Authenticated local session" in page
        assert headers["set-cookie"].startswith(cookie + ";")
        for attribute in ("Max-Age=", "Secure", "HttpOnly", "SameSite=Strict"):
            assert attribute in headers["set-cookie"]
        assert read_state(state_path)["pin_hash"] == before["pin_hash"]
        token = cookie.split("=", 1)[1]
        assert post(replacement, "/logout", {"csrf": web.csrf_token(token)}, cookie)[0] == 303
        assert b"Enter the six-digit PIN" in request(replacement, "/", cookie)[2]
        status, headers, _ = post(replacement, "/login", {"pin": state["pin"]})
        assert status == 303 and "Max-Age=" in headers["set-cookie"]
    finally:
        replacement.shutdown()
        replacement.server_close()
        worker.join(timeout=2)


def test_session_idle_expiry_pin_reset_and_logout_revoke_credentials(tmp_path: Path, monkeypatch) -> None:
    state_path = tmp_path / "web.json"
    now = [1000.0]
    monkeypatch.setattr(web.time, "time", lambda: now[0])
    state = update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _status, headers, _body = request(server, f'/pair?token={state["pairing_token"]}')
        cookie = headers["set-cookie"].split(";", 1)[0]
        assert request(server, "/", cookie)[2].find(b"Authenticated local session") >= 0
        now[0] += web.SESSION_IDLE_LIFETIME + 1
        assert b"Enter the six-digit PIN" in request(server, "/", cookie)[2]

        now[0] += 1
        refreshed = update_state(state_path, enabled=True, tailscale=False, rotate_pin=True)
        _status, headers, _body = post(server, "/login", {"pin": refreshed["pin"]})
        cookie = headers["set-cookie"].split(";", 1)[0]
        token = cookie.split("=", 1)[1]
        assert post(server, "/logout", {"csrf": web.csrf_token(token)}, cookie)[0] == 303
        assert read_state(state_path)["session_hash"] == ""
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_pin_reset_revokes_existing_session(tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _status, headers, _body = request(server, f'/pair?token={state["pairing_token"]}')
        cookie = headers["set-cookie"].split(";", 1)[0]
        assert b"Authenticated local session" in request(server, "/", cookie)[2]
        update_state(state_path, enabled=True, tailscale=False, rotate_pin=True)
        assert b"Enter the six-digit PIN" in request(server, "/", cookie)[2]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_session_absolute_expiry_applies_even_when_recently_active(tmp_path: Path, monkeypatch) -> None:
    state_path = tmp_path / "web.json"
    now = [1000.0]
    monkeypatch.setattr(web.time, "time", lambda: now[0])
    state = update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _status, headers, _body = request(server, f'/pair?token={state["pairing_token"]}')
        cookie = headers["set-cookie"].split(";", 1)[0]
        persisted = json.loads(state_path.read_text())
        now[0] += web.SESSION_ABSOLUTE_LIFETIME + 1
        persisted["session_seen"] = now[0]
        state_path.write_text(json.dumps(persisted))
        assert b"Enter the six-digit PIN" in request(server, "/", cookie)[2]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _clock_state(monkeypatch, tmp_path: Path, now: float = 10_000) -> dict:
    boot = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setattr(web, "_boot_identity", lambda: boot)
    monkeypatch.setattr(web.time, "time", lambda: now)
    state_path = tmp_path / "web.json"
    update_state(state_path, enabled=True, tailscale=False)
    state = json.loads(state_path.read_text())
    state.update({
        "session_salt": "a" * 32, "session_hash": "b" * 64,
        "session_created": now, "session_seen": now,
    })
    return state


def test_clock_policy_revokes_credentials_on_reboot_or_unavailable_boot_identity(monkeypatch, tmp_path: Path) -> None:
    state = _clock_state(monkeypatch, tmp_path)
    changed = web._clock_checked(state, now=10_001, boot_id="22222222-2222-4222-8222-222222222222")
    assert changed["session_hash"] == "" and changed["pair_hash"] == ""

    monkeypatch.setattr(web, "_boot_identity", lambda: None)
    unavailable = web._clock_checked(state, now=10_001)
    assert unavailable["session_hash"] == "" and unavailable["pair_hash"] == ""


def test_clock_policy_rejects_rollback_and_future_credential_timestamps(monkeypatch, tmp_path: Path) -> None:
    state = _clock_state(monkeypatch, tmp_path)
    state["last_wall"] = 11_000
    assert web._clock_checked(state, now=10_000, boot_id=state["boot_id"])["session_hash"] == ""

    state = _clock_state(monkeypatch, tmp_path)
    state["session_seen"] = 10_100
    assert web._clock_checked(state, now=10_000, boot_id=state["boot_id"])["session_hash"] == ""
    state = _clock_state(monkeypatch, tmp_path)
    state["pair_expires"] = 10_000 + web.PAIRING_LIFETIME + web.CLOCK_TOLERANCE + 1
    assert web._clock_checked(state, now=10_000, boot_id=state["boot_id"])["pair_hash"] == ""


def test_clock_policy_allows_ordinary_forward_time_and_clamps_throttle(monkeypatch, tmp_path: Path) -> None:
    state = _clock_state(monkeypatch, tmp_path)
    state["login_blocked_until"] = 999_999_999
    checked = web._clock_checked(state, now=10_060, boot_id=state["boot_id"])
    assert checked["session_hash"] == state["session_hash"]
    assert checked["pair_hash"] == state["pair_hash"]
    assert checked["login_blocked_until"] == 10_060 + web.THROTTLE_MAX
    (tmp_path / "web.json").write_text(json.dumps(state))
    monkeypatch.setattr(web.time, "time", lambda: 10_060)
    assert read_state(tmp_path / "web.json")["login_blocked_until"] == 10_060 + web.THROTTLE_MAX


def test_legacy_fast_pin_hash_migrates_after_successful_login(tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    current = update_state(state_path, enabled=True, tailscale=False)
    persisted = read_state(state_path)
    pin = current["pin"]
    legacy = {
        key: value for key, value in persisted.items()
        if key not in {"pin_kdf", "pin_iterations", "session_created", "session_seen", "login_failures", "login_blocked_until"}
    }
    legacy["version"] = 3
    legacy["pin_hash"] = web._credential_hash(legacy["pin_salt"], pin)
    state_path.write_text(json.dumps(legacy))
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert post(server, "/login", {"pin": pin})[0] == 303
        upgraded = read_state(state_path)
        assert upgraded["pin_kdf"] == web.PIN_KDF
        assert upgraded["pin_iterations"] == web.PIN_ITERATIONS
        assert upgraded["pin_hash"] == web._pin_hash(upgraded["pin_salt"], pin)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_tailscale_changes_require_exact_confirmation(monkeypatch, tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    calls = []
    monkeypatch.setattr(web, "setup_tailscale", lambda name, tags: calls.append((name, tags)) or {})
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _status, headers, _body = request(server, f'/pair?token={state["pairing_token"]}')
        cookie = headers["set-cookie"].split(";", 1)[0]
        token = cookie.split("=", 1)[1]
        values = {"csrf": web.csrf_token(token), "name": "cabinet", "tags": "tag:arcade"}
        status, _headers, body = post(server, "/tailscale", values, cookie)
        assert status == 200
        assert b"cabinet" in body and b"tag:arcade" in body
        assert b"disconnect" in body and b"local controller UI" in body
        assert calls == []
        assert post(server, "/tailscale/apply", values, cookie)[0] == 409
        match = re.search(rb'name="confirmation" value="([^"]+)"', body)
        assert match is not None
        values["confirmation"] = match.group(1).decode()
        assert post(server, "/tailscale/apply", values, cookie)[0] == 303
        assert calls == [("cabinet", "tag:arcade")]
        assert post(server, "/tailscale/apply", values, cookie)[0] == 409
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_tailscale_confirmation_cache_is_bounded(monkeypatch, tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _status, headers, _body = request(server, f'/pair?token={state["pairing_token"]}')
        cookie = headers["set-cookie"].split(";", 1)[0]
        token = cookie.split("=", 1)[1]
        values = {"csrf": web.csrf_token(token), "name": "cabinet", "tags": ""}
        for _ in range(70):
            assert post(server, "/tailscale", values, cookie)[0] == 200
        assert len(server.configured_handler.tailscale_confirmations) <= 64
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_pairing_is_one_time_and_session_is_independent_and_hashed(tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, _headers, _body = request(server, "/")
        assert status == 200
        assert b"Enter the six-digit PIN" in _body

        pairing_token = state["pairing_token"]
        persisted = state_path.read_text()
        assert pairing_token not in persisted

        status, headers, _body = request(server, f"/pair?token={pairing_token}")
        assert status == 303
        assert headers["location"] == "/"
        assert "Secure" in headers["set-cookie"]
        assert "HttpOnly" in headers["set-cookie"]
        assert "SameSite=Strict" in headers["set-cookie"]
        session = headers["set-cookie"].split(";", 1)[0]
        assert pairing_token not in session
        assert session.split("=", 1)[1] not in state_path.read_text()

        status, _headers, body = request(server, "/", session)
        assert status == 200
        assert b"Control Freak" in body
        assert b"Web app" in body

        status, _headers, _body = request(server, f"/pair?token={pairing_token}")
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_expired_pairing_credential_is_rejected(tmp_path: Path, monkeypatch) -> None:
    state_path = tmp_path / "web.json"
    monkeypatch.setattr(web.time, "time", lambda: 1000)
    state = update_state(state_path, enabled=True, tailscale=False)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(web.time, "time", lambda: 1000 + web.PAIRING_LIFETIME + 1)
        assert request(server, f"/pair?token={state['pairing_token']}")[0] == 401
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_tailscale_destination_requires_explicit_exposure() -> None:
    state = {"enabled": True, "tailscale": False}
    assert request_allowed("192.168.1.50", state, "100.64.0.50", "192.168.1.50") is True
    assert request_allowed("192.168.1.51", state, "100.64.0.50", "192.168.1.50") is False
    assert request_allowed("100.64.0.50", state, "100.64.0.50", "192.168.1.50") is False
    state["tailscale"] = True
    assert request_allowed("100.64.0.50", state, "100.64.0.50", "192.168.1.50") is True
    assert request_allowed("100.64.0.51", state, "100.64.0.50", "192.168.1.50") is False
    assert request_allowed("100.64.0.50", state, None, "192.168.1.50") is False


def test_managed_or_legacy_tailscale_status_drives_admission_and_tls_san(monkeypatch) -> None:
    monkeypatch.setattr(web, "tailscale_status", lambda: {"ip": "100.64.0.77", "installed": True, "state": "Running"})
    assert web._tailscale_ip() == "100.64.0.77"
    assert request_allowed("100.64.0.77", {"enabled": True, "tailscale": True}, web._tailscale_ip(), "192.168.1.2") is True

def test_tailscale_destination_is_not_accepted_as_lan() -> None:
    state = {"enabled": True, "tailscale": False}

    assert request_allowed("100.64.0.50", state, "100.64.0.50", "100.64.0.50") is False


def test_enabled_state_requires_valid_hashed_credentials(tmp_path: Path) -> None:
    path = tmp_path / "web.json"
    path.write_text('{"enabled":true,"tailscale":false,"token":"","version":1}')

    assert read_state(path)["enabled"] is False


def test_web_state_rejects_boolean_version(tmp_path: Path) -> None:
    path = tmp_path / "web.json"
    path.write_text('{"version":true,"enabled":true,"tailscale":false,"token":"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"}')

    assert read_state(path)["enabled"] is False


def test_authenticated_audio_policy_update_requires_csrf(tmp_path: Path, monkeypatch) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    policy = {"version": 1, "blocked": [], "managed": []}
    monkeypatch.setattr(web, "read_audio_state", lambda: policy)
    monkeypatch.setattr(web, "audio_outputs", lambda: [{"value": "sink-1", "label": "HDMI"}])
    monkeypatch.setattr(web, "set_sink_blocked", lambda sink, blocked: policy.update(blocked=[sink] if blocked else []))
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    status, headers, _body = request(server, f"/pair?token={state['pairing_token']}")
    assert status == 303
    cookie = headers["set-cookie"].split(";", 1)[0]
    try:
        connection = http.client.HTTPSConnection(
            "127.0.0.1", server.server_port, timeout=2, context=ssl._create_unverified_context()
        )
        body = urlencode({"csrf": "wrong", "sink": "sink-1", "blocked": "1"})
        connection.request("POST", "/audio", body, {"Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
        assert connection.getresponse().status == 400
        connection.close()

        connection = http.client.HTTPSConnection(
            "127.0.0.1", server.server_port, timeout=2, context=ssl._create_unverified_context()
        )
        body = urlencode({"csrf": csrf_token(cookie.split("=", 1)[1]), "sink": "sink-1", "blocked": "1"})
        connection.request("POST", "/audio", body, {"Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
        response = connection.getresponse()
        assert response.status == 303
        assert response.getheader("Location") == "/hardware"
        assert policy["blocked"] == ["sink-1"]
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_web_audio_status_separates_policy_from_enforcement(monkeypatch) -> None:
    monkeypatch.setattr(web, "read_audio_state", lambda: {"version": 1, "blocked": ["sink-1"], "managed": []})
    monkeypatch.setattr(web, "audio_outputs", lambda: [{"value": "sink-1", "label": "HDMI"}])

    page = web._page("session", "/hardware")

    assert b"Blocked policy" in page
    assert b"kept muted" not in page


@pytest.mark.parametrize("scope", ["keep", "all"])
def test_web_uninstall_requires_three_confirmations_and_invokes_bound_scope_once(monkeypatch, tmp_path: Path, scope: str) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    calls = []
    monkeypatch.setattr(web, "start_uninstall", lambda selected: calls.append(selected))
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cookie, csrf = authenticated(server, state)
        assert b"three separate confirmations" in request(server, "/maintenance", cookie)[2]
        assert calls == []

        status, _headers, body = post(server, "/uninstall/start", {"csrf": csrf}, cookie)
        assert status == 200 and b"Confirmation 2 of 3" in body
        operation = uninstall_operation(body)
        assert calls == []

        status, _headers, body = post(server, "/uninstall/scope", {"csrf": csrf, "operation": operation, "scope": scope}, cookie)
        assert status == 200 and b"Confirmation 3 of 3" in body
        assert calls == []

        values = {"csrf": csrf, "operation": operation, "scope": scope, "phrase": web.UNINSTALL_PHRASES[scope]}
        assert post(server, "/uninstall/apply", values, cookie)[0] == 202
        assert calls == [scope]
        assert post(server, "/uninstall/apply", values, cookie)[0] == 409
        assert calls == [scope]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_web_uninstall_cancel_scope_change_and_bad_phrase_fail_closed(monkeypatch, tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    calls = []
    monkeypatch.setattr(web, "start_uninstall", lambda selected: calls.append(selected))
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cookie, csrf = authenticated(server, state)
        body = post(server, "/uninstall/start", {"csrf": csrf}, cookie)[2]
        operation = uninstall_operation(body)
        assert post(server, "/uninstall/cancel", {"csrf": csrf, "operation": operation}, cookie)[0] == 303
        assert post(server, "/uninstall/scope", {"csrf": csrf, "operation": operation, "scope": "all"}, cookie)[0] == 409

        body = post(server, "/uninstall/start", {"csrf": csrf}, cookie)[2]
        operation = uninstall_operation(body)
        assert post(server, "/uninstall/scope", {"csrf": csrf, "operation": operation, "scope": "keep"}, cookie)[0] == 200
        changed = {"csrf": csrf, "operation": operation, "scope": "all", "phrase": web.UNINSTALL_PHRASES["all"]}
        assert post(server, "/uninstall/apply", changed, cookie)[0] == 409
        correct = {"csrf": csrf, "operation": operation, "scope": "keep", "phrase": web.UNINSTALL_PHRASES["keep"]}
        assert post(server, "/uninstall/apply", correct, cookie)[0] == 409

        body = post(server, "/uninstall/start", {"csrf": csrf}, cookie)[2]
        operation = uninstall_operation(body)
        assert post(server, "/uninstall/scope", {"csrf": csrf, "operation": operation, "scope": "all"}, cookie)[0] == 200
        bad = {"csrf": csrf, "operation": operation, "scope": "all", "phrase": "remove it"}
        assert post(server, "/uninstall/apply", bad, cookie)[0] == 409
        assert calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_web_uninstall_final_capability_is_atomically_consumed_once(monkeypatch, tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    calls = []
    calls_lock = Lock()

    def launched(scope: str) -> None:
        with calls_lock:
            calls.append(scope)

    monkeypatch.setattr(web, "start_uninstall", launched)
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cookie, csrf = authenticated(server, state)
        operation = uninstall_operation(post(server, "/uninstall/start", {"csrf": csrf}, cookie)[2])
        assert post(
            server,
            "/uninstall/scope",
            {"csrf": csrf, "operation": operation, "scope": "all"},
            cookie,
        )[0] == 200

        class TwoRequestLock:
            def __init__(self) -> None:
                self.lock = Lock()
                self.count_lock = Lock()
                self.barrier = Barrier(2)
                self.count = 0

            def __enter__(self):
                with self.count_lock:
                    self.count += 1
                    rendezvous = self.count <= 2
                if rendezvous:
                    self.barrier.wait(timeout=2)
                self.lock.acquire()
                return self

            def __exit__(self, *_args) -> None:
                self.lock.release()

        cast(Any, server.configured_handler).confirmation_lock = TwoRequestLock()
        values = {
            "csrf": csrf,
            "operation": operation,
            "scope": "all",
            "phrase": web.UNINSTALL_PHRASES["all"],
        }
        statuses: list[int] = []
        status_lock = Lock()

        def submit() -> None:
            status = post(server, "/uninstall/apply", values, cookie)[0]
            with status_lock:
                statuses.append(status)

        clients = [Thread(target=submit), Thread(target=submit)]
        for client in clients:
            client.start()
        for client in clients:
            client.join(timeout=3)

        assert sorted(statuses) == [202, 409]
        assert calls == ["all"]
        assert post(server, "/uninstall/apply", values, cookie)[0] == 409
        assert calls == ["all"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("csrf_value", ["", "wrong"])
def test_web_uninstall_bad_final_csrf_consumes_operation(monkeypatch, tmp_path: Path, csrf_value: str) -> None:
    state_path = tmp_path / "web.json"
    state = update_state(state_path, enabled=True, tailscale=False)
    calls = []
    monkeypatch.setattr(web, "start_uninstall", lambda selected: calls.append(selected))
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cookie, csrf = authenticated(server, state)
        operation = uninstall_operation(post(server, "/uninstall/start", {"csrf": csrf}, cookie)[2])
        assert post(
            server,
            "/uninstall/scope",
            {"csrf": csrf, "operation": operation, "scope": "keep"},
            cookie,
        )[0] == 200
        values = {
            "csrf": csrf_value,
            "operation": operation,
            "scope": "keep",
            "phrase": web.UNINSTALL_PHRASES["keep"],
        }
        assert post(server, "/uninstall/apply", values, cookie)[0] == 400
        values["csrf"] = csrf
        assert post(server, "/uninstall/apply", values, cookie)[0] == 409
        assert calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_web_uninstall_is_csrf_session_expiry_and_restart_bound(monkeypatch, tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    now = [1000.0]
    monkeypatch.setattr(web.time, "time", lambda: now[0])
    state = update_state(state_path, enabled=True, tailscale=False)
    calls = []
    monkeypatch.setattr(web, "start_uninstall", lambda selected: calls.append(selected))
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cookie, csrf = authenticated(server, state)
    try:
        assert post(server, "/uninstall/start", {"csrf": "wrong"}, cookie)[0] == 400
        body = post(server, "/uninstall/start", {"csrf": csrf}, cookie)[2]
        operation = uninstall_operation(body)
        now[0] += web.UNINSTALL_CONFIRMATION_LIFETIME + 1
        assert post(server, "/uninstall/scope", {"csrf": csrf, "operation": operation, "scope": "keep"}, cookie)[0] == 409

        now[0] += 1
        body = post(server, "/uninstall/start", {"csrf": csrf}, cookie)[2]
        operation = uninstall_operation(body)
        refreshed = update_state(state_path, enabled=True, tailscale=False, rotate_pin=True)
        assert post(server, "/uninstall/scope", {"csrf": csrf, "operation": operation, "scope": "keep"}, cookie)[0] == 401
        assert calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_web_uninstall_clock_rollback_and_logout_invalidate_pending_operation(monkeypatch, tmp_path: Path) -> None:
    state_path = tmp_path / "web.json"
    now = [10_000.0]
    monkeypatch.setattr(web.time, "time", lambda: now[0])
    state = update_state(state_path, enabled=True, tailscale=False)
    calls = []
    monkeypatch.setattr(web, "start_uninstall", lambda selected: calls.append(selected))
    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cookie, csrf = authenticated(server, state)
        operation = uninstall_operation(post(server, "/uninstall/start", {"csrf": csrf}, cookie)[2])
        assert operation in server.configured_handler.uninstall_confirmations
        assert post(server, "/logout", {"csrf": csrf}, cookie)[0] == 303
        assert operation not in server.configured_handler.uninstall_confirmations

        refreshed = update_state(state_path, enabled=True, tailscale=False, rotate_pin=True)
        status, headers, _body = post(server, "/login", {"pin": refreshed["pin"]})
        assert status == 303
        cookie = headers["set-cookie"].split(";", 1)[0]
        csrf = csrf_token(cookie.split("=", 1)[1])
        operation = uninstall_operation(post(server, "/uninstall/start", {"csrf": csrf}, cookie)[2])
        now[0] -= web.CLOCK_TOLERANCE + 1
        assert post(server, "/uninstall/scope", {"csrf": csrf, "operation": operation, "scope": "keep"}, cookie)[0] == 401
        assert calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    server = make_server(("127.0.0.1", 0), state_path)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, headers, _body = post(server, "/login", {"pin": refreshed["pin"]})
        assert status == 303
        new_cookie = headers["set-cookie"].split(";", 1)[0]
        new_csrf = csrf_token(new_cookie.split("=", 1)[1])
        assert post(server, "/uninstall/scope", {"csrf": new_csrf, "operation": operation, "scope": "keep"}, new_cookie)[0] == 409
        assert calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
