from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
import ipaddress
import re
import textwrap
from typing import Any


class Action(Enum):
    UP = auto()
    DOWN = auto()
    LEFT = auto()
    RIGHT = auto()
    SELECT = auto()
    BACK = auto()


class RowKind(Enum):
    READONLY = auto()
    TOGGLE = auto()
    CHOICE = auto()
    ACTION = auto()


@dataclass
class SettingRow:
    id: str
    label: str
    description: str
    kind: RowKind
    value: Any = None
    choices: tuple[str, ...] = ()
    available: bool = True
    reason: str = ""
    level: str = "normal"
    confirm: str = ""
    field_label: str = "CURRENT"
    field_value: str | None = None
    qr_value: str | None = None
    web_routes: tuple[tuple[str, str], ...] = ()


@dataclass
class Section:
    id: str
    title: str
    summary: str
    rows: list[SettingRow] = field(default_factory=list)


@dataclass
class Confirmation:
    row_id: str
    title: str
    message: str
    stage: int = 1
    confirm_action: Action = Action.SELECT
    sequence: tuple[Action, ...] = ()
    sequence_index: int = 0
    web_policy: tuple[bool, bool] | None = None


UNINSTALL_ROWS = {"uninstall-keep", "uninstall-all"}
UNINSTALL_SEQUENCE = (Action.UP, Action.DOWN, Action.LEFT, Action.RIGHT, Action.SELECT)


def _uninstall_scope(row_id: str) -> tuple[str, str]:
    if row_id == "uninstall-keep":
        return "KEEP CONFIGURATION", "Control Freak will be removed. Device configuration is retained for a later reinstall."
    if row_id == "uninstall-all":
        return "REMOVE EVERYTHING", "Control Freak, its configuration, credentials, logs, and managed Tailscale files will be removed."
    raise ValueError("invalid uninstall row")


def _audio_output_type(label: str) -> tuple[str, int | None]:
    if match := re.search(r"\b(HDMI|DisplayPort)(?:\s+(\d+))?\b", label, re.IGNORECASE):
        return ("DisplayPort" if match.group(1).lower() == "displayport" else "HDMI", int(match.group(2)) if match.group(2) else None)
    for name in ("Headphones", "Speakers", "Analog"):
        if name.lower().rstrip("s") in label.lower():
            return name, None
    return "Output", None


@dataclass
class AppModel:
    sections: list[Section]
    section_index: int = 0
    row_index: int = 0
    rows_focused: bool = False
    pending_confirmation: Confirmation | None = None
    last_action: str | None = None
    running: bool = True
    web_address: str = ""
    web_runtime_available: bool = False
    tailscale_requested: bool = False
    tailscale_address: str | None = None
    tailscale_name: str | None = None
    tailscale_dns_name: str | None = None
    web_pin: str = ""
    web_port: int = 8787
    overlay_title: str = ""
    overlay_pages: list[list[str]] = field(default_factory=list)
    overlay_page: int = 0

    @property
    def current_section(self) -> Section:
        return self.sections[self.section_index]

    @property
    def current_row(self) -> SettingRow:
        return self.current_section.rows[self.row_index]

    def row(self, row_id: str) -> SettingRow:
        for section in self.sections:
            for row in section.rows:
                if row.id == row_id:
                    return row
        raise KeyError(row_id)

    def select(self, row_id: str) -> None:
        for section_index, section in enumerate(self.sections):
            for row_index, row in enumerate(section.rows):
                if row.id == row_id:
                    self.section_index = section_index
                    self.row_index = row_index
                    self.rows_focused = True
                    return
        raise KeyError(row_id)

    def show_overlay(self, title: str, text: str) -> None:
        lines = [line for paragraph in text.splitlines() for line in (textwrap.wrap(paragraph, width=58) or [""])]
        self.overlay_title = title
        self.overlay_pages = [lines[index:index + 11] for index in range(0, len(lines), 11)] or [[""]]
        self.overlay_page = 0

    def sync_web(self, enabled: bool, tailscale_enabled: bool, runtime_available: bool, pin: str = "") -> None:
        self.web_runtime_available = runtime_available
        self.tailscale_requested = tailscale_enabled
        if not enabled:
            self.web_pin = ""
        elif pin:
            self.web_pin = pin
        web = self.row("web-access")
        web.value = enabled
        port = self.row("web-port")
        port.value = str(self.web_port)
        port.available = not enabled
        port.reason = "Turn off the Web app before changing its listening port." if enabled else ""
        pin_row = self.row("web-pin")
        pin_row.available = enabled and runtime_available
        pin_row.value = self.web_pin or "Not shown"
        pin_row.description = (
            "Use this six-digit PIN to sign in." if self.web_pin
            else "Use your saved PIN. If you forgot it, use Reset Web app PIN to create a new one and sign out the current browser."
        )
        pin_row.reason = "Enable the Web app first." if not enabled else "The Web app did not start."
        pin_reset = self.row("web-pin-reset")
        pin_reset.available = enabled and runtime_available
        pin_reset.reason = "Enable the Web app first." if not pin_reset.available else ""
        tailscale = self.row("tailscale")
        tailscale.available = enabled and runtime_available and self.tailscale_address is not None
        tailscale.value = bool(tailscale_enabled and tailscale.available)
        tailscale.reason = (
            "" if tailscale.available
            else "The Web app did not start." if enabled and not runtime_available
            else "Tailscale is not installed or connected on this machine." if self.tailscale_address is None
            else "The Web app must be enabled first."
        )
        routes = []
        if enabled and runtime_available and self.web_address:
            routes.append(("LAN", self.web_address))
        if tailscale.value:
            dns_name = (self.tailscale_dns_name or "").removesuffix(".").lower()
            if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2}ts\.net", dns_name):
                dns_name = ""
            if dns_name:
                routes.append(("Tailscale name", f"https://{dns_name}:{self.web_port}"))
            label = f"Tailscale IP ({self.tailscale_name})" if self.tailscale_name and not dns_name else "Tailscale IP"
            routes.append((label, f"https://{self.tailscale_address}:{self.web_port}"))
        address = self.row("web-address")
        address.web_routes = tuple(routes)
        address.available = bool(routes)
        address.value = "See Field Note" if routes else "Unavailable" if enabled else "Not running"
        address.reason = "" if routes else "No enabled network address is available." if enabled and runtime_available else "The Web app did not start." if enabled else "Enable the Web app first."
        sign_in = self.row("browser-sign-in")
        sign_in.available = address.available
        sign_in.value = "Scan to open" if routes else "Unavailable"
        sign_in.qr_value = routes[0][1] if routes else None
        sign_in.reason = address.reason

    def dispatch(self, action: Action) -> bool:
        """Apply one action and report whether later queued input needs a render fence."""
        if self.overlay_pages:
            if action in (Action.BACK, Action.SELECT):
                self.overlay_pages = []
                return True
            elif action in (Action.DOWN, Action.RIGHT):
                self.overlay_page = min(len(self.overlay_pages) - 1, self.overlay_page + 1)
            elif action in (Action.UP, Action.LEFT):
                self.overlay_page = max(0, self.overlay_page - 1)
            return False
        if self.pending_confirmation:
            confirmation = self.pending_confirmation
            if action is Action.BACK:
                self.pending_confirmation = None
                return True
            elif confirmation.row_id in UNINSTALL_ROWS:
                return self._dispatch_uninstall_confirmation(confirmation, action)
            elif action is confirmation.confirm_action:
                self.pending_confirmation = None
                if confirmation.web_policy is not None:
                    enabled, tailnet = confirmation.web_policy
                    self.sync_web(enabled, tailnet, self.web_runtime_available)
                else:
                    self._apply(self.row(confirmation.row_id))
                return True
            return False

        if action is Action.BACK:
            if self.rows_focused:
                self.rows_focused = False
                self.row_index = 0
            else:
                self.running = False
            return True

        if not self.rows_focused:
            if action is Action.UP:
                self.section_index = (self.section_index - 1) % len(self.sections)
                self.row_index = 0
            elif action is Action.DOWN:
                self.section_index = (self.section_index + 1) % len(self.sections)
                self.row_index = 0
            elif action in (Action.RIGHT, Action.SELECT):
                self.rows_focused = True
                return True
            return False

        if action is Action.UP:
            self.row_index = max(0, self.row_index - 1)
        elif action is Action.DOWN:
            self.row_index = min(len(self.current_section.rows) - 1, self.row_index + 1)
        elif action is Action.LEFT:
            self.rows_focused = False
            self.row_index = 0
            return True
        elif action is Action.SELECT:
            return self._activate(self.current_row)
        return False

    def _activate(self, row: SettingRow) -> bool:
        if not row.available or row.kind is RowKind.READONLY:
            return False
        if row.id in UNINSTALL_ROWS:
            scope, _consequence = _uninstall_scope(row.id)
            self.pending_confirmation = Confirmation(
                row.id,
                "Uninstall Control Freak",
                f"Confirmation 1 of 3: begin uninstall review? No changes occur until all three confirmations complete. Selected path: {scope}.",
            )
            return True
        if row.id == "web-access":
            enable = not bool(row.value)
            tailnet = enable and self.tailscale_requested
            if not enable:
                message = "Disable the Web app? Browser sessions will disconnect, but local settings will remain available here."
            elif tailnet:
                message = "Enable the authenticated Web app on the local network and your Tailscale network? It will not be public. You can turn off Tailscale access separately."
            else:
                message = row.confirm
            self.pending_confirmation = Confirmation(row.id, row.label, message, web_policy=(enable, tailnet))
            return True
        if row.confirm:
            message = row.confirm
            if row.id == "batocera-service" and bool(row.value):
                message = "Disable the Batocera service? The Web app and background audio-output blacklist enforcement will stop. The local Control Freak app will remain available."
            self.pending_confirmation = Confirmation(row.id, row.label, message)
            return True
        self._apply(row)
        return False

    def _dispatch_uninstall_confirmation(self, confirmation: Confirmation, action: Action) -> bool:
        scope, consequence = _uninstall_scope(confirmation.row_id)
        if confirmation.stage == 1:
            if action is not Action.SELECT:
                return False
            self.pending_confirmation = Confirmation(
                confirmation.row_id,
                "Confirm retention choice",
                f"Confirmation 2 of 3: {scope}. {consequence} Press Right to explicitly confirm this exact retention choice, or Back to cancel.",
                stage=2,
                confirm_action=Action.RIGHT,
            )
            return True
        if confirmation.stage == 2:
            if action is not Action.RIGHT:
                return False
            self.pending_confirmation = Confirmation(
                confirmation.row_id,
                "Final uninstall confirmation",
                f"Confirmation 3 of 3: enter the exact controller sequence Up, Down, Left, Right, then Confirm to execute {scope}. Back cancels without changes.",
                stage=3,
                sequence=UNINSTALL_SEQUENCE,
            )
            return True
        if confirmation.stage != 3 or not confirmation.sequence:
            self.pending_confirmation = None
            return True
        expected = confirmation.sequence[confirmation.sequence_index]
        if action is expected:
            confirmation.sequence_index += 1
            if confirmation.sequence_index == len(confirmation.sequence):
                row = self.row(confirmation.row_id)
                self.pending_confirmation = None
                self._apply(row)
                return True
        else:
            confirmation.sequence_index = 1 if action is confirmation.sequence[0] else 0
        return False

    def _apply(self, row: SettingRow) -> None:
        if row.kind is RowKind.TOGGLE:
            row.value = not bool(row.value)
            if row.id == "tailscale":
                self.sync_web(bool(self.row("web-access").value), bool(row.value), self.web_runtime_available)
        elif row.kind is RowKind.CHOICE and row.choices:
            index = row.choices.index(str(row.value))
            row.value = row.choices[(index + 1) % len(row.choices)]
        elif row.kind is RowKind.ACTION:
            self.last_action = row.id


def web_ipv4(value: str, *, tailnet: bool = False) -> str | None:
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return None
    is_tailnet = address in ipaddress.IPv4Network("100.64.0.0/10")
    return str(address) if is_tailnet == tailnet and not address.is_loopback and not address.is_unspecified else None


def build_fixture_model(
    device_name: str = "BATMINI",
    ip_address: str = "192.168.1.87",
    connection_type: str = "Ethernet",
    tailscale_installed: bool = False,
    tailscale_address: str | None = None,
    tailscale_name: str | None = None,
    web_runtime_available: bool = False,
    tailscale_dns_name: str | None = None,
    web_pin: str = "",
    web_port: int = 8787,
    web_enabled: bool = False,
    tailscale_enabled: bool = False,
    tailscale_state: str = "Not installed",
    installed_version: str = "0.1.0-dev",
    update_channel: str = "stable",
    check_updates_daily: bool = True,
    update_status: str = "Check now",
    update_release: str | None = None,
    notes_available: bool = False,
    previous_version: str | None = None,
    service_enabled: bool = True,
    audio_outputs: list[dict[str, str]] | None = None,
    blocked_audio: list[str] | None = None,
) -> AppModel:
    lan_address = web_ipv4(ip_address)
    tailscale_address = web_ipv4(tailscale_address or "", tailnet=True)
    blocked = set(blocked_audio or [])
    output_types = [_audio_output_type(item["label"]) for item in audio_outputs or []]
    type_counts = {name: sum(output_type == name for output_type, _number in output_types) for name, _number in output_types}
    reserved_numbers = {
        name: {number for output_type, number in output_types if output_type == name and number is not None}
        for name, _number in output_types
    }
    assigned_numbers: dict[int, int] = {}
    for output_type, count in type_counts.items():
        if count == 1:
            continue
        used: set[int] = set()
        group = [index for index, value in enumerate(output_types) if value[0] == output_type]
        explicit = {
            number: min(
                (index for index in group if output_types[index][1] == number),
                key=lambda index: (audio_outputs or [])[index]["value"],
            )
            for number in reserved_numbers[output_type]
        }
        indexes = sorted(
            group,
            key=lambda index: (
                0 if index in explicit.values() else 1 if output_types[index][1] is None else 2,
                (audio_outputs or [])[index]["value"],
            ),
        )
        for index in indexes:
            assigned = output_types[index][1]
            if assigned is None or assigned in used:
                assigned = 1
                while assigned in used or assigned in reserved_numbers[output_type]:
                    assigned += 1
            used.add(assigned)
            assigned_numbers[index] = assigned
    audio_rows = []
    for index, (item, (output_type, number)) in enumerate(zip(audio_outputs or [], output_types)):
        if type_counts[output_type] == 1:
            suffix = "" if number is None else f" {number}"
        else:
            suffix = f" {assigned_numbers[index]}"
        audio_rows.append(
            SettingRow(
                f"audio-block:{item['value']}",
                f"Block audio from {output_type}{suffix}",
                item["label"],
                RowKind.TOGGLE,
                item["value"] in blocked,
                field_label="OUTPUT",
                field_value=item["label"],
            )
        )
    model = AppModel(
        sections=[
            Section(
                "overview",
                "Overview",
                "Current machine state and the few things that need attention.",
                [
                    SettingRow("device", "Machine", "The Batocera system currently running Control Freak.", RowKind.READONLY, device_name),
                ],
            ),
            Section(
                "display",
                "Display & Audio",
                "Cabinet-facing output settings with the active value always visible.",
                [
                    *audio_rows,
                    SettingRow("crt-mode", "CRT output profile", "Requires a compatible analog video configuration.", RowKind.CHOICE, "Off", ("Off",), False, "No compatible CRT profile was detected."),
                ],
            ),
            Section(
                "network",
                "Network & Web",
                "Local connectivity and optional browser access to this machine.",
                [
                    SettingRow("network-status", "Network", "Current local connection type.", RowKind.READONLY, connection_type if ip_address != "Offline" else "Offline", level="good"),
                    SettingRow(
                        "web-access",
                        "Web app",
                        "Run the optional Control Freak browser interface on this machine. Core settings remain available here when it is off.",
                        RowKind.TOGGLE,
                        False,
                        confirm="Enable the authenticated Web app on the local network? You can turn it off here at any time.",
                    ),
                    SettingRow("web-address", "Web address", "Focus this row to see the available URLs.", RowKind.READONLY, "Not running", available=False, reason="Enable the Web app first."),
                    SettingRow("web-port", "Web app port", "Choose the local HTTPS listening port while the Web app is off.", RowKind.CHOICE, str(web_port), ("8787", "8443", "9443")),
                    SettingRow("web-pin", "Web app PIN", "Use this six-digit PIN to sign in directly from the Web address.", RowKind.READONLY, web_pin or "Not configured", available=False, reason="Enable the Web app first."),
                    SettingRow("web-pin-reset", "Reset Web app PIN", "Create and display a new PIN and revoke every browser session.", RowKind.ACTION, "Reset PIN", available=False, reason="Enable the Web app first.", confirm="Reset the Web app PIN and require every browser to sign in again?"),
                    SettingRow("browser-sign-in", "Sign in on another browser", "Scan to open the sign-in page. Use your saved PIN or the one shown under Web app PIN. Signing in signs out the previous browser.", RowKind.READONLY, "Unavailable", available=False, reason="Enable the Web app first."),
                    SettingRow("tailscale-state", "Tailscale status", "Current local Tailscale daemon and login state.", RowKind.READONLY, tailscale_state),
                    SettingRow("tailscale-install", "Install Tailscale", "Download a checksum-verified official static build into Control Freak's managed data directory.", RowKind.ACTION, "Install", available=not tailscale_installed, reason="Tailscale is already installed." if tailscale_installed else "", confirm="Install Tailscale from the official static package service? Existing Tailscale installations are never replaced."),
                    SettingRow("tailscale-login", "Set up Tailscale", "Start or update login using this Batocera machine name. Tailnet ACLs decide whether advertised tags are permitted.", RowKind.ACTION, "Log in", available=tailscale_installed and tailscale_address is None, reason="Install Tailscale first." if not tailscale_installed else "Already connected." if tailscale_address else "", confirm=f"Set the Tailscale device name to {device_name} with no advertised tags? This may disconnect remote access. Keep this local controller UI or a console available for recovery."),
                    SettingRow("tailscale", "Tailscale access", "Allow the Web app on the existing tailnet without making it public.", RowKind.TOGGLE, False, available=False, reason="Tailscale is not installed or connected on this machine." if tailscale_address is None else "The Web app must be enabled first."),
                ],
            ),
            Section(
                "updates",
                "Updates",
                "Release channel, installed version, and a safe path back.",
                [
                    SettingRow("installed-version", "Installed version", "The immutable application release currently active.", RowKind.READONLY, installed_version),
                    SettingRow("update-channel", "Update channel", "Stable receives tested releases. Nightly receives newer changes sooner, with less testing.", RowKind.CHOICE, "Nightly" if update_channel == "nightly" else "Stable", choices=("Stable", "Nightly")),
                    SettingRow("check-updates-daily", "Check for updates daily", "Check the public signed release feed once per day. Daily checks never install.", RowKind.TOGGLE, check_updates_daily),
                    SettingRow("check-updates", "Check for updates", "Discover a signed release now. Installation requires a separate confirmation.", RowKind.ACTION, f"{update_release} available" if update_release else update_status, field_label="UPDATE ACTION", field_value="CHECK FOR UPDATES"),
                    SettingRow("whats-new", "What's new in this version", "Show authenticated release notes cached with the installed version.", RowKind.ACTION, "View notes" if notes_available else "Unavailable", available=notes_available, reason="" if notes_available else "This installed release has no verified offline release notes."),
                    SettingRow(
                        "rollback",
                        "Go back to the previous version",
                        "Restore the previous verified version. The current version is retained so this can be undone.",
                        RowKind.ACTION,
                        previous_version or "Unavailable",
                        available=previous_version is not None,
                        reason="" if previous_version is not None else "No previous version is stored on this machine.",
                        confirm=f"Go back to {previous_version}? The current version will become the previous version." if previous_version else "",
                    ),
                ],
            ),
            Section(
                "system",
                "System",
                "Diagnostics and carefully bounded machine actions.",
                [
                    SettingRow("batocera-service", "Batocera service", "Start Control Freak automatically with Batocera. This keeps the Web app and audio-output blacklist enforcement available in the background.", RowKind.TOGGLE, service_enabled, confirm="Enable the Control Freak Batocera service at startup?"),
                    SettingRow("uninstall-keep", "Uninstall; keep configuration", "Remove Control Freak while retaining device configuration for a later reinstall. Three explicit confirmations are required.", RowKind.ACTION, "Review uninstall"),
                    SettingRow("uninstall-all", "Uninstall; remove everything", "Remove Control Freak and all of its configuration, credentials, logs, and managed Tailscale files. Three explicit confirmations are required.", RowKind.ACTION, "Review removal", level="danger"),
                ],
            ),
        ],
        web_address=f"https://{lan_address}:{web_port}" if lan_address else "",
        web_runtime_available=web_runtime_available,
        tailscale_address=tailscale_address,
        tailscale_name=tailscale_name,
        tailscale_dns_name=tailscale_dns_name,
        web_pin=web_pin,
        web_port=web_port,
    )
    model.sync_web(web_enabled, tailscale_enabled, web_runtime_available, web_pin)
    return model
