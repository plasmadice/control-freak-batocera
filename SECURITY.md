# Security Policy

## Reporting

Please report vulnerabilities privately to the repository maintainers through Forgejo's private security contact or security advisory mechanism. Do not include signing keys, credentials, exploit details, or affected-user data in a public issue.

## Trust model

Forgejo is the source of truth. Public GitHub Releases at `plasmadice/control-freak-batocera` are an anonymous distribution mirror, not a trust root. The updater accepts only canonical metadata authenticated by the pinned release key and verifies exact artifact size/hash before bounded extraction. GitHub API fields and release-page text are untrusted discovery hints.

The built-in Pygame system's shared gamelist points to a minimal, validated launcher at `/userdata/roms/pygame/control-freak-launcher/control-freak.pygame`; it delegates only to the separately validated root-owned `/userdata/system/services/control_freak launch` service. Native launcher registration additionally requires the exact Pygame ROM parent and launcher directory to be installer-euid-owned and neither group- nor world-writable; otherwise registration remains local and never touches the ROM launcher tree. Application code, release content, and trust metadata remain below `/userdata/system/control-freak/app`; `/userdata/system/control-freak/library` retains only managed compatibility metadata and artwork. The service wrapper verifies its own signed relationship, the native Pygame registration and launcher, the managed registration files, and every runtime payload file before execution. The separate platform-managed gamelist policy still permits platform ownership and group write while rejecting world write. Private signing material must never be stored in this repository, GitHub, release artifacts, or GitHub Actions secrets.

Updates use HTTPS with fixed repository/API paths, bounded GitHub-owned redirects, timeouts, response limits, detached signatures, safe ZIP extraction, and the existing journaled installer. Rollback verifies the complete retained predecessor and preserves service enablement/running state.

The optional Web app uses a persistent device-local self-signed certificate and HTTPS only. A six-digit PIN is stored with versioned PBKDF2-HMAC-SHA256 parameters, and direct login uses atomic, persistent, device-wide exponential throttling with a bounded delay. The separate one-time `/pair` route remains short-lived. Session and pairing credentials are random, stored only as salted hashes, and sent in Secure, HttpOnly, SameSite cookies or explicit local pairing URLs. Session continuity is bound to conservative wall-clock and boot identity checks; credentials are revoked when rollback or reboot continuity cannot be established. This protects credentials from passive network capture, but it does not provide browser-trusted identity or prevent active first-use interception unless the user independently verifies and trusts the certificate.

The optional Tailscale installer accepts only a deliberately pinned version and architecture-specific SHA-256 digest embedded in Control Freak's signed release inputs. It downloads the exact static archive from `https://pkgs.tailscale.com/stable/`, bounds download and member sizes, validates the two-file archive layout, and writes a protected managed-install manifest covering the version, architecture, archive digest, and both installed binaries. Managed upgrades accept only a manifest-authenticated prior pin or the exact predecessor layout coupled to its byte-exact legacy service; unknown, partial, or tampered layouts are refused. Existing system or `/userdata/tailscale` installations are used but never overwritten, shell input is not used, device names and tags are allow-listed, and Control Freak does not request or persist Tailscale auth keys.

## Supported versions

Only releases whose signed metadata lists the running Batocera major version and Python `>=3.12,<3.15` (3.12 through 3.14) are supported. Development snapshots are unsupported.
