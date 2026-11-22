import asyncio
import json
import sys
from pathlib import Path

import pytest

from ndi_rmtp import streamer as streamer_mod
from ndi_rmtp.config import AdvancedConfig, AuthConfig, Config, StreamConfig, Ward
from ndi_rmtp.state import State
from ndi_rmtp.streamer import Streamer, build_args, QUALITY_PRESETS


FIXTURES = Path(__file__).parent / "fixtures"


def _fake_args(script: list[dict]) -> tuple[list[str], dict[str, str]]:
    """Returns (argv-prefix, env-overrides) for spawning the fake binary."""
    return (
        [sys.executable, str(FIXTURES / "fake_ndi_streamer.py")],
        {"FAKE_NDI_SCRIPT": json.dumps(script)},
    )


def _config() -> Config:
    return Config(
        auth=AuthConfig(username="admin", password="x"),
        stream=StreamConfig(rtmp_url="rtmp://example/live"),
        advanced=AdvancedConfig(auto_restart=False),
    )


# ---- build_args tests --------------------------------------------------------

def test_build_args_uses_real_ndi_streamer_flags(tmp_path):
    binary = tmp_path / "ndi-streamer"
    binary.touch()
    args = build_args(binary, "MY (SRC)", "rtmp://x/live", "key", "medium")
    # Source name + output URL + format selector
    assert "MY (SRC)" in args
    assert "rtmp://x/live/key" in args
    assert "-f" in args and "rtmp" in args
    # Codecs are the FFmpeg encoder names, not abstract codec names
    assert "libx264" in args
    assert "aac" in args
    # Bitrates are bits-per-second integers, not "4500k". Quality "medium"
    # is currently 1080p30 (see QUALITY_PRESETS in streamer.py).
    preset = QUALITY_PRESETS["medium"]
    assert "--video_bitrate" in args
    assert str(preset["v_bitrate_bps"]) in args
    assert "--audio_bitrate" in args
    assert str(preset["a_bitrate_bps"]) in args
    # Medium runs at the camera's full-bandwidth feed.
    assert "--bandwidth" in args
    bw_idx = args.index("--bandwidth")
    assert args[bw_idx + 1] == "highest"
    # No --x264-preset flag (ndi-streamer doesn't expose it)
    assert "--x264-preset" not in args


def test_build_args_handles_trailing_slash_in_rtmp_url(tmp_path):
    binary = tmp_path / "ndi-streamer"
    binary.touch()
    args = build_args(binary, "S", "rtmp://x/live/", "key", "low")
    assert "rtmp://x/live/key" in args


def test_quality_presets_are_bps_integers():
    for name in ("low", "medium", "high"):
        preset = QUALITY_PRESETS[name]
        assert isinstance(preset["v_bitrate_bps"], int)
        assert isinstance(preset["a_bitrate_bps"], int)
        # YouTube's 360p floor is ~400 kbps; bigger resolutions need
        # proportionally more. Keep a generic sanity check.
        assert preset["v_bitrate_bps"] >= 400_000
        # Each preset must reference a valid resolution.
        assert preset["resolution"] in ("360p30", "720p30", "1080p30")


# ---- start happy path --------------------------------------------------------

async def test_start_transitions_to_streaming_on_output_dump_pattern():
    """Streamer detects 'Output #0, flv, to ...' as the STREAMING signal."""
    argv_prefix, env = _fake_args([
        {"type": "stderr", "line": "Output #0, flv, to 'rtmp://example/live/key':"},
        {"type": "stderr", "line": "  Stream #0:0: Video: h264, yuv420p, 640x360"},
        {"type": "sleep", "seconds": 0.5},
    ])
    cfg = _config()
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv = argv_prefix
    streamer._spawn_env = env

    await streamer.start("SRC", "key", "medium")

    for _ in range(50):
        if streamer.status().state == "STREAMING":
            break
        await asyncio.sleep(0.05)
    assert streamer.status().state == "STREAMING"
    assert streamer.status().uptime_s >= 0

    await streamer.stop()
    assert streamer.status().state == "IDLE"


async def test_immediate_nonzero_exit_goes_to_error():
    argv_prefix, env = _fake_args([
        {"type": "stderr", "line": "boom"},
        {"type": "exit", "code": 1},
    ])
    cfg = _config()
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv = argv_prefix
    streamer._spawn_env = env

    await streamer.start("SRC", "key", "medium")

    for _ in range(50):
        if streamer.status().state == "ERROR":
            break
        await asyncio.sleep(0.05)
    assert streamer.status().state == "ERROR"
    assert streamer.status().last_error is not None
    assert "boom" in "\n".join(streamer.status().log_tail)


async def test_youtube_rejected_key_pattern_sets_specific_error():
    """If ndi-streamer/libav emits a YouTube-rejection pattern, surface it specifically."""
    argv_prefix, env = _fake_args([
        {"type": "stderr", "line": "Output #0, flv, to 'rtmp://a.rtmp.youtube.com/...'"},
        {"type": "stderr", "line": "Server returned 403 Forbidden"},
        {"type": "exit", "code": 1},
    ])
    cfg = _config()
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv = argv_prefix
    streamer._spawn_env = env

    await streamer.start("SRC", "key", "medium")

    for _ in range(50):
        if streamer.status().state == "ERROR":
            break
        await asyncio.sleep(0.05)
    assert streamer.status().state == "ERROR"
    assert "rejected" in (streamer.status().last_error or "").lower()


async def test_hanging_subprocess_sigkilled_after_grace():
    cfg = _config()
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv = [sys.executable, str(FIXTURES / "hanging_ndi_streamer.py")]
    streamer._spawn_env = {}
    streamer._stop_grace_s = 0.5  # speed up the test

    await streamer.start("SRC", "key", "medium")
    for _ in range(50):
        if streamer.status().state == "STREAMING":
            break
        await asyncio.sleep(0.05)

    await streamer.stop()
    assert streamer.status().state == "IDLE"
    assert any("SIGKILL" in line for line in streamer.status().log_tail)


async def test_log_buffer_caps_at_max_lines():
    lines = [{"type": "stderr", "line": f"line {i}"} for i in range(500)]
    argv_prefix, env = _fake_args(lines + [{"type": "exit", "code": 0}])
    cfg = _config()
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv = argv_prefix
    streamer._spawn_env = env

    await streamer.start("SRC", "key", "medium")
    for _ in range(100):
        if streamer.status().state in ("IDLE", "ERROR"):
            break
        await asyncio.sleep(0.05)
    assert len(streamer.status().log_tail) <= 200


async def test_double_start_rejected():
    argv_prefix, env = _fake_args([
        {"type": "stderr", "line": "Output #0, flv, to 'rtmp://example/live/key':"},
        {"type": "sleep", "seconds": 1},
    ])
    cfg = _config()
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv = argv_prefix
    streamer._spawn_env = env

    await streamer.start("SRC", "key", "medium")
    with pytest.raises(RuntimeError):
        await streamer.start("SRC", "key", "medium")
    await streamer.stop()


async def test_auto_restart_retries_transient_crash():
    """Configured backoff: [0.1]. After one crash, streamer reattempts and succeeds."""
    cfg = Config(
        auth=AuthConfig(username="admin", password="x"),
        stream=StreamConfig(rtmp_url="rtmp://example/live"),
        advanced=AdvancedConfig(auto_restart=True, restart_backoff_s=[0.1]),
    )
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)

    # Script: crash immediately, then on retry, run forever
    crash_argv, crash_env = _fake_args([
        {"type": "stderr", "line": "boom"},
        {"type": "exit", "code": 1},
    ])
    run_argv, run_env = _fake_args([
        {"type": "stderr", "line": "Output #0, flv, to 'rtmp://example/live/key':"},
        {"type": "sleep", "seconds": 2},
    ])

    call_count = {"n": 0}

    def next_spawn(start_mode):
        call_count["n"] += 1
        return (crash_argv, crash_env) if call_count["n"] == 1 else (run_argv, run_env)

    streamer._next_spawn = next_spawn  # test seam

    await streamer.start("SRC", "key", "medium")
    # Wait up to 5 s for retry to land in STREAMING
    for _ in range(100):
        if streamer.status().state == "STREAMING":
            break
        await asyncio.sleep(0.05)
    assert streamer.status().state == "STREAMING"
    assert call_count["n"] >= 2

    await streamer.stop()


async def test_auto_restart_skipped_after_fatal_pattern():
    """If YouTube rejected the key, do not retry — even with auto_restart=True."""
    cfg = Config(
        auth=AuthConfig(username="admin", password="x"),
        stream=StreamConfig(rtmp_url="rtmp://example/live"),
        advanced=AdvancedConfig(auto_restart=True, restart_backoff_s=[0.1]),
    )
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)

    argv, env = _fake_args([
        {"type": "stderr", "line": "Output #0, flv, to 'rtmp://example/live/key':"},
        {"type": "stderr", "line": "Server returned 403 Forbidden"},
        {"type": "exit", "code": 1},
    ])
    streamer._spawn_argv = argv
    streamer._spawn_env = env

    await streamer.start("SRC", "key", "medium")
    # Should land in ERROR and stay there
    for _ in range(40):
        if streamer.status().state == "ERROR":
            break
        await asyncio.sleep(0.05)
    assert streamer.status().state == "ERROR"

    # Wait long enough that a retry would have fired
    await asyncio.sleep(0.5)
    assert streamer.status().state == "ERROR"


async def test_start_timeout_before_output_opens_blames_stream_key():
    """If the RTMP output never opened (no OUTPUT_OPENED_MARKER), a timeout means
    the connect to YouTube hung — classify as the stream key, NOT the camera,
    even when an unrelated decoder 'No start code' line is present (the exact
    real-world misdiagnosis this replaced)."""
    from ndi_rmtp import streamer as streamer_mod
    # Speed up the timeout for the test
    original_timeout = streamer_mod.STARTING_TIMEOUT_S
    streamer_mod.STARTING_TIMEOUT_S = 0.5
    try:
        # Decoder chatter but NO "output connection opened" marker.
        argv_prefix, env = _fake_args([
            {"type": "stderr", "line": "[h264 @ 0x1] No start code is found."},
            {"type": "sleep", "seconds": 5},
        ])
        cfg = _config()
        streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
        streamer._spawn_argv = argv_prefix
        streamer._spawn_env = env

        await streamer.start("SRC", "key", "medium")
        for _ in range(40):
            if streamer.status().state == "ERROR":
                break
            await asyncio.sleep(0.05)
        assert streamer.status().state == "ERROR"
        err = (streamer.status().last_error or "").lower()
        # Point at the stream key / YouTube; must NOT blame the camera.
        assert "stream key" in err
        assert "camera" not in err
        await streamer.stop()
    finally:
        streamer_mod.STARTING_TIMEOUT_S = original_timeout


async def test_start_timeout_with_rtmp_error_points_at_youtube():
    """If stderr shows an RTMP connection failure, the timeout error should
    blame YouTube/the stream key — not the camera."""
    from ndi_rmtp import streamer as streamer_mod
    original_timeout = streamer_mod.STARTING_TIMEOUT_S
    streamer_mod.STARTING_TIMEOUT_S = 0.5
    try:
        argv_prefix, env = _fake_args([
            {"type": "stderr", "line": "[rtmp @ 0x1] Cannot open connection tcp://a.rtmp.youtube.com:1935"},
            {"type": "sleep", "seconds": 5},
        ])
        cfg = _config()
        streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
        streamer._spawn_argv = argv_prefix
        streamer._spawn_env = env

        await streamer.start("SRC", "key", "medium")
        for _ in range(40):
            if streamer.status().state == "ERROR":
                break
            await asyncio.sleep(0.05)
        assert streamer.status().state == "ERROR"
        err = (streamer.status().last_error or "").lower()
        assert "youtube" in err and "stream key" in err
        assert "camera isn't sending" not in err
        await streamer.stop()
    finally:
        streamer_mod.STARTING_TIMEOUT_S = original_timeout


async def test_start_timeout_after_output_opens_blames_camera():
    """Once the RTMP output has opened (marker printed) but STREAMING is never
    reached, the timeout means the camera isn't delivering decodable video — so
    blame the camera feed, not the stream key. Note the decoder 'No start code'
    line no longer drives the classification; the marker does."""
    from ndi_rmtp import streamer as streamer_mod
    original_timeout = streamer_mod.STARTING_TIMEOUT_S
    streamer_mod.STARTING_TIMEOUT_S = 0.5
    try:
        argv_prefix, env = _fake_args([
            {"type": "stderr", "line": "[startup] output connection opened"},
            {"type": "stderr", "line": "[h264 @ 0x1] No start code is found."},
            {"type": "sleep", "seconds": 5},
        ])
        cfg = _config()
        streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
        streamer._spawn_argv = argv_prefix
        streamer._spawn_env = env

        await streamer.start("SRC", "key", "medium")
        for _ in range(40):
            if streamer.status().state == "ERROR":
                break
            await asyncio.sleep(0.05)
        assert streamer.status().state == "ERROR"
        err = (streamer.status().last_error or "").lower()
        assert "camera" in err and "1080p" in err
        assert "stream key" not in err
        await streamer.stop()
    finally:
        streamer_mod.STARTING_TIMEOUT_S = original_timeout


async def test_start_timeout_with_403_classifies_as_rejected():
    """A 403 during startup (before Output #0) must classify as a rejected key
    so _supervise suppresses auto-retry."""
    from ndi_rmtp import streamer as streamer_mod
    original_timeout = streamer_mod.STARTING_TIMEOUT_S
    streamer_mod.STARTING_TIMEOUT_S = 0.5
    try:
        argv_prefix, env = _fake_args([
            {"type": "stderr", "line": "[rtmp] Server returned 403 Forbidden"},
            {"type": "sleep", "seconds": 5},
        ])
        cfg = _config()
        streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
        streamer._spawn_argv = argv_prefix
        streamer._spawn_env = env

        await streamer.start("SRC", "key", "medium")
        for _ in range(40):
            if streamer.status().state == "ERROR":
                break
            await asyncio.sleep(0.05)
        assert streamer.status().state == "ERROR"
        err = (streamer.status().last_error or "").lower()
        assert "rejected" in err
        await streamer.stop()
    finally:
        streamer_mod.STARTING_TIMEOUT_S = original_timeout


async def test_stop_from_error_dismisses_to_idle():
    """User clicking Stop while in ERROR clears the error and returns to IDLE."""
    cfg = _config()
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    argv_prefix, env = _fake_args([
        {"type": "stderr", "line": "boom"},
        {"type": "exit", "code": 1},
    ])
    streamer._spawn_argv = argv_prefix
    streamer._spawn_env = env

    await streamer.start("SRC", "key", "medium")
    for _ in range(40):
        if streamer.status().state == "ERROR":
            break
        await asyncio.sleep(0.05)
    assert streamer.status().state == "ERROR"

    await streamer.stop()
    assert streamer.status().state == "IDLE"
    assert streamer.status().last_error is None


async def test_auto_restart_disabled_in_config_skips_retry():
    cfg = Config(
        auth=AuthConfig(username="admin", password="x"),
        stream=StreamConfig(rtmp_url="rtmp://example/live"),
        advanced=AdvancedConfig(auto_restart=False, restart_backoff_s=[0.1]),
    )
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    argv, env = _fake_args([
        {"type": "stderr", "line": "boom"},
        {"type": "exit", "code": 1},
    ])
    streamer._spawn_argv = argv
    streamer._spawn_env = env

    await streamer.start("SRC", "key", "medium")
    for _ in range(40):
        if streamer.status().state == "ERROR":
            break
        await asyncio.sleep(0.05)
    assert streamer.status().state == "ERROR"
    await asyncio.sleep(0.4)
    assert streamer.status().state == "ERROR"


# ---- output mode (live / sacrament / intro) ---------------------------------

STREAMING_LINE = {"type": "stderr", "line": "Output #0, flv, to 'rtmp://example/live/key':"}
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


@pytest.fixture
def png_caches(tmp_path, monkeypatch):
    """Keep rasterized cards out of /tmp; return a real ward image to point at."""
    monkeypatch.setattr(streamer_mod, "SACRAMENT_PNG_CACHE", tmp_path / "sac-cache.png")
    monkeypatch.setattr(streamer_mod, "INTRO_PNG_CACHE", tmp_path / "intro-cache.png")
    img = tmp_path / "card.png"
    img.write_bytes(PNG_BYTES)
    return img


def _ward_config(img, *, intro=True, sacrament=True, auto_restart=False,
                 backoff=None, intro_audio_dir="/opt/ndi-rmtp/hymns") -> Config:
    ward = Ward(
        name="W", key="k",
        sacrament_image=str(img) if sacrament else "",
        intro_image=str(img) if intro else "",
    )
    return Config(
        auth=AuthConfig(username="admin", password="x"),
        stream=StreamConfig(rtmp_url="rtmp://example/live", wards=[ward],
                            active_ward="W", intro_audio_dir=intro_audio_dir),
        advanced=AdvancedConfig(auto_restart=auto_restart,
                                restart_backoff_s=backoff if backoff is not None else [0.1]),
    )


async def _wait_state(streamer, state, tries=100):
    for _ in range(tries):
        if streamer.status().state == state:
            return
        await asyncio.sleep(0.05)
    assert streamer.status().state == state


async def _wait_log(streamer, needle, tries=60):
    for _ in range(tries):
        if any(needle in line for line in streamer.status().log_tail):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{needle!r} not in log tail: {streamer.status().log_tail}")


def test_build_args_intro_flags(tmp_path):
    binary = tmp_path / "ndi-streamer"
    img = tmp_path / "intro.png"
    hymns = tmp_path / "hymns"
    args = build_args(binary, "S", "rtmp://x/live", "key", "high",
                      intro_image=img, intro_audio_dir=hymns, start_mode="intro")
    assert args[args.index("--start_mode") + 1] == "intro"
    assert args[args.index("--intro_image") + 1] == str(img)
    assert args[args.index("--intro_audio_dir") + 1] == str(hymns)

    default = build_args(binary, "S", "rtmp://x/live", "key", "high")
    assert default[default.index("--start_mode") + 1] == "live"
    assert "--intro_image" not in default
    assert "--intro_audio_dir" not in default


async def test_set_mode_writes_stdin_line(png_caches):
    cfg = _ward_config(png_caches)
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv, streamer._spawn_env = _fake_args([STREAMING_LINE])

    await streamer.start("SRC", "key", "medium", mode="intro")
    await _wait_state(streamer, "STREAMING")
    assert streamer.mode == "intro"

    await streamer.set_intro_mode(False)
    await _wait_log(streamer, "[fake-stdin] mode live")
    await streamer.set_intro_mode(True)
    await _wait_log(streamer, "[fake-stdin] mode intro")
    await streamer.set_intro_mode(True)
    await asyncio.sleep(0.2)

    stdin_lines = [l for l in streamer.status().log_tail if l.startswith("[fake-stdin]")]
    assert stdin_lines == ["[fake-stdin] mode live", "[fake-stdin] mode intro"]
    assert streamer.status().intro_mode is True
    assert streamer.status().to_dict()["intro_mode"] is True
    await streamer.stop()
    assert streamer.mode == "live"


async def test_intro_and_sacrament_exclusive(png_caches):
    cfg = _ward_config(png_caches)
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv, streamer._spawn_env = _fake_args([STREAMING_LINE])

    await streamer.start("SRC", "key", "medium", mode="intro")
    await _wait_state(streamer, "STREAMING")
    with pytest.raises(RuntimeError, match="Begin the meeting first."):
        await streamer.set_sacrament_mode(True)
    assert streamer.mode == "intro"

    await streamer.set_intro_mode(False)
    await streamer.set_sacrament_mode(True)
    with pytest.raises(RuntimeError, match="Exit sacrament first."):
        await streamer.set_intro_mode(True)
    assert streamer.mode == "sacrament"
    await streamer.stop()


async def test_auto_restart_restores_mode(png_caches):
    cfg = _ward_config(png_caches, auto_restart=True, backoff=[0])
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    crash_soon = _fake_args([STREAMING_LINE, {"type": "sleep", "seconds": 0.4},
                             {"type": "exit", "code": 1}])
    run_forever = _fake_args([STREAMING_LINE])
    modes: list[str] = []

    def next_spawn(start_mode):
        modes.append(start_mode)
        return crash_soon if len(modes) < 3 else run_forever

    streamer._next_spawn = next_spawn

    await streamer.start("SRC", "key", "medium")
    await _wait_state(streamer, "STREAMING")
    await streamer.set_sacrament_mode(True)
    for _ in range(100):
        if len(modes) >= 2 and streamer.status().state == "STREAMING":
            break
        await asyncio.sleep(0.05)
    assert modes[:2] == ["live", "sacrament"]
    assert streamer.mode == "sacrament"

    await streamer.set_sacrament_mode(False)
    for _ in range(100):
        if len(modes) >= 3 and streamer.status().state == "STREAMING":
            break
        await asyncio.sleep(0.05)
    assert modes == ["live", "sacrament", "live"]
    await streamer.stop()


async def test_intro_without_image_starts_live(png_caches):
    cfg = _ward_config(png_caches, intro=False)
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv, streamer._spawn_env = _fake_args([STREAMING_LINE])

    await streamer.start("SRC", "key", "medium", mode="intro")
    assert streamer.mode == "live"
    assert streamer.status().intro_available is False
    assert streamer.status().to_dict()["intro_available"] is False
    await streamer.stop()


async def test_start_with_missing_hymn_dir_still_spawns(png_caches):
    cfg = _ward_config(png_caches, intro_audio_dir="/nonexistent")
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv, streamer._spawn_env = _fake_args([STREAMING_LINE])

    await streamer.start("SRC", "key", "medium", mode="intro")
    await _wait_state(streamer, "STREAMING")
    assert streamer.mode == "intro"
    assert streamer.status().intro_available is True
    await streamer.stop()


async def test_set_mode_after_exit_is_recorded(png_caches):
    cfg = _ward_config(png_caches)
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv, streamer._spawn_env = _fake_args([STREAMING_LINE])

    await streamer.start("SRC", "key", "medium", mode="intro")
    await _wait_state(streamer, "STREAMING")
    streamer._proc.kill()
    await streamer._proc.wait()
    await streamer.set_intro_mode(False)
    assert streamer.mode == "live"
    await streamer.stop()


async def test_production_spawn_passes_intro_flags_including_after_restart(png_caches, monkeypatch):
    cfg = _ward_config(png_caches, auto_restart=True, backoff=[0])
    streamer = Streamer(binary_path=Path("/opt/ndi-streamer"), config_getter=lambda: cfg)
    scripts = [[STREAMING_LINE, {"type": "sleep", "seconds": 0.4}, {"type": "exit", "code": 1}],
               [STREAMING_LINE]]
    spawned: list[list[str]] = []
    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(*argv, env, **kw):
        # Record the real argv, then run the fake binary in its place.
        fake_argv, fake_env = _fake_args(scripts[min(len(spawned), 1)])
        spawned.append(list(argv))
        return await real_exec(*fake_argv, env={**env, **fake_env}, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    def flag(argv, name):
        return argv[argv.index(name) + 1]

    await streamer.start("SRC", "key", "medium", mode="intro")
    await _wait_state(streamer, "STREAMING")
    first = spawned[0]
    assert first[0] == "/opt/ndi-streamer"
    assert flag(first, "--start_mode") == "intro"
    assert flag(first, "--intro_image") == str(streamer_mod.INTRO_PNG_CACHE)
    assert flag(first, "--intro_audio_dir") == "/opt/ndi-rmtp/hymns"
    assert flag(first, "--sacrament_audio_dir") == "/opt/ndi-rmtp/sacrament-hymns"

    await streamer.set_intro_mode(False)
    await streamer.set_sacrament_mode(True)
    for _ in range(100):
        if len(spawned) >= 2 and streamer.status().state == "STREAMING":
            break
        await asyncio.sleep(0.05)
    again = spawned[1]
    assert flag(again, "--start_mode") == "sacrament"
    assert flag(again, "--intro_image") == str(streamer_mod.INTRO_PNG_CACHE)
    assert flag(again, "--intro_audio_dir") == "/opt/ndi-rmtp/hymns"
    assert flag(again, "--sacrament_audio_dir") == "/opt/ndi-rmtp/sacrament-hymns"
    await streamer.stop()


# ---- pulpit mic level -----------------------------------------------------------

def _level(db: float) -> dict:
    return {"type": "stderr", "line": f"[level] {db:.1f}"}


async def _wait_mic_off(streamer, expected: bool) -> None:
    for _ in range(60):
        if streamer.status().mic_off is expected:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"mic_off never became {expected}")


async def test_quiet_input_flags_mic_off_and_stays_out_of_the_log(monkeypatch):
    monkeypatch.setattr(streamer_mod, "MIC_OFF_AFTER_S", 0.2)
    cfg = _config()
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv, streamer._spawn_env = _fake_args(
        [STREAMING_LINE, _level(-94.0), {"type": "sleep", "seconds": 0.4}, _level(-94.0),
         {"type": "sleep", "seconds": 0.3}, _level(-63.0)])

    await streamer.start("SRC", "key", "medium")
    await _wait_state(streamer, "STREAMING")
    await _wait_mic_off(streamer, True)
    assert streamer.status().to_dict()["mic_off"] is True
    # A quiet-but-on room (-63 dB) is not "off".
    await _wait_mic_off(streamer, False)
    assert not any(l.startswith("[level]") for l in streamer.status().log_tail)
    await streamer.stop()


async def test_mic_off_not_flagged_during_sacrament(monkeypatch, png_caches):
    monkeypatch.setattr(streamer_mod, "MIC_OFF_AFTER_S", 0.0)
    cfg = _ward_config(png_caches)
    streamer = Streamer(binary_path=Path("unused"), config_getter=lambda: cfg)
    streamer._spawn_argv, streamer._spawn_env = _fake_args([STREAMING_LINE, _level(-94.0)])

    await streamer.start("SRC", "key", "medium", mode="sacrament")
    await _wait_state(streamer, "STREAMING")
    await asyncio.sleep(0.2)
    assert streamer.status().mic_off is False
    await streamer.stop()
