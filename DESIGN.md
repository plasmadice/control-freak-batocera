# Design direction

## Web: Arcade Control desktop dashboard

The browser uses the Docker-era dashboard at Arcade Control `0ec6a30` as its visual reference; the controller app below keeps its own design. Rendered comparisons use synthetic cabinet data.

- **Palette:** navy ground `#0b1622`, panel `#132231`, raised panel `#182b3c`, border `#31485a`, text `#f3f7f8`, secondary text `#a8bac7`, lavender selection and focus `#b39af7`, green health `#6bd8a3`.
- **Structure:** product masthead and utility actions, grouped Operate / Library / System rail, three compact cabinet summary cards, and one selected workspace. On smaller viewports the rail becomes a horizontally scrollable strip of compact groups, in the same keyboard and reading order as on desktop.
- **Music:** familiar Library & playback / Profiles navigation, an explicit active profile, a Now playing panel, bounded track browsing, and separate playlist and native favorites views. Viewing a profile never changes playback. Paths and track names wrap rather than clipping.
- **Controls:** 44-pixel browser targets, native form elements, visible lavender focus, normal page navigation, and no auto-refresh that interrupts an in-progress edit.

## Technical field guide (Batocera app)

Control Freak should read like a precise service tool built for a television, not a web dashboard enlarged to 720p and not an imitation arcade menu.

### Visual system

- **Palette:** deep blue-black shell, layered slate panels, warm off-white text, amber for active focus and section location, teal for healthy or enabled state, red only for actionable faults.
- **Typography:** sturdy humanist sans, large enough for couch use; uppercase micro-labels provide orientation, while titles and descriptions remain sentence case.
- **Density:** four settings rows per 720p viewport. Descriptions appear once in the row and once as focused contextual help only when the extra space improves comprehension.
- **Signature move:** the settings index behaves like a field-guide thumb index. Numbered sections remain visible while the right side exposes the selected setting as a short field note.

### Interaction rules

- Focus is always visible as a two-pixel amber outline.
- Moving right enters the settings rows; moving left returns to the section index.
- Disabled values explain why they are unavailable.
- Potentially disruptive actions use a confirmation layer with explicit consequences.
- Uninstall uses three sequential, scope-bound confirmations; controller replay and browser session replay cannot skip a stage.
- Color reinforces labels and never carries meaning alone.
- Stable is the default update channel; nightly is explicit.

### Avoid

- neon arcade nostalgia
- simulated terminals, CRT effects, or skeuomorphic control panels
- card grids used as navigation
- tiny dashboard typography
- icon-only controls
- continuous animation
