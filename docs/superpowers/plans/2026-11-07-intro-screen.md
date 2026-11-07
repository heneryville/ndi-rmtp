# Intro Screen Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every Start opens on a "meeting will begin shortly" card with Church hymn accompaniment; one tap cuts to the camera on the same RTMP session, one tap goes back.

**Architecture:** The encoder gets a third output mode (`live | sacrament | intro`) selected at spawn by `--start_mode` and switched at runtime by `mode <name>` lines on its stdin. In intro, the card replaces video and decoded hymn samples overwrite the NDI audio frame in place, so pacing and the shared-timecode PTS are untouched. Python tracks one `mode` string, writes it to stdin, and respawns into the same mode after a crash.

**Tech Stack:** C (libavformat/libavcodec/libswresample, pthreads), Python 3 / FastAPI / asyncio, htmx page, headless-Chrome overlay renderer.

**Spec:** `docs/superpowers/specs/2026-11-01-intro-screen-design.md`

## Global Constraints

- Any mode switch must keep the subprocess and RTMP session alive. Never restart the encoder to change mode.
- Auto-restart respawns in the mode it was in (intro, sacrament or live); mute still resets to unmuted.
- Resuming a broadcast that already went live (`actualStartTime` set) starts **live**; every other Start starts on **intro**.
- Intro and sacrament are mutually exclusive.
- Missing hymn files or a missing intro image must never stop a Start from going out (silence / straight to live instead).
- Hymns: Church piano accompaniment MP3s only (`*_accompaniment_eng.mp3` from churchofjesuschrist.org/media/music), never Tabernacle Choir. MP3s are not committed.
- Intro card text (already rendered as the "hold" card): `<WARD>` / "Sacrament Meeting" / "The meeting will begin shortly." / "Thank you for joining us."
- Comments: one line, the *why* only (user rule).
- `cyndilib` stays an optional import (see CLAUDE.md).

## Review Focus

1. **Hymn dir missing, empty, or holds a corrupt MP3** — intro plays silence and the stream still starts; a bad file is skipped, not fatal. (Task 3 manual check; Task 4 `test_start_with_missing_hymn_dir_still_spawns`; Task 2 `install.sh` treats fetch failure as a warning.)
2. **Ward with no `intro_image`** — Start goes straight to live, the Intro button never shows. (Task 4 `test_intro_without_image_starts_live`; Task 6 `test_intro_button_hidden_without_intro`.)
3. **Crash after Begin Meeting** — respawn is live, not hymns; crash mid-sacrament respawns in sacrament. (Task 4 `test_auto_restart_restores_mode`.)
4. **Stop then Start into the same, already-live broadcast** — starts live. (Task 5 `test_start_resume_of_live_broadcast_starts_live`.)
5. **Mode change while the encoder just exited (stdin closed)** — no 500; desired mode recorded for the respawn. (Task 4 `test_set_mode_after_exit_is_recorded`.)

---

### Task 1: Config fields and intro artwork

**Files:**
- Modify: `src/ndi_rmtp/config.py` (`Ward`, `StreamConfig`)
- Modify: `scripts/render-overlays.py` (`COPY["hold"]` → `COPY["intro"]`)
- Delete: `sacrament/*_hold.png`; Create: `sacrament/*_intro.png` (rendered)
- Modify: `config.south.example.toml`, `config.north.example.toml` (each ward gets `intro_image = "sacrament/<slug>_intro.png"`; `[stream] intro_audio_dir`)
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `Ward.intro_image: str = ""`; `StreamConfig.intro_audio_dir: str = "/opt/ndi-rmtp/hymns"`.

- [ ] **Step 1: Write failing tests** — `test_ward_intro_image_round_trips` (load a config with `intro_image = "sacrament/x_intro.png"`, save, reload, value equal) and `test_intro_defaults` (a config without either key loads with `intro_image == ""` and `intro_audio_dir == "/opt/ndi-rmtp/hymns"`).
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py -k intro -v` — expect FAIL (unexpected attribute).
- [ ] **Step 3: Add the two fields.**
- [ ] **Step 4: Rename the renderer kind** `hold` → `intro` (copy unchanged), re-run `uv run python scripts/render-overlays.py`, `git rm sacrament/*_hold.png`. Add `intro_image` to every ward in both example templates.
- [ ] **Step 5: Run** `uv run pytest -q --ignore tests/test_integration.py` — all pass.
- [ ] **Step 6: Commit** `Intro card: config fields and rendered artwork`.

### Task 2: Hymn list and fetcher

**Files:**
- Existing: `scripts/hymns.txt` — 13 song-page URLs, already checked 2026-11-07 (each has an `AUDIO_ACCOMPANIMENT` asset).
- Create: `scripts/fetch-hymns.py` (stdlib only: `urllib`, `re`)
- Modify: `scripts/install.sh` (after the app rsync)
- Test: `tests/test_fetch_hymns.py`, fixture `tests/fixtures/hymn_page.html` (trimmed real song page with both `AUDIO_ACCOMPANIMENT` and `AUDIO_VOCAL_CONGREGATION` entries)

**Interfaces:**
- Produces: `accompaniment_url(html: str) -> str | None` — the `distributionUrl` of the page's `"assetType":"AUDIO_ACCOMPANIMENT"` entry. Don't match on file names: hosts (`assets.churchofjesuschrist.org`, `media2.ldscdn.org`) and names (`…_accompaniment_eng.mp3`, `…-instrumental-192k-eng.mp3`) vary, and `…_vocal_accompaniment_eng.mp3` is the sung version; `main(list_path: Path, dest: Path) -> int` — downloads each to `dest/<basename>`, skips existing files, logs and continues on a per-hymn failure, returns 0 if at least one file is present afterwards.

- [ ] **Step 1: Write failing tests** — `test_accompaniment_url_picks_accompaniment_not_vocal` (fixture → exact URL), `test_accompaniment_url_none_when_absent`, `test_main_skips_existing` (pre-create the file, monkeypatch `urllib.request.urlopen` to fail if called for it).
- [ ] **Step 2: Run** `uv run pytest tests/test_fetch_hymns.py -v` — FAIL (module missing). Import via `importlib` from the script path, as the filename has a dash.
- [ ] **Step 3: Implement.** Send a browser `User-Agent`.
- [ ] **Step 4: Hook install.sh**: `python3 "$PROJECT_ROOT/scripts/fetch-hymns.py" "$PROJECT_ROOT/scripts/hymns.txt" "$INSTALL_ROOT/hymns" || say "WARNING: hymn download failed; intro will be silent"`. `$INSTALL_ROOT/hymns` sits outside `app/` so `rsync --delete` keeps it.
- [ ] **Step 5: Run** tests, then `python3 scripts/fetch-hymns.py scripts/hymns.txt /tmp/hymns && ls /tmp/hymns` — expect 13 MP3s of 4–8 MB.
- [ ] **Step 6: Commit** `Hymn list and idempotent accompaniment fetcher`.

### Task 3: Encoder — intro mode, hymn player, stdin control

Work in `build/ndi_streamer` of the **main checkout** (the worktree has no `build/`), then copy the regenerated patch into this branch.

**Files:**
- Create: `build/ndi_streamer/src/hymns.c`, `src/hymns.h` (picked up by the existing `file(GLOB SOURCES src/*.c)`)
- Modify: `build/ndi_streamer/src/ndi_streamer.c`
- Modify: `scripts/ndi-streamer-no-audio.patch` (regenerated)

**Interfaces:**
- CLI produces: `--intro_image PATH`, `--intro_audio_dir DIR`, `--start_mode live|sacrament|intro` (default `live`).
- Stdin produces: lines `mode live`, `mode sacrament`, `mode intro`; unknown lines ignored with a `[control]` stderr note; EOF ends the reader thread, mode stays as-is. On every change print `[mode] <name>` to stderr (Python tests and the Pi check rely on it).
- SIGUSR1 handler is removed (stdin replaces it); SIGUSR2 mute unchanged.
- `hymns.h`:
  - `HymnPlayer *hymn_open(const char *dir)` — NULL when dir missing or has no `*.mp3`.
  - `void hymn_restart(HymnPlayer *p)` — next fill starts a new random track.
  - `void hymn_fill(HymnPlayer *p, uint8_t *data, int channel_stride_bytes, int channels, int nb_samples, int sample_rate)` — writes FLTP floats into the NDI v3 audio frame layout; at track end moves to another random track; on any decode error skips that file; silence if nothing decodes.
  - `void hymn_close(HymnPlayer **p)`.
  Implementation: libavformat demux (`av_find_best_stream` for audio — the MP3s carry an mjpeg cover-art stream) + decoder; files are 44.1 kHz stereo, so `swr` to FLTP at the frame's rate/channels (re-init when they change), `AVAudioFifo` buffer.

- [ ] **Step 1: Replace the two flags with `static volatile sig_atomic_t output_mode`** (`MODE_LIVE 0`, `MODE_SACRAMENT 1`, `MODE_INTRO 2`), initialised from `--start_mode`; start a detached pthread that reads stdin lines and sets it.
- [ ] **Step 2: Video** — when mode ≠ live, use `sacrament_frame` or `intro_frame` (lazy-loaded like today via `load_image_as_yuv420p`); a mode whose image is missing falls back to live, as sacrament does now.
- [ ] **Step 3: Audio** — on entering intro, `hymn_restart`. In intro, `hymn_fill` into `a_frame.p_data` (stride `a_frame.channel_stride_in_bytes`); in sacrament, zero as today; then if `audio_muted`, zero (mute silences hymns too).
- [ ] **Step 4: Build** `cmake --build build/ndi_streamer/build --parallel` — no warnings from new code; `./build/ndi_streamer/build/ndi-streamer --help` lists the three flags.
- [ ] **Step 5: Smoke test without a camera** — `printf 'mode intro\nmode bogus\n' | ndi-streamer -n 127.0.0.1:1 -f flv -o /tmp/x.flv --intro_audio_dir /tmp/hymns --start_mode intro` prints `[mode] intro` at start, a `[control]` note for `bogus`, and does not crash on EOF. Repeat with `--intro_audio_dir /nonexistent` — no crash. Put one zero-byte `bad.mp3` in a dir with a good one — no crash.
- [ ] **Step 6: Regenerate the patch** — `git -C build/ndi_streamer add -N src/hymns.c src/hymns.h && git -C build/ndi_streamer diff > scripts/ndi-streamer-no-audio.patch` (`add -N` so the new files are in the diff), copy it into the worktree, and confirm it applies to a clean clone: `git clone -q https://github.com/alim-zanibekov/ndi_streamer /tmp/ns && git -C /tmp/ns apply --check <patch>`.
- [ ] **Step 7: Commit** `Encoder: intro mode with hymns, stdin mode control, --start_mode`.

### Task 4: Streamer — one mode, stdin control, mode-preserving restart

**Files:**
- Modify: `src/ndi_rmtp/streamer.py`
- Modify: `tests/fixtures/fake_ndi_streamer.py` (a daemon thread echoes each stdin line to stderr as `[fake-stdin] <line>`)
- Test: `tests/test_streamer.py`

**Interfaces:**
- Consumes: Task 1 fields; Task 3 CLI/stdin contract.
- Produces:
  - `build_args(..., sacrament_image: Path | None = None, intro_image: Path | None = None, intro_audio_dir: Path | None = None, start_mode: str = "live")` — adds `--intro_image`, `--intro_audio_dir`, `--start_mode`.
  - `INTRO_PNG_CACHE = Path("/tmp/ndi-rmtp-intro.png")`, rasterized at start like the sacrament card.
  - `Streamer.mode -> str` property; `async set_mode(mode: str) -> None` (idempotent; writes `mode <name>\n` to `proc.stdin`; on `BrokenPipeError`/`ConnectionResetError`/no proc just records it; raises `RuntimeError` for a mode whose image this run doesn't have, and for `sacrament` while in `intro` or vice versa — message: "Begin the meeting first." / "Exit sacrament first.").
  - `set_sacrament_mode(enabled)` and `set_intro_mode(enabled)` are thin wrappers (`enabled=False` → `live`).
  - `start(source, stream_key, quality, mode: str = "live")` — downgrades `intro`/`sacrament` to `live` when that image is missing; spawns with `stdin=PIPE`; sets `self._mode` to the effective mode. `_retry_loop` passes the current `self._mode`. `stop()` resets to `live`.
  - `StreamerStatus` gains `intro_mode: bool` and `intro_available: bool` (`to_dict` includes both; `sacrament_mode` keeps its meaning).

- [ ] **Step 1: Write failing tests**
  - `test_build_args_intro_flags` — `start_mode="intro"`, both intro paths → `--start_mode intro`, `--intro_image P`, `--intro_audio_dir D` present; default call has `--start_mode live` and no intro flags.
  - `test_set_mode_writes_stdin_line` — fake streamer reaches STREAMING; `set_intro_mode(False)` then `set_intro_mode(True)` → log tail contains `[fake-stdin] mode live` then `[fake-stdin] mode intro`; a second `set_intro_mode(True)` writes nothing.
  - `test_intro_and_sacrament_exclusive` — in intro, `set_sacrament_mode(True)` raises `RuntimeError("Begin the meeting first.")`.
  - `test_auto_restart_restores_mode` — `auto_restart=True`, `restart_backoff_s=[0]`; set mode `sacrament`, fake exits rc=1 → respawn argv has `--start_mode sacrament`; then `live` → crash → `--start_mode live`. Inspect argv via a `_next_spawn` hook that records calls.
  - `test_intro_without_image_starts_live` — ward with `intro_image=""`, `start(mode="intro")` → `streamer.mode == "live"`, `status().intro_available is False`.
  - `test_start_with_missing_hymn_dir_still_spawns` — `intro_audio_dir="/nonexistent"` → reaches STREAMING.
  - `test_set_mode_after_exit_is_recorded` — kill the fake, then `set_intro_mode(False)` → no exception, `streamer.mode == "live"`.
- [ ] **Step 2: Run** `uv run pytest tests/test_streamer.py -k "mode or intro" -v` — FAIL.
- [ ] **Step 3: Implement.** Keep the lock rules: never `await proc.wait()`/`sleep` under `_lock`; `stdin.write` without `drain()` (lines are tiny).
- [ ] **Step 4: Run** `uv run pytest -q --ignore tests/test_integration.py` — all pass.
- [ ] **Step 5: Commit** `Streamer: single output mode over stdin; restart keeps the mode`.

### Task 5: Broadcast "went live" signal and API routes

**Files:**
- Modify: `src/ndi_rmtp/youtube_api.py` (`Broadcast.actual_start: datetime | None` from `snippet.actualStartTime`)
- Modify: `src/ndi_rmtp/broadcasts.py` (`Prepared.went_live: bool = False`, set from the chosen broadcast in `_prepare_picked` and `_prepare`; `False` when created)
- Modify: `src/ndi_rmtp/app.py` (`/api/start`, new `/api/intro`, `/api/sacrament` error mapping)
- Test: `tests/test_broadcasts.py`, `tests/test_routes.py`

**Interfaces:**
- Consumes: `Streamer.start(..., mode=)`, `set_intro_mode`, `set_sacrament_mode` (Task 4).
- Produces: `POST /api/intro` form `enabled: bool` → `{"ok": true, "intro_mode": bool}`; `RuntimeError` → 400 with its message (same as `/api/sacrament`). `/api/start` passes `mode="live" if prepared and prepared.went_live else "intro"`.

- [ ] **Step 1: Write failing tests**
  - `test_prepare_reports_went_live` (broadcasts) — reused broadcast whose API item has `actualStartTime` → `went_live is True`; freshly created → `False`.
  - `test_start_new_broadcast_starts_on_intro` (routes) — fake manager returns `went_live=False` → streamer `start` called with `mode="intro"`.
  - `test_start_resume_of_live_broadcast_starts_live` — `went_live=True` → `mode="live"`.
  - `test_start_skip_youtube_starts_on_intro` — `skip_youtube=true` → `mode="intro"`.
  - `test_api_intro_toggles` — `POST /api/intro enabled=false` → 200 `{"intro_mode": false}`; streamer raising `RuntimeError` → 400 with the message.
- [ ] **Step 2: Run** `uv run pytest tests/test_broadcasts.py tests/test_routes.py -k "went_live or intro" -v` — FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** full suite — pass.
- [ ] **Step 5: Commit** `Start opens on the intro unless resuming a broadcast that already went live`.

### Task 6: Stream page

**Files:**
- Modify: `src/ndi_rmtp/templates/_ptz.html` (overlay `<div class="intro-overlay" aria-hidden="true">INTRO — viewers see “The meeting will begin shortly”</div>` beside the sacrament overlay)
- Modify: `src/ndi_rmtp/templates/index.html` (body `data-intro="false" data-intro-available="false"`; buttons `#begin-btn` "▶ Begin Meeting" → `hx-post="/api/intro" hx-vals='{"enabled": false}'`, `#intro-btn` "Intro" → `enabled: true`; status poll and the mute/sacrament `htmx:afterRequest` handler also set `data-intro` / `data-intro-available`)
- Modify: `src/ndi_rmtp/static/style.css` (overlay in `--warning` amber, not purple; visibility rules beside lines ~459–462)
- Modify: `src/ndi_rmtp/static/mock.js` (`mock.intro`; Start sets it true; `/api/intro`; status returns `intro_mode`, `intro_available: true`)
- Test: `tests/test_template_invariants.py` or `tests/test_routes.py`

**Visibility (STREAMING):** intro → Begin Meeting · Mute/Unmute · Stop (Sacrament and Intro hidden). Live, not sacrament → Mute/Unmute · Intro (only when `data-intro-available="true"`) · Sacrament · Stop. Sacrament → Exit Sacrament · Stop.

- [ ] **Step 1: Write failing tests** — `test_index_has_intro_controls` (rendered `/` contains `id="begin-btn"`, `id="intro-btn"`, `data-intro=`); `test_intro_button_hidden_without_intro` (CSS contains a rule showing `#intro-btn` only under `[data-intro-available="true"]` — assert the selector string).
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Check in the browser** — `uv run ndi-rmtp`, open `/?mock=1` at 390×844: Start shows the amber INTRO banner and Begin Meeting; Begin Meeting → live buttons with Intro; Intro → back; Sacrament hidden while on intro.
- [ ] **Step 5: Run** full suite — pass.
- [ ] **Step 6: Commit** `Stream page: intro banner, Begin Meeting and Intro buttons`.

### Task 7: Docs, South deploy, live verification

**Files:**
- Modify: `CLAUDE.md` ("Runtime toggles" → stdin mode control; patch bullet list; intro/hymns), `docs/users-guide.md` (Begin Meeting / Intro), `CONFIG_CHANGELOG.md`
- Modify (git-ignored, local): `config.south.toml` — `intro_image` per ward, `config_version` 8 → 9

- [ ] **Step 1: Update docs**; commit `Docs: intro screen`.
- [ ] **Step 2: Deploy South** per `deploy.md` with `NDI_RMTP_DEPLOYMENT=south`, resetting the vendored clone first (patch changed). Confirm footer `v9` and `ls /opt/ndi-rmtp/hymns` shows the MP3s. Ask the user before deploying; a running stream will drop.
- [ ] **Step 3: Live check with the user on Test Ward** — Start → YouTube shows the intro card with a hymn; Begin Meeting → camera within a GOP, `Output #0` appears exactly once in `/api/status` log tail (no reconnect); Intro → card + a fresh hymn; Mute while on intro → silent; Sacrament → card, silent; `sudo pkill -9 ndi-streamer` while in sacrament → respawns showing sacrament; Stop → Start into the same broadcast → starts live.
- [ ] **Step 4: Report results**; North is a separate deploy.
