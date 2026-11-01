# Intro Screen ("Meeting will begin shortly") — Design

Date: 2026-11-01 · Branch: `intro`

## Goal

Let a ward start its stream early, while people gather, without broadcasting
the chapel. Viewers see a "meeting will begin shortly" screen in the ward's
familiar chapel artwork and hear Church hymn accompaniment. When the meeting
starts the operator turns the intro screen off and viewers cut to the camera —
on the same RTMP session, exactly like leaving sacrament mode.

## Decisions (from brainstorming)

| Question | Decision |
|---|---|
| When it's on | **Every Start begins on the intro** (for a ward that has an intro image). The operator never has to remember to turn it on. |
| Control shape | A **toggle like Sacrament**: obviously on (banner over the preview, distinct colour), one obvious button to turn it off. Two-way — the operator can go back to the intro if they cut over too early. |
| Look | **Mockup A**: same chapel illustration as the ward's sacrament overlay, text "&lt;Ward&gt; Sacrament Meeting / The meeting will begin shortly". Static, no clock or countdown. |
| Music | One **shared playlist** on the appliance, played in **random order**, looping until intro is turned off. |
| Music source | **Church piano accompaniment MP3s** from churchofjesuschrist.org/media/music. Not Tabernacle Choir albums (commercial, Content-ID matched; wards' streams have been blanked for them). |
| Camera | The camera is **on and connected** before Start, same as today. Intro reuses the sacrament plumbing: NDI frames pace the output; the intro still replaces video and hymn samples replace NDI audio. No camera-less generator. |
| Crash / auto-restart | The respawned encoder comes back in **the mode it was in**. *(Our call:)* this covers sacrament too, so a crash mid-sacrament no longer reveals the chapel — a change to today's reset-on-respawn. |
| Resume after a mistaken Stop | Resuming a broadcast starts **live**, not on the intro. |
| Which starts are "resumes" | *(Our call:)* the server decides: start live if the broadcast being started/reused already has an `actualStartTime` (it went live before), otherwise start on the intro. Wards without OAuth have no such signal and always start on the intro; the operator taps Begin Meeting. Intro state is not persisted across an app restart — the next Start uses the same rule. |
| Future | The same mechanism should later carry a "Technical difficulties" screen. Don't build it; don't make it hard. |

## Why the music source matters

Research 2026-11-01 (sources in the brainstorming transcript; key ones here):

- General Handbook 19.3.2 allows hymns as prelude; 19.4.3.2 names recordings
  from music.ChurchofJesusChrist.org as usable in meetings; 38.8.12 allows
  noncommercial Church use of Church-owned music.
- YouTube matches *recordings*, not songs. Church tech-forum reports show
  streams cut or claimed for commercial recordings; Church-owned accompaniment
  is the lowest-risk option available, not a guarantee.
- Claims mostly land on recordings left up after the stream. (Separate issue,
  out of scope here: GH 29.7 says delete stream recordings within a day; this
  app retains 7 days.)

Song pages embed direct, no-login CDN links of the shape
`https://assets.churchofjesuschrist.org/<hash>/<slug>_accompaniment_eng.mp3`
(~5.5 MB). The hash means links must be scraped from the song page, not built.

## How it works

### The encoder (C patch)

Intro is a third output mode alongside live and sacrament, in the same
`scripts/ndi-streamer-no-audio.patch`:

- `--intro_image PATH` — the intro still, loaded at startup like
  `--sacrament_image`.
- `--intro_audio_dir DIR` — directory of audio files; picked at random,
  decoded (libavformat/libavcodec are already linked), resampled to the
  encoder's sample format/rate, and fed to AAC in place of NDI audio. Next
  random track when one ends. Turning intro on starts a fresh random track
  rather than resuming mid-verse.
- `--start_mode live|intro|sacrament` — start the process already in that
  mode, so the very first frames YouTube receives are right (no signal race
  at spawn), and so auto-restart can restore any mode.
- Hymn samples are paced by incoming NDI audio frames, like sacrament's
  silence. *(Our call:)* if the camera sends no audio at all, intro is silent;
  that's the existing "camera audio not wired" failure, not a new one.
- A runtime control to enter/leave intro without restarting the process.
  `SIGUSR1`/`SIGUSR2` are taken (sacrament, mute). **Builder's call** how:
  another signal works for one more mode, but with "Technical difficulties"
  coming, a small line-based command channel (e.g. `mode live|intro|sacrament`
  on stdin) may age better. Whatever is chosen must keep the RTMP session
  alive across switches — that is the whole point.

Video while on the intro must keep the same CBR/GOP behaviour as the sacrament
still; A/V timestamps must stay on the shared NDI-timecode epoch (see the A/V
sync fix) or the switch back to live will drift. Mute applies to whatever is
being sent, hymns included.

### Python side

- `Ward.intro_image` in config, beside `sacrament_image`; same path rules,
  same SVG→PNG render path. Empty = no intro for that ward (Start goes straight
  to live, the intro button never shows).
- `Streamer` gains `intro_active`, a `set_intro_mode(enabled)` method, and
  passes the new flags on spawn. The auto-restart loop respawns with
  `--start_mode` set from the current mode (intro or sacrament); `audio_muted`
  still resets as today.
- `POST /api/intro` (`enabled: bool`) mirroring `/api/sacrament`; status
  responses include `intro_mode`.
- `/api/start` picks the initial mode by the "which starts are resumes" rule
  above.
- Intro and sacrament are mutually exclusive. While on the intro the Sacrament button
  is hidden; while in sacrament the intro button is hidden.

### Stream page

Mirror the sacrament pattern in `index.html` / `_ptz.html` / `style.css`:

- `body[data-intro]` drives visibility, like `data-sacrament`.
- A banner over the preview — e.g. **"INTRO — viewers see 'Meeting will
  begin shortly'"** — in its own colour (not sacrament purple).
- Action bar while on the intro: **▶ Begin Meeting** (turns intro off) · Mute · Stop.
  While live: an **Intro** button alongside Sacrament.
- `static/mock.js` learns `/api/intro` so the page can be worked on with
  `?mock=1`.

### Artwork

One new SVG per ward in `sacrament/`, derived from that ward's sacrament SVG
(same chapel scene, new text). Referenced from each ward's `intro_image` in
the config templates.

### Hymns on the appliance

- A committed list (title + song-page URL) of ~12 well-known hymns suited to
  prelude.
- A script that scrapes each page for the `_accompaniment_eng.mp3` link and
  downloads into the appliance's hymns directory; idempotent (skips files
  already present). Run by `install.sh`; MP3s are **not** committed to git.
- `[stream] intro_audio_dir` in config, defaulting to that directory. An empty
  or missing directory means intro plays silence — the stream must still start.

## Goals, non-goals, anti-goals

- **Goal:** stream starts early on a dignified screen with hymns; one tap to
  go live; one tap back if it was too soon.
- **Non-goal:** countdowns, now-playing titles, per-ward playlists, operator
  track picking, the Technical difficulties screen itself.
- **Anti-goals (failure even if it "works"):**
  - Any switch that restarts the encoder or opens a new RTMP session.
  - An auto-restart that drops a live meeting back onto hymns.
  - Chapel audio leaking under the hymns while on the intro.
  - A missing hymn file or image that stops a Start from going out.

## Left to the builder

- The runtime control mechanism (signal vs command channel), within the
  constraints above.
- Exact banner wording/colour and button labels.
- Which ~12 hymns, as long as they're Church accompaniment recordings.
- Test shape, following the existing streamer/route/template-invariant tests.
