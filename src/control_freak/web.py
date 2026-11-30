from __future__ import annotations

import hashlib
import hmac
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import os

from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
from threading import BoundedSemaphore, Lock, Thread
import time
from typing import cast

from urllib.parse import parse_qs, urlencode, urlsplit

from .audio import enforce as enforce_audio, outputs as audio_outputs, read_state as read_audio_state, set_sink_blocked
from .music import Library, read_library
from .stateio import locked, opened, read_json, write_json
from .tailscale import setup as setup_tailscale, status as tailscale_status

STATE_PATH = Path("/userdata/system/control-freak/web.json")
CURRENT_PATH = Path("/userdata/system/control-freak/app/current.json")
BATOCERA_CONFIG = Path("/userdata/system/batocera.conf")
BATOCERA_SETTINGS = {
    "system.hostname": "Configured hostname",
    "system.timezone": "Time zone",
    "updates.enabled": "Check for Batocera updates",
    "updates.type": "Batocera update channel",
    "audio.bgmusic": "Menu music",
    "system.suspendmode": "Power-button behavior",
}
BATOCERA_SWITCHES = {"updates.enabled", "audio.bgmusic"}
HASH = re.compile(r"[0-9a-f]{64}")
TAILSCALE_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
PAIRING_LIFETIME = 300
OPENSSL = "/usr/bin/openssl"
TLS_CERTIFICATE = "web-tls.crt"
TLS_KEY = "web-tls.key"
TLS_STATE = "web-tls.json"
DEFAULT_PORT = 8787
PORT_MIN = 1024
PORT_MAX = 65535
PIN_DIGITS = 6
PIN_KDF = "pbkdf2-sha256"
PIN_ITERATIONS = 240_000
SESSION_IDLE_LIFETIME = 7 * 24 * 60 * 60
SESSION_ABSOLUTE_LIFETIME = 30 * 24 * 60 * 60
UNINSTALL_CONFIRMATION_LIFETIME = 5 * 60
THROTTLE_MAX = 5 * 60
CLOCK_TOLERANCE = 5
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
BOOT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
INSTALLER = Path("/userdata/system/control-freak/app/install_batocera.py")
USERDATA = Path("/userdata")
MUSIC_PROC = Path("/proc")
UNINSTALL_PHRASES = {
    "keep": "UNINSTALL CONTROL FREAK AND KEEP CONFIGURATION",
    "all": "REMOVE CONTROL FREAK AND ALL DATA",
}


def _private_regular(directory_fd: int, name: str) -> bool:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        return stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_mode & 0o777 == 0o600
    finally:
        os.close(fd)


def ensure_tls(state_path: Path, addresses: list[str]) -> tuple[Path, Path]:
    sans = ["DNS:localhost", "IP:127.0.0.1", *(f"IP:{ipaddress.ip_address(value)}" for value in addresses)]
    sans = list(dict.fromkeys(sans))
    metadata_path = state_path.with_name(TLS_STATE)
    with locked(metadata_path, lock_name="web-tls.lock") as (directory_fd, metadata_name):
        try:
            metadata = read_json(directory_fd, metadata_name)
        except (OSError, ValueError, json.JSONDecodeError):
            metadata = {}
        key_exists = _private_regular(directory_fd, TLS_KEY)
        if metadata == {"version": 1, "sans": sans} and key_exists and _private_regular(directory_fd, TLS_CERTIFICATE):
            return state_path.with_name(TLS_CERTIFICATE), state_path.with_name(TLS_KEY)

        temporary_certificate = f".{TLS_CERTIFICATE}.{secrets.token_hex(8)}"
        temporary_key = f".{TLS_KEY}.{secrets.token_hex(8)}"
        certificate_target = f"/proc/self/fd/{directory_fd}/{temporary_certificate}"
        command = [OPENSSL, "req", "-x509", "-sha256", "-days", "3650", "-subj", "/CN=Control Freak", "-addext", f"subjectAltName={','.join(sans)}"]
        if key_exists:
            command += ["-new", "-key", f"/proc/self/fd/{directory_fd}/{TLS_KEY}", "-out", certificate_target]
        else:
            command += ["-newkey", "rsa:2048", "-nodes", "-keyout", f"/proc/self/fd/{directory_fd}/{temporary_key}", "-out", certificate_target]
        try:
            subprocess.run(command, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, pass_fds=(directory_fd,), timeout=15)
            os.chmod(temporary_certificate, 0o600, dir_fd=directory_fd, follow_symlinks=False)
            if not key_exists:
                os.chmod(temporary_key, 0o600, dir_fd=directory_fd, follow_symlinks=False)
                os.replace(temporary_key, TLS_KEY, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            os.replace(temporary_certificate, TLS_CERTIFICATE, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            os.fsync(directory_fd)
            write_json(directory_fd, metadata_name, {"version": 1, "sans": sans})
        finally:
            for name in (temporary_certificate, temporary_key):
                try:
                    os.unlink(name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
        return state_path.with_name(TLS_CERTIFICATE), state_path.with_name(TLS_KEY)


def _disabled_state() -> dict:
    return {
        "version": 5, "enabled": False, "tailscale": False, "port": DEFAULT_PORT,
        "pin_kdf": PIN_KDF, "pin_iterations": PIN_ITERATIONS, "pin_salt": "", "pin_hash": "",
        "pair_salt": "", "pair_hash": "", "pair_expires": 0,
        "session_salt": "", "session_hash": "", "session_created": 0, "session_seen": 0,
        "login_failures": 0, "login_blocked_until": 0,
        "last_wall": 0, "boot_id": "",
    }


def _credential_hash(salt: str, credential: str) -> str:
    return hashlib.sha256(f"{salt}:{credential}".encode()).hexdigest()


def _pin_hash(salt: str, pin: str, iterations: int = PIN_ITERATIONS) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), iterations).hex()


def _read_state(directory_fd: int, name: str) -> dict:
    try:
        value = read_json(directory_fd, name)
    except (OSError, ValueError, json.JSONDecodeError):
        return _disabled_state()
    if isinstance(value, dict) and value.get("version") == 2:
        value = {
            "version": 3, "enabled": value.get("enabled"), "tailscale": value.get("tailscale"),
            "port": DEFAULT_PORT, "pin_salt": "", "pin_hash": "",
            "pair_salt": value.get("pair_salt"), "pair_hash": value.get("pair_hash"),
            "pair_expires": value.get("pair_expires"), "session_salt": value.get("session_salt"),
            "session_hash": value.get("session_hash"),
        }
    if isinstance(value, dict) and value.get("version") == 3:
        value = {
            **_disabled_state(), **value, "version": 4,
            "pin_kdf": "sha256-legacy" if value.get("pin_hash") else PIN_KDF,
            "pin_iterations": 0 if value.get("pin_hash") else PIN_ITERATIONS,
            "session_created": 0, "session_seen": 0,
            "login_failures": 0, "login_blocked_until": 0,
        }
    if isinstance(value, dict) and value.get("version") == 4:
        value = {**value, "version": 5, "last_wall": 0, "boot_id": ""}
    if (
        not isinstance(value, dict)
        or set(value) != set(_disabled_state())
        or type(value.get("version")) is not int
        or value["version"] != 5
        or type(value.get("enabled")) is not bool
        or type(value.get("tailscale")) is not bool
        or type(value.get("port")) is not int
        or not PORT_MIN <= value["port"] <= PORT_MAX
        or value.get("pin_kdf") not in {PIN_KDF, "sha256-legacy"}
        or type(value.get("pin_iterations")) is not int
        or (value["pin_kdf"] == PIN_KDF and value["pin_iterations"] != PIN_ITERATIONS)
        or (value["pin_kdf"] == "sha256-legacy" and value["pin_iterations"] != 0)
        or any(type(value.get(key)) not in {int, float} for key in ("pair_expires", "session_created", "session_seen", "login_blocked_until", "last_wall"))
        or any(not math.isfinite(value.get(key, 0)) for key in ("pair_expires", "session_created", "session_seen", "login_blocked_until", "last_wall"))
        or any(value.get(key, 0) < 0 for key in ("pair_expires", "session_created", "session_seen", "login_blocked_until", "last_wall"))
        or not isinstance(value.get("boot_id"), str)
        or bool(value.get("boot_id")) and not BOOT_ID.fullmatch(value["boot_id"])
        or type(value.get("login_failures")) is not int or not 0 <= value["login_failures"] <= 64
        or any(not isinstance(value.get(key), str) for key in ("pin_salt", "pin_hash", "pair_salt", "pair_hash", "session_salt", "session_hash"))
        or any(value.get(key) and not HASH.fullmatch(value[key]) for key in ("pin_hash", "pair_hash", "session_hash"))
        or (value.get("enabled") and not (value["pin_hash"] or value["pair_hash"] or value["session_hash"]))
    ):
        return _disabled_state()
    return value


def _boot_identity() -> str | None:
    try:
        value = BOOT_ID_PATH.read_text().strip().lower()
    except OSError:
        return None
    return value if BOOT_ID.fullmatch(value) else None


def _clock_checked(state: dict, *, now: float | None = None, boot_id: str | None = None) -> dict:
    current = time.time() if now is None else now
    boot = _boot_identity() if boot_id is None else boot_id
    trusted_continuity = bool(boot and state["boot_id"] == boot and state["last_wall"] <= current + CLOCK_TOLERANCE)
    credential_future = (
        state["session_created"] > current + CLOCK_TOLERANCE
        or state["session_seen"] > current + CLOCK_TOLERANCE
        or state["session_seen"] < state["session_created"]
        or state["pair_expires"] > current + PAIRING_LIFETIME + CLOCK_TOLERANCE
    )
    result = dict(state)
    if not trusted_continuity or credential_future:
        result.update({
            "pair_salt": "", "pair_hash": "", "pair_expires": 0,
            "session_salt": "", "session_hash": "", "session_created": 0, "session_seen": 0,
        })
    result["login_blocked_until"] = min(max(0, result["login_blocked_until"]), current + THROTTLE_MAX)
    result["last_wall"] = current
    result["boot_id"] = boot or ""
    return result


def _locked_state(directory_fd: int, name: str) -> dict:
    current = _read_state(directory_fd, name)
    checked = _clock_checked(current)
    if checked != current:
        write_json(directory_fd, name, checked)
    return checked


def read_state(path: Path) -> dict:
    with opened(path) as (directory_fd, name):
        return _clock_checked(_read_state(directory_fd, name))


def _update_state(directory_fd: int, name: str, *, enabled: bool, tailscale: bool, port: int | None = None, rotate_pin: bool = False) -> dict:
    current = _clock_checked(_read_state(directory_fd, name))
    now = time.time()
    boot_id = _boot_identity() or ""
    selected_port = current["port"] if port is None else port
    if type(selected_port) is not int or not PORT_MIN <= selected_port <= PORT_MAX:
        raise ValueError("Web app port must be between 1024 and 65535")
    pairing_token = secrets.token_urlsafe(24) if enabled else ""
    pair_salt = secrets.token_hex(16) if enabled else ""
    new_pin = f"{secrets.randbelow(10 ** PIN_DIGITS):0{PIN_DIGITS}d}" if enabled and (rotate_pin or not current["pin_hash"]) else ""
    pin_salt = secrets.token_hex(16) if new_pin else current["pin_salt"] if enabled else ""
    state = {
        **_disabled_state(),
        "enabled": enabled,
        "tailscale": enabled and tailscale,
        "port": selected_port,
        "pin_kdf": PIN_KDF if new_pin else current["pin_kdf"] if enabled else PIN_KDF,
        "pin_iterations": PIN_ITERATIONS if new_pin else current["pin_iterations"] if enabled else PIN_ITERATIONS,
        "pin_salt": pin_salt,
        "pin_hash": _pin_hash(pin_salt, new_pin) if new_pin else current["pin_hash"] if enabled else "",
        "pair_salt": pair_salt,
        "pair_hash": _credential_hash(pair_salt, pairing_token) if enabled else "",
        "pair_expires": now + PAIRING_LIFETIME if enabled else 0,
        "session_salt": current["session_salt"] if enabled and not rotate_pin else "",
        "session_hash": current["session_hash"] if enabled and not rotate_pin else "",
        "session_created": current["session_created"] if enabled and not rotate_pin else 0,
        "session_seen": current["session_seen"] if enabled and not rotate_pin else 0,
        "login_failures": 0 if rotate_pin or not enabled else current["login_failures"],
        "login_blocked_until": 0 if rotate_pin or not enabled else current["login_blocked_until"],
        "last_wall": now,
        "boot_id": boot_id,
    }
    write_json(directory_fd, name, state)
    return {**state, "pairing_token": pairing_token, "pin": new_pin}


def update_state(path: Path, *, enabled: bool, tailscale: bool, port: int | None = None, rotate_pin: bool = False) -> dict:
    with locked(path) as (directory_fd, name):
        return _update_state(directory_fd, name, enabled=enabled, tailscale=tailscale, port=port, rotate_pin=rotate_pin)


def _session_cookie(token: str) -> str:
    return f"cf_session={token}; Path=/; Max-Age={SESSION_IDLE_LIFETIME}; Secure; HttpOnly; SameSite=Strict"


def csrf_token(token: str) -> str:
    return hmac.new(token.encode(), b"control-freak-csrf", hashlib.sha256).hexdigest()


def start_uninstall(scope: str) -> None:
    if scope not in UNINSTALL_PHRASES:
        raise ValueError("invalid uninstall scope")
    command = ["/usr/bin/python3", str(INSTALLER), "--root", str(USERDATA), "--uninstall"]
    if scope == "all":
        command.append("--purge-data")
    subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )


def request_allowed(destination: str, state: dict, tailscale_ip: str | None, lan_ip: str | None) -> bool:
    if not state.get("enabled"):
        return False
    try:
        address = ipaddress.IPv4Address(destination)
    except ipaddress.AddressValueError:
        return False
    if address.is_loopback:
        return True
    if address in TAILSCALE_NETWORK:
        return bool(state.get("tailscale") and destination == tailscale_ip)
    return destination == lan_ip


def _lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
            connection.connect(("192.0.2.1", 9))
            return str(ipaddress.IPv4Address(connection.getsockname()[0]))
    except (OSError, ipaddress.AddressValueError):
        return None


def _tailscale_ip() -> str | None:
    try:
        candidate = str(tailscale_status().get("ip", ""))
        return str(ipaddress.IPv4Address(candidate)) if candidate else None
    except (OSError, RuntimeError, subprocess.SubprocessError, ipaddress.AddressValueError):
        return None


def _status() -> dict[str, str]:
    try:
        release = json.loads(CURRENT_PATH.read_text()).get("release_id", "Unknown")
    except (OSError, json.JSONDecodeError):
        release = "Unknown"
    return {"machine": socket.gethostname().upper(), "release": str(release)}


def _batocera_settings() -> str:
    try:
        with os.fdopen(os.open(BATOCERA_CONFIG, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as config:
            info = os.fstat(config.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                return "<p>Batocera settings are unavailable.</p>"
            limit = 256 * 1024
            data = config.read(limit + 1)
        if len(data) > limit:
            return "<p>Batocera settings are unavailable.</p>"
    except OSError:
        return "<p>Batocera settings are unavailable.</p>"
    values: dict[str, str] = {}
    for line in data.decode("utf-8", errors="replace").split("\n"):
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key in BATOCERA_SETTINGS:
            values[key] = value if value.isprintable() and len(value) <= 160 else ""
    rows = []
    for key, label in BATOCERA_SETTINGS.items():
        value = values.get(key) or "Not set"
        if key in BATOCERA_SWITCHES:
            value = {"0": "Disabled", "1": "Enabled"}.get(value, value)
        rows.append(f"<div><dt>{label}</dt><dd>{escape(value)}</dd></div>")
    return "<dl>" + "".join(rows) + "</dl>"


def _audio_controls(token: str) -> str:
    try:
        policy = read_audio_state()
        devices = audio_outputs()
        live = {item["value"] for item in devices}
        devices += [{"value": value, "label": f"{value} (currently unavailable)"} for value in policy["blocked"] if value not in live]
        blocked = set(policy["blocked"])
        audio = "".join(
            f'<form class="audio-row" method="post" action="/audio"><input type="hidden" name="csrf" value="{csrf_token(token)}">'
            f'<input type="hidden" name="sink" value="{escape(item["value"], quote=True)}"><input type="hidden" name="blocked" value="{0 if item["value"] in blocked else 1}">'
            f'<span><strong>{escape(item["label"])}</strong><small>{"Blocked policy; enforcement status unavailable" if item["value"] in blocked else "Allowed by policy"}</small></span>'
            f'<button type="submit">{"Allow" if item["value"] in blocked else "Block"}</button></form>'
            for item in devices
        ) or "<p>No audio outputs are currently available.</p>"
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
        audio = "<p>Audio policy is unavailable. Use the Batocera app to inspect it.</p>"
    return audio


def _network_controls(token: str) -> str:
    try:
        tail = tailscale_status()
        raw_tags = tail.get("tags")
        tags = ",".join(str(item) for item in raw_tags) if isinstance(raw_tags, list) else ""
        tailscale = f'''<p>State: <strong>{escape(str(tail["state"]))}</strong></p><form method="post" action="/tailscale"><input type="hidden" name="csrf" value="{csrf_token(token)}"><label>Device name<input name="name" maxlength="63" value="{escape(str(tail.get("name") or socket.gethostname()), quote=True)}" required></label><label>Advertised tags<input name="tags" maxlength="639" value="{escape(tags, quote=True)}" placeholder="tag:arcade,tag:batocera"></label><button type="submit">Review changes</button></form><p><small>Tags are accepted only when your tailnet ACL permits them. Control Freak never stores an auth key.</small></p>'''
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
        tailscale = "<p>Tailscale status is unavailable.</p>"
    return tailscale


def _maintenance(token: str) -> str:
    csrf = csrf_token(token)
    return f"""<h2>Setup &amp; actions</h2><h3>Browser sessions</h3>
<div class="actions"><form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf}"><button>Sign out</button></form><form method="post" action="/revoke-all"><input type="hidden" name="csrf" value="{csrf}"><button>Revoke all browser sessions</button></form></div>
<h3>Uninstall Control Freak</h3><p>Uninstall requires three separate confirmations. Review what will be removed before choosing whether to keep the cabinet configuration.</p><form method="post" action="/uninstall/start"><input type="hidden" name="csrf" value="{csrf}"><button class="danger">Review uninstall</button></form>"""


NAVIGATION = (
    ("Operate", (("/", "Uptime & health"), ("/hardware", "Hardware"), ("/network", "Network"))),
    ("Library", (("/music", "Music"),)),
    ("System", (("/settings", "Configuration"), ("/maintenance", "Setup & actions"))),
)
WORKSPACES = {url: label for _, links in NAVIGATION for url, label in links}
DASHBOARD_STYLE = """
:root{color-scheme:dark;--bg:#0b1622;--panel:#132231;--strong:#182b3c;--line:#31485a;--text:#f3f7f8;--muted:#a8bac7;--accent:#b39af7;--good:#6bd8a3;--action:#24394d;--radius:12px}
*{box-sizing:border-box}body{margin:0;min-height:100vh;background:var(--bg);color:var(--text);font:1rem/1.5 system-ui,sans-serif}::selection{background:var(--accent);color:var(--bg)}
.shell{width:min(100%,1500px);margin:auto;padding:24px 30px 48px}.top,.actions{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;flex-wrap:wrap}.top{padding:4px 0 22px}.top h1{font-size:2.35rem;line-height:1.08;letter-spacing:-.025em;margin:0}.top p{margin:.4rem 0 0;color:var(--muted)}
.detail-grid{display:grid;grid-template-columns:220px minmax(0,1fr);gap:24px;align-items:start}.tabs{position:sticky;top:20px;min-width:0}.nav-group{padding:0 0 16px;margin:0 0 16px;border-bottom:1px solid var(--line)}.nav-group:last-child{border-bottom:0}.nav-group-title,.card-label{display:block;color:var(--muted);font-size:.75rem;font-weight:750;letter-spacing:.075em;text-transform:uppercase}.nav-group-title{margin:0 10px 7px}.tabs a{display:flex;align-items:center;min-height:44px;padding:8px 10px;color:var(--muted);font-weight:650;text-decoration:none;border-radius:9px}.tabs a:hover,.tabs a[aria-current]{background:var(--panel);color:var(--text)}.tabs a[aria-current]{color:var(--accent)}
.workspace{min-width:0}.summary{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-bottom:18px}.summary-card,.panel{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:18px}.summary-card{min-height:150px;background:var(--strong)}.summary-card p{margin:.5rem 0 0}.summary-value{display:block;margin-top:.8rem;font-size:1.35rem;line-height:1.25;overflow-wrap:anywhere}.machine{color:var(--accent);font-size:1.65rem}.healthy{color:var(--good)}.panel{margin-bottom:16px;min-width:0}.panel h2,.workspace h2{font-size:1.25rem;line-height:1.25;margin:0 0 .65rem}.panel h3{font-size:1.05rem;margin:1.3rem 0 .5rem}.muted,p,dt,small{color:var(--muted)}p{max-width:72ch;margin:.35rem 0 .9rem}
dl{margin:0}dl div{display:grid;grid-template-columns:minmax(9rem,1fr) 2fr;gap:1rem;padding:.65rem 0;border-top:1px solid var(--line)}dd{margin:0;font-weight:650;overflow-wrap:anywhere}.audio-row{display:flex;align-items:center;justify-content:space-between;gap:1rem;padding:.65rem 0;border-top:1px solid var(--line)}.audio-row span{display:grid;overflow-wrap:anywhere}
a{color:#a9c6eb;text-underline-offset:.21em}button,.button,input,select{font:inherit;min-height:44px;border:1px solid var(--line);border-radius:9px;padding:.55rem .8rem;color:var(--text)}button,.button{display:inline-flex;align-items:center;background:var(--action);font-weight:650;text-decoration:none;text-align:center;cursor:pointer}button:hover,.button:hover{background:#304b65}.button[aria-current]{border-color:var(--accent);color:var(--accent)}button.danger{background:#54313c}a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}.actions{justify-content:flex-start}
label{display:grid;gap:.25rem;margin:.6rem 0;color:var(--muted)}input,select{min-width:0;max-width:100%;width:min(100%,24rem);background:#0d1b28}.subnav{margin:12px 0 16px}.music-filters{display:flex;align-items:end;gap:8px 12px;flex-wrap:wrap;margin-bottom:12px}.music-filters label{margin:0;min-width:0}.music-filters select,.music-filters input{width:100%}.auth-shell{max-width:38rem;margin:clamp(1rem,9vh,5rem) auto}.auth-shell .top{padding-bottom:18px}.auth-shell form+form{margin-top:.75rem}.auth-shell input[type=radio]{width:auto;min-height:0;accent-color:var(--accent)}.auth-shell label:has(input[type=radio]){display:flex;align-items:baseline;gap:.6rem}.auth-shell [role=alert]{color:#ffb2bc}.entries{padding:0;margin:0;list-style:none;display:grid;gap:8px}.entry{background:var(--strong);border:1px solid var(--line);border-radius:9px;padding:10px 12px;overflow-wrap:anywhere}.entry small{display:block}.pager{align-items:center;justify-content:center;margin-top:12px}
@media(max-width:1000px){.detail-grid{grid-template-columns:185px minmax(0,1fr);gap:18px}}
@media(max-width:800px){.shell{padding:16px 12px 28px}.top h1{font-size:1.8rem}.detail-grid{display:block}.tabs{position:static;display:flex;gap:8px;overflow-x:auto;scroll-snap-type:x proximity;padding:4px 3px 9px;margin:0 0 12px}.nav-group,.nav-group:last-child{flex:none;display:grid;grid-template-columns:repeat(2,max-content);align-content:start;gap:2px 4px;margin:0;padding:6px;border:1px solid var(--line);border-radius:9px;scroll-snap-align:start}.nav-group-title{grid-column:1/-1;margin:0 3px}.tabs a{min-height:44px;padding-inline:7px;white-space:nowrap;font-size:.9375rem}.summary-card{min-height:0;padding:12px}.panel{padding:14px}}
@media(max-width:540px){.summary{grid-template-columns:1fr;gap:6px}.summary-card{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 8px;align-items:center}.summary-value,.summary-card p{margin:0}.summary-card p{grid-column:1/-1}.summary-value,.machine{font-size:1.05rem}dl div{grid-template-columns:1fr;gap:.125rem}}
"""


def _summary(status: dict[str, str]) -> str:
    try:
        with (MUSIC_PROC / "uptime").open(encoding="ascii") as info:
            minutes = int(float(info.read(80).split()[0])) // 60
        days, remainder = divmod(minutes, 1440)
        hours, minutes = divmod(remainder, 60)
        uptime = (f"{days}d " if days else "") + f"{hours}h {minutes}m"
    except (OSError, ValueError, IndexError, OverflowError):
        uptime = "Not available"
    try:
        disk = shutil.disk_usage(USERDATA)
        storage = f"{disk.free / (1024 ** 3):.1f} GiB free"
        total = f"{disk.total / (1024 ** 3):.1f} GiB total on /userdata"
    except OSError:
        storage, total = "Not available", "Storage could not be read."
    return f'''<div class="summary" aria-label="Cabinet summary">
<div class="summary-card"><span class="card-label">System</span><strong class="summary-value machine">{escape(status['machine'])}</strong><p>Control Freak {escape(status['release'])}</p></div>
<div class="summary-card"><span class="card-label">Uptime</span><strong class="summary-value">{uptime}</strong><p>Time since Batocera started</p></div>
<div class="summary-card"><span class="card-label">Storage</span><strong class="summary-value">{storage}</strong><p>{total}</p></div></div>'''


def _music_link(**parameters: str | int | None) -> str:
    query = urlencode({key: value for key, value in parameters.items() if value is not None})
    return escape(f"/music?{query}" if query else "/music", quote=True)


def _profile_label(name: str | None) -> str:
    if name is None:
        return "No active profile"
    return name or "Music folder"


def _music_page(library: Library, params: dict[str, list[str]]) -> str:
    view = params.get("view", [""])[0]
    search = params.get("q", [""])[0][:100].strip()
    active = escape(_profile_label(library.active))
    tabs = "".join(
        f'<a class="button"{" aria-current=\"page\"" if view == key else ""} href="{_music_link(view=key or None, profile=library.selected)}">{label}</a>'
        for key, label in (("", "Library &amp; playback"), ("profiles", "Profiles"), ("favorites", "Favorite songs"))
    )
    result = f'<h2>Music</h2><p>Background music stored on this cabinet.</p><nav class="actions subnav" aria-label="Music views">{tabs}</nav>'
    if library.limited:
        result += '<p role="status">Some results are unavailable or the library exceeds the scan limit.</p>'
    if view == "profiles":
        profiles = "".join(
            f'<li class="entry"><strong>{escape(_profile_label(name))}</strong><small>{"Active on the cabinet" if name == library.active else "Stored profile"}</small><a href="{_music_link(profile=name)}">Browse {escape(_profile_label(name))}</a></li>'
            for name in library.profiles
        )
        return result + f'<section class="panel"><h2>Music profiles</h2><p>Browsing does not switch the active profile.</p><ul class="entries">{profiles}</ul>{"" if profiles else "<p>No native music profiles found.</p>"}</section>'
    try:
        supplied_page = int(params.get("page", ["1"])[0][:8])
    except ValueError:
        supplied_page = 1
    page_size = 24
    if view == "favorites":
        matching = library.favorites
        heading = "Favorite songs"
        empty = "No favorites found in the native favorites playlists."
    else:
        matching = tuple(("", name) for name in library.tracks if search.casefold() in name.casefold())
        heading = "Tracks"
        empty = "No tracks match this search." if search else "No tracks found in this music folder."
        playing = escape(library.playing) if library.playing else "No background track detected"
        options = "".join(
            f'<option value="{escape(name, quote=True)}"{" selected" if name == library.selected else ""}>{escape(_profile_label(name))}</option>'
            for name in library.profiles
        )
        controls = f'''<form class="music-filters" action="/music" method="get"><label>Music profile<select name="profile">{options}</select></label>
<label>Find tracks<input type="search" name="q" maxlength="100" value="{escape(search, quote=True)}"></label><button>Show tracks</button></form>''' if options else ""
        result += f'<section class="panel"><h2>Now playing</h2><div class="entry"><strong>{playing}</strong><small>Active profile: {active}</small></div><p><small>Based on the audio file EmulationStation has open; it may not detect every track.</small></p></section>'
        result += f'<section class="panel"><h2>Music library</h2>{controls}'
    page_count = max(1, (len(matching) + page_size - 1) // page_size)
    page = min(page_count, max(1, supplied_page))
    start = (page - 1) * page_size
    entries = "".join(f'<li class="entry"><strong>{escape(name)}</strong>' + (f'<small>{escape(_profile_label(profile))}</small>' if view == "favorites" else "") + "</li>" for profile, name in matching[start:start + page_size])
    pager = ""
    if page_count > 1:
        links = [f'<a class="button" href="{_music_link(view=view or None, profile=library.selected, q=search or None, page=number)}">{label}</a>' for number, label in ((page - 1, "Previous"), (page + 1, "Next")) if 1 <= number <= page_count]
        pager = f'<nav class="actions pager" aria-label="Music results"><span>Page {page} of {page_count}</span>{"".join(links)}</nav>'
    results = f'<ul class="entries">{entries}</ul>{pager}' if entries else f'<p>{empty}</p>'
    if view == "favorites":
        return result + f'<section class="panel"><h2>{heading}</h2>{results}</section>'
    playlists = "".join(f'<li class="entry">{escape(Path(name).stem)}</li>' for name in library.playlists[:24])
    playlist_note = '<p>Showing the first 24 playlists.</p>' if len(library.playlists) > 24 else ""
    favorites = "".join(f'<li class="entry"><strong>{escape(label)}</strong><small>{escape(_profile_label(profile))}</small></li>' for profile, label in library.favorites[:8])
    favorite_preview = f'<ul class="entries">{favorites}</ul><p><a href="{_music_link(view="favorites", profile=library.selected)}">All favorite songs</a></p>' if favorites else '<p>No native favorites found.</p>'
    playlist_preview = f'<ul class="entries">{playlists}</ul>{playlist_note}' if playlists else '<p>No playlists in this profile.</p>'
    return result + f'<h3>{heading} · {len(matching)}</h3>{results}</section><section class="panel"><h2>Playlists</h2>{playlist_preview}</section><section class="panel"><h2>Favorite songs</h2>{favorite_preview}</section>'


def _page(token: str, route: str = "/", music_query: dict[str, list[str]] | None = None) -> bytes:
    status = _status()
    nav = "".join(
        f'<div class="nav-group"><span class="nav-group-title">{group}</span>' + "".join(
            f'<a{" aria-current=\"page\"" if route == url else ""} href="{url}">{escape(label)}</a>' for url, label in links
        ) + "</div>" for group, links in NAVIGATION
    )
    if route == "/music":
        params = music_query or {}
        refresh = _music_link(**{name: params[name][0] for name in ("view", "profile", "q", "page") if name in params})
        try:
            content = _music_page(read_library(USERDATA, MUSIC_PROC, params.get("profile", [None])[0]), params)
        except OSError:
            content = '<section class="panel"><h2>Music</h2><p>The native music library is not available.</p></section>'
    else:
        refresh = route
        if route == "/maintenance":
            content = _maintenance(token)
        elif route == "/settings":
            content = f'<h2>Batocera settings</h2><p>Saved values on this cabinet. Changes are not available here yet.</p>{_batocera_settings()}'
        elif route == "/hardware":
            content = f'<h2>Hardware</h2><h3>Audio outputs</h3><p>Block unwanted outputs. This list shows the saved policy, not live mute status.</p>{_audio_controls(token)}'
        elif route == "/network":
            content = f'<h2>Network</h2><h3>Tailscale setup</h3>{_network_controls(token)}'
        else:
            content = '<h2>Uptime &amp; health</h2><dl><div><dt>Web app</dt><dd class="healthy">Online</dd></div><div><dt>Access</dt><dd>Authenticated local session</dd></div></dl>'
        content = f'<section class="panel">{content}</section>'
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer"><title>{escape(WORKSPACES[route])} · Control Freak</title><style>{DASHBOARD_STYLE}</style></head>
<body><div class="shell"><header class="top"><div><h1>Control Freak</h1><p>Web app online · {escape(status['machine'])}</p></div><div class="actions"><a class="button" href="/settings">Settings</a><a class="button" href="{refresh}">Refresh</a></div></header>
<div class="detail-grid"><nav class="tabs" aria-label="Cabinet sections">{nav}</nav><main class="workspace">{_summary(status)}{content}</main></div></div></body></html>'''.encode()


def _review_page(title: str, content: str) -> bytes:
    safe_title = escape(title)
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer"><title>{safe_title} · Control Freak</title><style>{DASHBOARD_STYLE}</style></head>
<body><main class="shell auth-shell"><header class="top"><div><h1>Control Freak</h1></div></header><section class="panel"><h2>{safe_title}</h2>{content}</section></main></body></html>'''.encode()


def _login_page(message: str = "") -> bytes:
    notice = f'<p role="alert">{escape(message)}</p>' if message else ""
    return _review_page("Sign in", f'''<p>Enter the six-digit PIN shown in the Batocera app, or use your saved six-digit PIN. If you forgot it, open Network &amp; Web in the Batocera app and choose Reset Web app PIN. Resetting signs out the current browser.</p>{notice}<form method="post" action="/login"><label for="pin">Web app PIN<input id="pin" name="pin" inputmode="numeric" pattern="[0-9]{{6}}" maxlength="6" autocomplete="one-time-code" required></label><button type="submit">Open dashboard</button></form>''')

class Handler(BaseHTTPRequestHandler):
    state_path: Path
    confirmation_lock = Lock()
    tailscale_confirmations: dict[str, tuple[float, str, str, str]] = {}
    uninstall_confirmations: dict[str, tuple[float, float, str, str, int, str]] = {}

    def log_message(self, format: str, *args) -> None:
        pass

    def _send(self, status: HTTPStatus, body: bytes = b"", content_type: str = "text/html; charset=utf-8", headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _allowed(self, state: dict) -> bool:
        destination = self.connection.getsockname()[0]
        tailscale_ip = _tailscale_ip() if ipaddress.IPv4Address(destination) in TAILSCALE_NETWORK else None
        return request_allowed(destination, state, tailscale_ip, _lan_ip())

    def _session(self, state: dict) -> str:
        if not self._allowed(state):
            return ""
        cookie = next((part.strip().split("=", 1)[1] for part in self.headers.get("Cookie", "").split(";") if part.strip().startswith("cf_session=")), "")
        if not cookie or not state["session_hash"]:
            return ""
        now = time.time()
        invalid_session = False
        with locked(self.state_path) as (directory_fd, name):
            current = _locked_state(directory_fd, name)
            valid = bool(
                current["session_hash"]
                and hmac.compare_digest(_credential_hash(current["session_salt"], cookie), current["session_hash"])
                and now - current["session_created"] <= SESSION_ABSOLUTE_LIFETIME
                and now - current["session_seen"] <= SESSION_IDLE_LIFETIME
            )
            if not valid:
                if current["session_hash"] and (now - current["session_created"] > SESSION_ABSOLUTE_LIFETIME or now - current["session_seen"] > SESSION_IDLE_LIFETIME):
                    write_json(directory_fd, name, {**current, "session_salt": "", "session_hash": "", "session_created": 0, "session_seen": 0})
                invalid_session = True
            elif now - current["session_seen"] >= 30:
                write_json(directory_fd, name, {**current, "session_seen": now})
        if invalid_session:
            self._cancel_uninstall_confirmations(cookie)
            return ""
        return cookie

    def _new_uninstall_confirmation(self, session: str) -> str:
        operation = secrets.token_urlsafe(24)
        now = time.time()
        value = (now, now + UNINSTALL_CONFIRMATION_LIFETIME, _boot_identity() or "", session, 1, "")
        with self.confirmation_lock:
            live = {
                key: item for key, item in type(self).uninstall_confirmations.items()
                if len(item) == 6 and item[0] - CLOCK_TOLERANCE <= now <= item[1]
            }
            type(self).uninstall_confirmations = dict(list(live.items())[-63:])
            type(self).uninstall_confirmations[operation] = value
        return operation

    @staticmethod
    def _valid_uninstall_confirmation(pending: tuple[float, float, str, str, int, str], session: str, csrf: str, stage: int) -> bool:
        now = time.time()
        issued, expires, boot_id, expected_session, expected_stage, _scope = pending
        return (
            issued - CLOCK_TOLERANCE <= now <= expires
            and boot_id == (_boot_identity() or "")
            and hmac.compare_digest(expected_session, session)
            and hmac.compare_digest(csrf_token(expected_session), csrf)
            and expected_stage == stage
        )

    def _advance_uninstall_scope(self, operation: str, session: str, csrf: str, scope: str) -> tuple[float, float, str, str, int, str] | None:
        with self.confirmation_lock:
            pending = type(self).uninstall_confirmations.pop(operation, None)
            if pending is None:
                return None
            if scope not in UNINSTALL_PHRASES or not self._valid_uninstall_confirmation(pending, session, csrf, 1):
                return None
            issued, expires, boot_id, expected_session, _stage, _old_scope = pending
            advanced = (issued, expires, boot_id, expected_session, 2, scope)
            type(self).uninstall_confirmations[operation] = advanced
            return advanced

    def _consume_uninstall_final(self, operation: str, session: str, csrf: str, scope: str, phrase: str) -> str | None:
        """Atomically take and validate the one-time final capability."""
        with self.confirmation_lock:
            pending = type(self).uninstall_confirmations.pop(operation, None)
            if pending is None:
                return None
            if (
                not self._valid_uninstall_confirmation(pending, session, csrf, 2)
                or not hmac.compare_digest(pending[5], scope)
                or not hmac.compare_digest(UNINSTALL_PHRASES.get(scope, ""), phrase)
            ):
                return None
            return scope

    def _invalidate_uninstall_operation(self, operation: str) -> None:
        if not operation:
            return
        with self.confirmation_lock:
            type(self).uninstall_confirmations.pop(operation, None)

    def _clear_uninstall_confirmations(self) -> None:
        with self.confirmation_lock:
            type(self).uninstall_confirmations = {}

    def _cancel_uninstall_confirmations(self, session: str, operation: str | None = None) -> None:
        with self.confirmation_lock:
            type(self).uninstall_confirmations = {
                key: value for key, value in type(self).uninstall_confirmations.items()
                if not hmac.compare_digest(value[3], session) or operation is not None and key != operation
            }

    def do_GET(self) -> None:
        state = read_state(self.state_path)
        route = urlsplit(self.path)
        if route.path == "/health":
            if not ipaddress.ip_address(self.connection.getsockname()[0]).is_loopback:
                self._send(HTTPStatus.FORBIDDEN)
                return
            status = HTTPStatus.OK if state["enabled"] else HTTPStatus.SERVICE_UNAVAILABLE
            self._send(status, b'{"status":"ready"}' if state["enabled"] else b'{"status":"disabled"}', "application/json")
            return
        if not state["enabled"]:
            self._send(HTTPStatus.NOT_FOUND)
            return
        if route.path == "/pair":
            if not self._allowed(state):
                self._send(HTTPStatus.FORBIDDEN)
                return
            supplied = parse_qs(route.query).get("token", [""])[0]
            session = ""
            with locked(self.state_path) as (directory_fd, name):
                state = _locked_state(directory_fd, name)
                valid = bool(
                    supplied and state["pair_hash"] and time.time() <= state["pair_expires"]
                    and hmac.compare_digest(_credential_hash(state["pair_salt"], supplied), state["pair_hash"])
                )
                if valid:
                    session = secrets.token_urlsafe(32)
                    salt = secrets.token_hex(16)
                    now = time.time()
                    state = {**state, "pair_salt": "", "pair_hash": "", "pair_expires": 0, "session_salt": salt, "session_hash": _credential_hash(salt, session), "session_created": now, "session_seen": now}
                    write_json(directory_fd, name, state)
            if valid:
                self._clear_uninstall_confirmations()
                cookie = _session_cookie(session)
                self._send(HTTPStatus.SEE_OTHER, headers={"Location": "/", "Set-Cookie": cookie})
            else:
                self._send(HTTPStatus.UNAUTHORIZED, b"Pairing link is invalid.", "text/plain; charset=utf-8")
            return
        if route.path not in WORKSPACES:
            self._send(HTTPStatus.NOT_FOUND)
            return
        session = self._session(state)
        if not session:
            self._send(HTTPStatus.OK, _login_page())
            return
        music_query = None
        if route.path == "/music":
            try:
                if len(route.query) > 2048:
                    raise ValueError("Music query too long")
                music_query = parse_qs(route.query, keep_blank_values=True, max_num_fields=8)
                if music_query.get("view", [""])[0] not in {"", "profiles", "favorites"}:
                    raise ValueError("Unknown music view")
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST)
                return
        try:
            body = _page(session, route.path, music_query)
        except KeyError:
            self._send(HTTPStatus.NOT_FOUND, b"Music profile not found.", "text/plain; charset=utf-8")
            return
        self._send(HTTPStatus.OK, body, headers={"Set-Cookie": _session_cookie(session)})

    def do_POST(self) -> None:
        state = read_state(self.state_path)
        session = self._session(state)
        route = urlsplit(self.path).path
        if route == "/login":
            if not self._allowed(state):
                self._send(HTTPStatus.FORBIDDEN)
                return
            form = self._form(256)
            supplied = "" if form is None else form.get("pin", [""])[0]
            now = time.time()
            with locked(self.state_path) as (directory_fd, name):
                current = _locked_state(directory_fd, name)
                if now < current["login_blocked_until"]:
                    retry = max(1, min(THROTTLE_MAX, int(current["login_blocked_until"] - now + 0.999)))
                    self._send(HTTPStatus.TOO_MANY_REQUESTS, b"Too many PIN attempts. Try again later.", "text/plain; charset=utf-8", {"Retry-After": str(retry)})
                    return
                expected = _credential_hash(current["pin_salt"], supplied) if current["pin_kdf"] == "sha256-legacy" else _pin_hash(current["pin_salt"], supplied)
                valid = bool(re.fullmatch(r"[0-9]{6}", supplied) and current["pin_hash"] and hmac.compare_digest(expected, current["pin_hash"]))
                if not valid:
                    failures = min(64, current["login_failures"] + 1)
                    delay = min(THROTTLE_MAX, 2 ** min(8, max(0, failures - 1)))
                    write_json(directory_fd, name, {**current, "login_failures": failures, "login_blocked_until": now + delay})
                else:
                    session = secrets.token_urlsafe(32)
                    salt = secrets.token_hex(16)
                    pin_upgrade = {"pin_kdf": PIN_KDF, "pin_iterations": PIN_ITERATIONS, "pin_hash": _pin_hash(current["pin_salt"], supplied)} if current["pin_kdf"] == "sha256-legacy" else {}
                    write_json(directory_fd, name, {**current, **pin_upgrade, "session_salt": salt, "session_hash": _credential_hash(salt, session), "session_created": now, "session_seen": now, "login_failures": 0, "login_blocked_until": 0})
            if not valid:
                time.sleep(0.25)
                self._send(HTTPStatus.UNAUTHORIZED, _login_page("That PIN was not accepted."))
                return
            self._clear_uninstall_confirmations()
            cookie = _session_cookie(session)
            self._send(HTTPStatus.SEE_OTHER, headers={"Location": "/", "Set-Cookie": cookie})
            return
        allowed_routes = {"/audio", "/tailscale", "/tailscale/apply", "/logout", "/revoke-all", "/uninstall/start", "/uninstall/scope", "/uninstall/apply", "/uninstall/cancel"}
        uninstall_routes = {"/uninstall/start", "/uninstall/scope", "/uninstall/apply", "/uninstall/cancel"}
        if route not in allowed_routes:
            self._send(HTTPStatus.UNAUTHORIZED)
            return
        form = self._form(4096)
        if form is None:
            self._send(HTTPStatus.BAD_REQUEST)
            return
        operation = form.get("operation", [""])[0] if route in uninstall_routes else ""
        if not session:
            self._invalidate_uninstall_operation(operation)
            self._send(HTTPStatus.UNAUTHORIZED)
            return
        supplied = form.get("csrf", [""])[0]
        if not hmac.compare_digest(supplied, csrf_token(session)):
            self._invalidate_uninstall_operation(operation)
            self._send(HTTPStatus.BAD_REQUEST)
            return
        if route in {"/logout", "/revoke-all"}:
            self._cancel_uninstall_confirmations(session)
            with locked(self.state_path) as (directory_fd, name):
                current = _locked_state(directory_fd, name)
                write_json(directory_fd, name, {**current, "session_salt": "", "session_hash": "", "session_created": 0, "session_seen": 0})
            self._send(HTTPStatus.SEE_OTHER, headers={"Location": "/", "Set-Cookie": "cf_session=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict"})
            return
        if route == "/uninstall/start":
            operation = self._new_uninstall_confirmation(session)
            body = _review_page("Confirmation 2 of 3", f'''<p>Select and explicitly confirm the exact retention scope. Merely selecting an option is not confirmation.</p><form method="post" action="/uninstall/scope"><input type="hidden" name="csrf" value="{escape(supplied, quote=True)}"><input type="hidden" name="operation" value="{operation}"><label><input type="radio" name="scope" value="keep" required> Keep configuration — remove the app but retain device configuration for reinstall.</label><label><input type="radio" name="scope" value="all" required> Remove everything — also remove configuration, credentials, logs, and managed Tailscale files.</label><button type="submit">Confirm exact retention choice</button></form><form method="post" action="/uninstall/cancel"><input type="hidden" name="csrf" value="{escape(supplied, quote=True)}"><input type="hidden" name="operation" value="{operation}"><button type="submit">Cancel uninstall</button></form>''')
            self._send(HTTPStatus.OK, body)
            return
        if route == "/uninstall/cancel":
            self._cancel_uninstall_confirmations(session, operation)
            self._send(HTTPStatus.SEE_OTHER, headers={"Location": "/"})
            return
        if route == "/uninstall/scope":
            scope = form.get("scope", [""])[0]
            pending = self._advance_uninstall_scope(operation, session, supplied, scope)
            if pending is None:
                self._send(HTTPStatus.CONFLICT, b"Uninstall confirmation expired or changed.", "text/plain; charset=utf-8")
                return
            phrase = UNINSTALL_PHRASES[scope]
            consequence = "Configuration will be retained." if scope == "keep" else "Configuration, credentials, logs, and managed Tailscale files will also be removed."
            body = _review_page("Confirmation 3 of 3", f'''<p><strong>{escape(consequence)}</strong></p><p>Type this exact phrase: <code>{escape(phrase)}</code></p><form method="post" action="/uninstall/apply"><input type="hidden" name="csrf" value="{escape(supplied, quote=True)}"><input type="hidden" name="operation" value="{operation}"><input type="hidden" name="scope" value="{scope}"><label>Exact destructive-action phrase<input name="phrase" autocomplete="off" required></label><button type="submit">Execute selected uninstall</button></form><form method="post" action="/uninstall/cancel"><input type="hidden" name="csrf" value="{escape(supplied, quote=True)}"><input type="hidden" name="operation" value="{operation}"><button type="submit">Cancel uninstall</button></form>''')
            self._send(HTTPStatus.OK, body)
            return
        if route == "/uninstall/apply":
            scope = form.get("scope", [""])[0]
            phrase = form.get("phrase", [""])[0]
            selected = self._consume_uninstall_final(operation, session, supplied, scope, phrase)
            if selected is None:
                self._send(HTTPStatus.CONFLICT, b"Uninstall confirmation expired or changed.", "text/plain; charset=utf-8")
                return
            try:
                start_uninstall(selected)
            except (OSError, ValueError):
                self._send(HTTPStatus.CONFLICT, b"Uninstall could not be started.", "text/plain; charset=utf-8")
                return
            self._send(HTTPStatus.ACCEPTED, b"Uninstall started. This Web app will disconnect.", "text/plain; charset=utf-8")
            return
        if route == "/tailscale":
            name = form.get("name", [""])[0]
            tags = form.get("tags", [""])[0]
            try:
                # Validation is shared with the eventual privileged operation.
                from .tailscale import validate_setup
                selected = validate_setup(name, tags)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST)
                return
            confirmation = secrets.token_urlsafe(24)
            with self.confirmation_lock:
                confirmations = type(self).tailscale_confirmations
                live = sorted(
                    ((key, value) for key, value in confirmations.items() if value[0] >= time.time()),
                    key=lambda item: item[1][0],
                    reverse=True,
                )[:63]
                type(self).tailscale_confirmations = dict(live)
                type(self).tailscale_confirmations[confirmation] = (time.time() + 300, session, name, tags)
            body = _review_page("Confirm Tailscale change", f'''<p>Device name: <strong>{escape(name)}</strong></p><p>Advertised tags: <strong>{escape(",".join(selected) or "none")}</strong></p><p><strong>Warning:</strong> applying identity or tag changes can disconnect this appliance. Keep the local controller UI or console available for recovery.</p><form method="post" action="/tailscale/apply"><input type="hidden" name="csrf" value="{escape(supplied, quote=True)}"><input type="hidden" name="confirmation" value="{confirmation}"><input type="hidden" name="name" value="{escape(name, quote=True)}"><input type="hidden" name="tags" value="{escape(tags, quote=True)}"><button type="submit">Apply exact changes</button></form>''')
            self._send(HTTPStatus.OK, body)
            return
        if route == "/tailscale/apply":
            confirmation = form.get("confirmation", [""])[0]
            with self.confirmation_lock:
                pending = type(self).tailscale_confirmations.pop(confirmation, None)
            form_name = form.get("name", [""])[0]
            form_tags = form.get("tags", [""])[0]
            if pending is None:
                self._send(HTTPStatus.CONFLICT, b"Tailscale confirmation expired.", "text/plain; charset=utf-8")
                return
            expires, expected_session, expected_name, expected_tags = pending
            if (
                expires < time.time()
                or not hmac.compare_digest(expected_session, session)
                or not hmac.compare_digest(expected_name, form_name)
                or not hmac.compare_digest(expected_tags, form_tags)
            ):
                self._send(HTTPStatus.CONFLICT, b"Tailscale confirmation expired.", "text/plain; charset=utf-8")
                return
            try:
                result = setup_tailscale(form_name, form_tags)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                self._send(HTTPStatus.CONFLICT, b"Tailscale setup could not be applied.", "text/plain; charset=utf-8")
                return
            login_url = str(result.get("login_url", ""))
            if login_url:
                self._send(HTTPStatus.SEE_OTHER, headers={"Location": login_url})
            else:
                self._send(HTTPStatus.SEE_OTHER, headers={"Location": "/network"})
            return
        sink = form.get("sink", [""])[0]
        desired = form.get("blocked", [""])[0]
        if desired not in {"0", "1"}:
            self._send(HTTPStatus.BAD_REQUEST)
            return
        try:
            set_sink_blocked(sink, desired == "1")
        except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
            self._send(HTTPStatus.CONFLICT, b"Audio policy could not be updated.", "text/plain; charset=utf-8")
            return
        self._send(HTTPStatus.SEE_OTHER, headers={"Location": "/hardware"})

    def _form(self, maximum: int) -> dict[str, list[str]] | None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not 0 <= length <= maximum or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            return None
        try:
            return parse_qs(self.rfile.read(length).decode("utf-8", "strict"), keep_blank_values=True)
        except UnicodeDecodeError:
            return None


class BoundedTLSServer(ThreadingHTTPServer):
    daemon_threads = True
    request_timeout = 5.0
    maximum_handlers = 16

    def __init__(self, address, handler: type[Handler], context: ssl.SSLContext):
        self.tls_context = context
        self.configured_handler = handler
        self.handlers = BoundedSemaphore(self.maximum_handlers)
        super().__init__(address, handler)

    def get_request(self):
        request, address = self.socket.accept()
        request.settimeout(self.request_timeout)
        return request, address

    def process_request(self, request, client_address) -> None:
        if not self.handlers.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.handlers.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            wrapped = self.tls_context.wrap_socket(cast(socket.socket, request), server_side=True)
            super().process_request_thread(wrapped, client_address)
        except (OSError, ssl.SSLError):
            self.shutdown_request(request)
        finally:
            self.handlers.release()


def make_server(address: tuple[str, int], state_path: Path = STATE_PATH) -> BoundedTLSServer:
    class ConfiguredHandler(Handler):
        pass

    ConfiguredHandler.state_path = state_path
    ConfiguredHandler.tailscale_confirmations = {}
    ConfiguredHandler.uninstall_confirmations = {}
    certificate, key = ensure_tls(state_path, [value for value in (_lan_ip(), _tailscale_ip()) if value])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certificate, key)
    server = BoundedTLSServer(address, ConfiguredHandler, context)
    return server


def main() -> None:
    server = None
    thread = None
    server_port = None
    while True:
        state = read_state(STATE_PATH)
        enabled = state["enabled"]
        port = state["port"]
        if server is not None and (not enabled or server_port != port):
            server.shutdown()
            server.server_close()
            if thread:
                thread.join(timeout=2)
            server = None
            thread = None
            server_port = None
        if enabled and server is None:
            try:
                server = make_server(("0.0.0.0", port))
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                server_port = port
            except OSError:
                server = None
                time.sleep(3)
                continue
        try:
            enforce_audio()
        except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
            pass
        time.sleep(3)


if __name__ == "__main__":
    main()
