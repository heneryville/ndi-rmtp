# Config changelog

One entry per `config_version` bump, per appliance. This is the record of *what*
each generation contains; the web-UI footer (`config vN`) only tells you *which*
generation is currently live. Together they let an operator map a footer reading
back to an actual change.

**When you bump `config_version`** in `config.south.toml` or `config.north.toml`
(step 0 of [`deploy.md`](deploy.md)), add a line here under the matching
appliance in the same commit. Newest version on top. Keep each entry to the
version, the date, and what changed — call out any stream-key rotation
explicitly (which ward, old → new suffix) since that's the thing operators most
often need to trace.

## South (`config.south.toml`)

- **v10** — 2026-11-21 — Sacrament hymns (`sacrament_audio_dir`); first full deploy of the merged intro work (mic warning, MUTED badge). active_ward back to Jordan Willows 7th Ward after Test Ward testing. No keys changed.
- **v9** — 2026-11-21 — Intro screen: `intro_image` per ward + `intro_audio_dir` (hymns). Kept operator drift: quality medium, default preset Stand Far. No keys changed.
- **v8** — 2026-11-07 — Snow Springs Ward gets its own key again (`…-7jt7` → `xt63-…-dew5`). Its YouTube sign-in still binds the shared stream until it reconnects. Also first deploy of v7.
- **v7** — 2026-11-01 — Sacrament images switched to the new wheat cards (`sacrament/<ward>_sacrament.png`); old SVGs removed. No keys changed.
- **v6** — 2026-10-10 — Added `[youtube]` OAuth client (Snow Springs Stake Streaming)
  for the YouTube integration. Client ID ends `…apps.googleusercontent.com`; no keys changed.
- **v5** — 2026-09-13 — Pointed Snow Springs Ward at the Jordan Willows 7th
  key (`…-dew5` → `…-7jt7`); its own key was deleted in YouTube Studio. All
  three non-test South wards now share one key, so they share one channel.
- **v4** — 2026-09-07 — No config changes. Bumped to stamp the deploy that adds
  the `/camera` PTZ-only page (for wards encoding in OBS). No stream-key changes.
- **v3** — 2026-08-29 — Restored `quality = "high"` (1080p30 @ 6 Mbps); the
  appliance had been left on `medium` (3 Mbps). No stream-key changes.
- **v2** — 2026-08-15 — Added the `config_version` stamp; fixed Test Ward stream
  key to `5wtm-…-4xea`.
- **v1** — pre-2026-08-15 — Initial stamped generation (backfilled from git
  history; predates this changelog).

## North (`config.north.toml`)

- **v9** — 2026-11-22 — Lehi 25th Ward intro uses the ward's own art (`sacrament/lehi_25th_ward_intro_art.png`). No keys changed.
- **v8** — 2026-11-21 — Intro screen + hymns (`intro_image` per ward, `intro_audio_dir`), sacrament hymns (`sacrament_audio_dir`), pulpit-mic warning, MUTED badge. Kept the Pi's default preset Stand Far. No keys changed.
- **v7** — 2026-11-08 — First North deploy of v4–v6 (stream page steps, YouTube sign-in, wheat cards). Kept the Pi's operator picks: quality medium, default preset Pulpit Medium, active ward Pioneer Crossing. No keys changed.
- **v6** — 2026-11-01 — Sacrament images switched to the new wheat cards (`sacrament/<ward>_sacrament.png`); Lehi 25th keeps its own PNG. Old SVGs removed. No keys changed.
- **v5** — 2026-10-10 — Added `[youtube]` OAuth client (Snow Springs Stake Streaming)
  for the YouTube integration. Client ID ends `…apps.googleusercontent.com`; no keys changed.
- **v4** — 2026-09-07 — No config changes. Bumped to stamp the deploy that adds
  the `/camera` PTZ-only page (for wards encoding in OBS). No stream-key changes.
- **v3** — 2026-08-23 — Rotated Lehi 25th Ward stream key (`…-8zet` → `…-25rj`).
- **v2** — 2026-08-15 — Wired real ward stream keys + sacrament overlays; bumped
  for first North deploy.
- **v1** — pre-2026-08-15 — Initial stamped generation (backfilled from git
  history; predates this changelog).
