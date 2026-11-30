# Control Freak

Control Freak is a controller-first local settings and management application for Batocera. The primary interface is a full-screen Pygame application launched from EmulationStation; the optional authenticated web interface is disabled by default.

Control Freak is an independent community project. It is not affiliated with, endorsed by, or supported by Batocera.linux or GitHub.

## Current functionality

- Control Freak artwork in EmulationStation without an in-app header icon
- controller navigation using Batocera's EmulationStation mappings (South confirms, East goes back; Start/Select do nothing)
- authenticated local Web app and optional existing-tailnet access
- direct six-digit PIN sign-in, a sign-in QR in the local app, and configurable HTTPS ports
- Docker-era dashboard layout for cabinet uptime, storage, and read-only Batocera settings
- Music workspace with native EmulationStation Now playing, profile browsing, track search, playlists, and favorite songs
- UI-driven Tailscale installation and login without storing tailnet auth keys
- persistent audio-output blacklist enforcement without changing physical audio configuration
- Batocera service enablement and lifecycle management
- local and Web uninstall flows with three separate confirmations and explicit keep-configuration/remove-everything choices
- anonymous signed updates from public GitHub Releases, authenticated offline release notes, and one verified rollback target

## Compatibility

The current release format requires Python 3.12 through 3.14, OpenSSL, `qrcode`, `pygame-ce`, Linux `memfd` sealing, and Batocera's `batocera-services`/`start-stop-daemon` environment. Each signed release metadata file lists the exact supported two-digit Batocera versions; the updater refuses an incompatible release. Hardware compatibility still depends on Batocera's SDL, display, PulseAudio, and controller support.

## Batocera installation

When enabling the Web app, the confirmation lists which networks will have access. Focus or hover over **Network & Web → Web address** to see the enabled routes in the Field Note. **Sign in on another browser** opens the PIN form; signing in replaces the previous browser session. Use your saved PIN if it is no longer shown. On the same Web address, browser sign-in survives ordinary upgrades and closing the browser for up to seven idle days, with a 30-day maximum. A Batocera reboot, sign-out, or PIN reset ends the session. An ordinary upgrade does not change the saved PIN. Resetting it in the Batocera app creates a new PIN and signs out the current browser. If your phone cannot reach the LAN QR destination, use an enabled tailnet URL from the Field Note instead.

The direct Web URLs use a device-local self-signed certificate even when opened by Tailscale DNS name. A warning-free tailnet URL would require [Tailscale Serve](https://tailscale.com/kb/1242/tailscale-serve) with [tailnet HTTPS certificates](https://tailscale.com/kb/1153/enabling-https). Serve is not managed by Control Freak: its loopback proxy would need to obey the same Tailscale access setting as a direct tailnet connection. A publicly trusted certificate for the tailnet name does not cover the direct IP URLs; the certified host name appears in public certificate transparency logs even though Serve itself is private.

The manifest-driven installer registers Control Freak in Batocera's built-in `pygame` EmulationStation system when the shared filesystem supports atomic path exchange and the exact `/userdata/roms/pygame` directory is owned by the installer euid and is not group- or world-writable. Native registration places only a minimal service dispatcher at `/userdata/roms/pygame/control-freak-launcher/control-freak.pygame` so EmulationStation's scanner can discover it. Otherwise the installer uses a dedicated root-owned local EmulationStation system and leaves both the shared Pygame gamelist and ROM launcher tree untouched. Immutable releases live below root-owned `/userdata/system/control-freak/app/releases`; an atomic `current.json` selects the active release.

```bash
python3 deploy/install_batocera.py --source . --release-id 0.1.18 --channel stable
```

The scanner-visible launcher invokes `/userdata/system/services/control_freak launch` and contains no application code or trust metadata. The application, launcher, Control Freak library metadata, registration strategy, and root-owned service wrapper must pass strict validation. The platform-managed native Pygame gamelist may be platform-owned and group-writable, but must be a non-symlinked regular file that is not world-writable. Cryptographic verification starts in the service wrapper, which validates the selected registration strategy and signed runtime before executing it. The installer migrates the former `/userdata/roms/pygame/control-freak` and dedicated `controlfreak` layouts while preserving unrelated Pygame games and mutable play metadata.

## Uninstall safety

Both the controller UI and authenticated Web app require three distinct confirmations before uninstall starts: confirm uninstall intent, explicitly confirm either **keep configuration** or **remove everything**, then complete a final destructive-action challenge bound to that same choice. Back or cancel at any stage makes no system change. Keep configuration removes the app and registration but retains device configuration for reinstall; remove everything also removes Control Freak configuration, credentials, logs, and its managed Tailscale files without touching unrelated services or Tailscale installations.

For native Pygame registration, uninstall transactionally removes the shared gamelist entry and then restarts EmulationStation before the launched app exits, so the replacement process can only scan the clean state and the old cached library cannot rewrite stale records. A failed refresh rolls the gamelist change back. If an older uninstall already left exactly the known former-native and current-native stale records while every managed target is absent, the installer can remove only that bounded duplicate with `python3 deploy/install_batocera.py --recover-stale-registration`; unrelated games and metadata are preserved, and ambiguous or live registrations are refused. A subsequent ordinary install performs the same narrowly bounded recovery when it proves the appliance is otherwise uninstalled.

## Updates

The Updates screen supports Stable and Nightly channels. Manual checks always perform fresh discovery and require confirmation before installation. Daily checks only mark availability. Installed release notes are cached with their detached signature and remain available offline. Rollback is shown only when the installer can completely verify a retained predecessor.

Public discovery is credential-free at `plasmadice/control-freak-batocera` GitHub Releases. Forgejo remains the authoritative source repository; GitHub is a public mirror/publication endpoint. GitHub API fields and GitHub-rendered notes are never security authority—the pinned project key authenticates canonical metadata that binds the artifact, compatibility, notes, and runtime trust statement.

See [RELEASING.md](RELEASING.md) for deterministic build/sign/publish steps and [SECURITY.md](SECURITY.md) for the trust model.
Hardware-only service, Tailscale, and uninstall checks are recorded in [BATOCERA_VALIDATION.md](BATOCERA_VALIDATION.md).

## Run locally

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q
.venv/bin/control-freak --windowed
```

## Controls

- D-pad / arrow keys: move
- South / Enter / Space: confirm
- East / Escape / Backspace: back
- Start and Select: no action

## License

GPL-3.0-or-later.
