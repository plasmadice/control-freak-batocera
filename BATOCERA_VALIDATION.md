# Batocera validation checklist

These checks require Haku's disposable Batocera 43/44 appliance. They are intentionally not claimed by the host-only test suite.

## Web app

1. Enable the Web app, record the displayed PIN, and open the shown HTTPS address. Confirm the root shows the PIN form and a correct PIN opens the dashboard.
2. Scan **Pair another browser** separately. Confirm `/pair` creates a session once and the same link is then rejected.
3. Disable the Web app, select each offered port (8787, 8443, 9443), re-enable it, and verify the service restarts on only the selected port. Check that an occupied port fails visibly and restores the previous configuration.
4. Reboot with the service enabled and confirm the saved port and PIN remain valid. The PIN hash, pairing credential, session credential, and TLS private key must remain mode 0600 below `/userdata/system/control-freak`.

## Tailscale

1. Test first with no `/usr/bin/tailscale`, `/userdata/tailscale/tailscale`, or managed Control Freak Tailscale directory. Install from the UI on every supported CPU architecture. Confirm the official archive checksum is checked, `control_freak_tailscale` starts, and a failed download can be retried.
2. Complete browser login, then verify the displayed backend state, device name, IPv4 address, and tags. Test a permitted `tag:` value and an ACL-rejected tag. Control Freak must not ask for or persist a Tailscale auth key.
3. Repeat with a pre-existing system or `/userdata/tailscale` installation. Control Freak must use it without replacing its binaries or service.
4. Run Uptime Kuma simultaneously. It has no direct integration with Control Freak; validate only that its chosen port does not collide with the configured Web app port and that both remain reachable through the tailnet.
5. Remove Control Freak with **keep configuration**. Tailscale is intentionally left installed because other services such as Uptime Kuma may depend on it. Reinstall and confirm state is recovered. Then use **remove everything** on a disposable image and verify the managed Tailscale service and Control Freak state tree are removed.
6. Before making the appliance tailnet-only, verify a second recovery path (local controller UI or console). Changing tailnet ACLs, tags, key expiry, DNS, routes, or removing Tailscale can otherwise make a LAN-inaccessible appliance unreachable. Control Freak does not currently offer Tailscale removal or LAN disabling for this reason.

## Lifecycle and branding

1. Upgrade from the last signed release and verify both native and dedicated EmulationStation registration strategies retain unrelated games and play metadata.
2. Confirm the EmulationStation tile and installed package art show only the CF mark with no spelled-out wordmark.
3. Exercise both uninstall choices from the controller UI. **Keep configuration** must allow a later reinstall to recover settings. **Remove everything** must delete configuration and managed Tailscale data while retaining only the private lifecycle lock/state directory needed to serialize safe reinstall and recovery; it must refuse symlinked, foreign-owned, or writable trust-boundary paths.
