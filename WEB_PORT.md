# Arcade Control → Control Freak web app

References: Arcade Control’s Forgejo archive, Docker-era `0ec6a30` (2.10.0) and imported pre-Docker `e7c8956`. The comparison uses `hub.py`, `agent/arcade_agent.py`, `config-schema.json`, and the Docker-era README. Keep the Docker dashboard’s cabinet identity and navigation by task; do not bring its fleet selector or hub dependency into Control Freak.

| Area | Legacy capability | Control Freak path |
| --- | --- | --- |
| Settings | Curated Batocera/EmulationStation config, validation, restart hints, rollback | Started in the web app with a read-only allowlist. Add per-setting edits with stale-write checks, then preview, backup and recovery for settings that require a frontend restart or reboot. No raw config editor. |
| Controls and health | Cabinet state, volume/mute, controlled game exit, frontend/power actions, health and logs | Start with read-only activity and health; add local, confirmed controls with idle/play-state checks. Keep the existing audio blacklist. |
| Games, platforms, music | Play history/favorites, hidden platforms and collections, music library/profiles, player controls | Music now has per-cabinet profile browsing, track search and pagination, playlist and native favorites listings, and best-effort detection of the audio file held open by EmulationStation, including its stock loop. Durable history, playback controls, profile switching/editing and favorite edits are not part of this slice. Keep fleet transfers and bulk destructive actions out of the port. |
| Optional integrations | Sunshine, ROM sources, application settings transfers, setup/tweaks | Revisit separately after local features. Do not depend on a central hub, SSH bootstrap, Proxmox, a separate container, or credentials tied to one installation. |

## Direction contract: browser dashboard

**Thesis:** Restore the Docker dashboard as a per-cabinet workspace, not the controller app enlarged for a browser.

**Own-world:** Use Arcade Control 2.10’s dark navy shell, blue layered panels, lavender selection and machine identity, and grouped navigation. Keep the rounded inset rows and compact controls.

**Story:** See cabinet status first, then open Music and move between playback information and profiles without changing cabinet state.

**First viewport:** Header with product name and utility actions; an Operate / Library / System rail beside the cabinet summary and the selected workspace. On narrow screens the groups scroll horizontally; the Music workspace remains easy to reach.

**Form:** `seed: none (pinned)` — “Use that design instead” and “Especially the Music tab.” Rendered reference: Docker-era `0ec6a30`, using synthetic cabinet data.

**Finish:** unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance

The Batocera app remains focused on controller-friendly local settings and browser access; the browser owns detailed inspection and editing. The existing Control Freak PIN and local service remain the access and write boundaries. No new persistent store is needed for this slice.

Private HTTPS remains separate from feature porting. Add a Serve option only if it can distinguish and gate proxy traffic, preserve PIN/CSRF checks, and remove only its own route when access is turned off. Never use Funnel for the cabinet UI.
