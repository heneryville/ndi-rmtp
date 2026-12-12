import base64
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from fastapi.testclient import TestClient

from ndi_rmtp.app import build_app
from ndi_rmtp.config import (
    AdvancedConfig,
    AuthConfig,
    Config,
    Credentials,
    PtzConfig,
    StreamConfig,
    Ward,
    credentials_path_for,
)
from ndi_rmtp.ndi import Source


def _basic(user: str, password: str) -> dict[str, str]:
    raw = f"{user}:{password}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(
        auth=AuthConfig(username="admin", password="hunter2"),
        stream=StreamConfig(
            wards=[Ward(name="Primary", key="abc-key")],
            active_ward="Primary",
            last_source="SRC",
        ),
        advanced=AdvancedConfig(),
    )


@pytest.fixture
def streamer():
    s = MagicMock()
    s.start = AsyncMock()
    s.stop = AsyncMock()
    s.status.return_value = MagicMock(
        to_dict=MagicMock(
            return_value={"state": "IDLE", "uptime_s": 0, "last_error": None, "log_tail": []}
        )
    )
    return s


@pytest.fixture
def discovery():
    d = MagicMock()
    d.list = AsyncMock(return_value=[
        Source(name="SRC1", address="10.0.0.5:5961"),
        Source(name="NEW_SRC", address="10.0.0.6:5961"),
    ])
    return d


@pytest.fixture
def client(tmp_path, config, streamer, discovery):
    config_path = tmp_path / "config.toml"
    config.save(config_path)
    app = build_app(config_path=config_path, streamer=streamer, discovery=discovery)
    return TestClient(app)


def test_healthz_no_auth(client):
    r = client.get("/healthz")
    assert r.status_code == 200


def test_index_requires_auth(client):
    r = client.get("/")
    assert r.status_code == 401


def test_index_renders_when_authed(client):
    r = client.get("/", headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_index_has_intro_controls(client):
    html = client.get("/", headers=_basic("admin", "hunter2")).text
    assert 'id="begin-btn"' in html
    assert 'id="intro-btn"' in html
    assert "data-intro=" in html
    # The intro bar reads Begin Meeting · Mute · Stop.
    assert html.index('id="begin-btn"') < html.index('id="mute-btn"') < html.index('id="stop-btn"')


def test_preview_captions_sit_below_the_overlays(client):
    html = client.get("/", headers=_basic("admin", "hunter2")).text
    assert '<div class="intro-overlay" aria-hidden="true">INTRO</div>' in html
    assert html.index('class="ptz-preview-wrap"') < html.index("intro-caption") < html.index('id="presets-grid"')
    assert "sacrament-caption" in html
    assert 'class="muted-badge"' in html


def test_starting_camera_position_is_config_only(client):
    html = client.get("/", headers=_basic("admin", "hunter2")).text
    assert "default-preset-select" not in html


def test_intro_button_hidden_without_intro():
    css = (Path(__file__).parent.parent / "src/ndi_rmtp/static/style.css").read_text()
    assert '[data-intro-available="true"] #intro-btn' in css


def test_index_shows_config_version(tmp_path, streamer, discovery):
    # The deployed config's version stamp must be visible on the home page so an
    # operator can confirm the appliance picked up the latest deploy.
    config = Config(
        auth=AuthConfig(username="admin", password="hunter2"),
        stream=StreamConfig(
            wards=[Ward(name="Primary", key="abc-key")],
            active_ward="Primary",
            last_source="SRC",
        ),
        advanced=AdvancedConfig(),
        config_version=42,
    )
    config_path = tmp_path / "config.toml"
    config.save(config_path)
    app = build_app(config_path=config_path, streamer=streamer, discovery=discovery)
    client = TestClient(app)
    r = client.get("/", headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    assert "v42" in r.text


def test_api_status_returns_shape(client):
    r = client.get("/api/status", headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    body = r.json()
    # Required keys; extra keys (muted, sacrament_mode, cpu_temp_c) are
    # added over time, so don't assert an exact set.
    assert {"state", "uptime_s", "last_error", "log_tail"} <= set(body)
    # cpu_temp_c is None on macOS dev/CI (no /sys/class/thermal); a float
    # on the Pi. The shape contract is "key exists, value is None or float".
    assert "cpu_temp_c" in body
    assert body["cpu_temp_c"] is None or isinstance(body["cpu_temp_c"], (int, float))


def test_api_sources_returns_list(client, discovery):
    r = client.get("/api/sources", headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    body = r.json()
    names = [s["name"] for s in body]
    assert "SRC1" in names
    assert "NEW_SRC" in names


def test_api_start_calls_streamer_with_discovered_address(client, streamer, tmp_path):
    """The UI sends the friendly name; the route resolves it to the address
    (ndi-streamer's -n flag uses p_url_address, which needs IP:port)."""
    r = client.post(
        "/api/start",
        headers=_basic("admin", "hunter2"),
        data={"source": "SRC1", "quality": "medium"},
    )
    assert r.status_code == 200
    streamer.start.assert_awaited_once()
    args = streamer.start.call_args
    # The route must pass the discovered ADDRESS, not the friendly name.
    assert args.kwargs.get("source") == "10.0.0.5:5961"


def test_api_start_persists_source_and_quality(client, tmp_path, config):
    config_path = tmp_path / "config.toml"
    client.post(
        "/api/start",
        headers=_basic("admin", "hunter2"),
        data={"source": "NEW_SRC", "quality": "high"},
    )
    reloaded = Config.load(config_path)
    assert reloaded.stream.last_source == "NEW_SRC"
    assert reloaded.stream.quality == "high"


def test_api_start_rejects_unknown_source(client):
    r = client.post(
        "/api/start",
        headers=_basic("admin", "hunter2"),
        data={"source": "DOES NOT EXIST", "quality": "medium"},
    )
    assert r.status_code == 409
    assert "not found" in r.text.lower()


def test_api_stop_calls_streamer(client, streamer):
    r = client.post("/api/stop", headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    streamer.stop.assert_awaited_once()


def test_api_config_switches_active_ward_and_quality(client, tmp_path):
    """Switching active_ward picks an existing entry from stream.wards (config-managed)."""
    # Extend the on-disk config with a second key so the switch has something to point to.
    config_path = tmp_path / "config.toml"
    cfg = Config.load(config_path)
    cfg.stream.wards.append(Ward(name="Backup", key="zzz-key"))
    cfg.save(config_path)

    r = client.post(
        "/api/config",
        headers=_basic("admin", "hunter2"),
        data={"active_ward": "Backup", "quality": "low"},
    )
    assert r.status_code == 200
    reloaded = Config.load(config_path)
    assert reloaded.stream.active_ward == "Backup"
    assert reloaded.stream.active().key == "zzz-key"
    assert reloaded.stream.quality == "low"


def test_api_config_rejects_unknown_active_ward(client):
    r = client.post(
        "/api/config",
        headers=_basic("admin", "hunter2"),
        data={"active_ward": "Does Not Exist"},
    )
    assert r.status_code == 400
    # Operator-facing error message escalates to the Stake Tech Specialist
    # rather than naming the ward — see the message rewrite commit.
    assert "stake" in r.text.lower()


def test_api_start_uses_active_wards_value(client, streamer):
    """The stream_key passed to streamer.start is the *value* of the active key,
    not its name."""
    r = client.post(
        "/api/start",
        headers=_basic("admin", "hunter2"),
        data={"source": "SRC1", "quality": "medium"},
    )
    assert r.status_code == 200
    kwargs = streamer.start.call_args.kwargs
    assert kwargs["stream_key"] == "abc-key"  # the .key of the "Primary" entry


def test_protected_routes_reject_bad_password(client):
    r = client.get("/api/status", headers=_basic("admin", "wrong"))
    assert r.status_code == 401



# ---- /camera : PTZ-only page for operators who encode in OBS ----------------


def test_camera_page_requires_auth(client):
    r = client.get("/camera")
    assert r.status_code == 401


def test_camera_page_renders_when_authed(client):
    r = client.get("/camera", headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_camera_page_lists_configured_presets(tmp_path, streamer, discovery):
    """Preset names render server-side so the page is useful on first paint,
    before /api/ptz/info comes back (or at all, when PTZ is unavailable)."""
    from ndi_rmtp.config import PtzConfig, PtzPreset

    config = Config(
        auth=AuthConfig(username="admin", password="hunter2"),
        stream=StreamConfig(wards=[Ward(name="Primary", key="abc-key")]),
        ptz=PtzConfig(presets=[PtzPreset(name="Pulpit", slot=1)]),
        advanced=AdvancedConfig(),
    )
    config_path = tmp_path / "config.toml"
    config.save(config_path)
    client = TestClient(
        build_app(config_path=config_path, streamer=streamer, discovery=discovery)
    )
    r = client.get("/camera", headers=_basic("admin", "hunter2"))
    assert "Pulpit" in r.text


def test_camera_page_omits_stream_controls(client):
    """The whole point of this page: OBS owns the encode, so nothing here may
    start, stop, or reconfigure the appliance's own stream."""
    r = client.get("/camera", headers=_basic("admin", "hunter2"))
    # Guard the guard: a 404 body trivially contains none of these.
    assert r.status_code == 200
    for path in ("/api/start", "/api/stop", "/api/sacrament", "/api/mute"):
        assert path not in r.text, f"{path} must not be reachable from /camera"


def test_api_config_persists_last_source(client, tmp_path):
    """The camera page's source picker writes here. PtzController connects to
    config.stream.last_source, which previously only /api/start ever set — so
    a site that never streams through the appliance had no way to choose one."""
    r = client.post(
        "/api/config",
        headers=_basic("admin", "hunter2"),
        data={"last_source": "CAM (Channel 1)"},
    )
    assert r.status_code == 200
    assert Config.load(tmp_path / "config.toml").stream.last_source == "CAM (Channel 1)"


def test_camera_page_keeps_card_visible_when_ptz_unsupported(client):
    """/camera must not hide the camera card the way / does.

    The main page can hide it — there's a stream to run either way. On /camera
    hiding it leaves a blank page with no explanation, so the card stays up and
    ptz.js writes the reason into the preview placeholder instead.
    """
    r = client.get("/camera", headers=_basic("admin", "hunter2"))
    card = r.text[r.text.index('id="ptz-card"'):][:200]
    assert 'data-hide-when-unsupported="false"' in card
    assert "hidden" not in card.split(">")[0]


def test_index_hides_card_until_ptz_reports_supported(client):
    """The counterpart: / keeps the opt-in hiding behaviour it always had."""
    r = client.get("/", headers=_basic("admin", "hunter2"))
    card = r.text[r.text.index('id="ptz-card"'):][:200]
    assert 'data-hide-when-unsupported="true"' in card
    assert "hidden" in card.split(">")[0]


def test_camera_page_shows_config_version(tmp_path, streamer, discovery):
    """Same contract the home page has (test_index_shows_config_version).

    config_version exists so an operator can confirm at a glance that the
    appliance loaded the latest deploy. An OBS-only ward never opens `/`, so
    without the stamp here they have no way to check.
    """
    config = Config(
        auth=AuthConfig(username="admin", password="hunter2"),
        stream=StreamConfig(wards=[Ward(name="Primary", key="abc-key")]),
        advanced=AdvancedConfig(),
        config_version=42,
    )
    config_path = tmp_path / "config.toml"
    config.save(config_path)
    client = TestClient(
        build_app(config_path=config_path, streamer=streamer, discovery=discovery)
    )
    r = client.get("/camera", headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    assert "v42" in r.text


def test_static_assets_are_revalidated_not_blindly_cached(client):
    """A code-only deploy changes style.css but not config_version.

    With no Cache-Control the browser may reuse a cached stylesheet without
    revalidating, so a deployed CSS fix appears not to have landed until the
    operator hard-refreshes. `no-cache` forces a conditional request; the ETag
    keeps it cheap.
    """
    r = client.get("/static/style.css")
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-cache"
    assert r.headers.get("etag")

    # A conditional re-request must come back 304, i.e. revalidation is cheap.
    again = client.get("/static/style.css", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304


# ---------------------------------------------------------------------------
# YouTube liveness route
#
# The route must never fail loudly: it decorates a page whose real job is
# streaming, so a YouTube outage has to read as "we don't know", not as an
# error over a working stream.
# ---------------------------------------------------------------------------

def _ward_config(tmp_path, channel_id: str) -> Path:
    cfg = Config(
        auth=AuthConfig(username="admin", password="hunter2"),
        stream=StreamConfig(
            wards=[Ward(name="Primary", key="abc-key", channel_id=channel_id)],
            active_ward="Primary",
        ),
        advanced=AdvancedConfig(),
    )
    path = tmp_path / "config.toml"
    cfg.save(path)
    return path


def test_api_youtube_reports_unconfigured_without_a_channel_id(
    tmp_path, streamer, discovery
):
    config_path = _ward_config(tmp_path, "")
    app = build_app(config_path, streamer, discovery)
    with TestClient(app) as c:
        r = c.get("/api/youtube", headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "unconfigured"
    # Still hands back somewhere useful to send the operator.
    assert body["control_room_url"].startswith("https://studio.youtube.com/")


def test_api_youtube_links_to_the_wards_control_room(
    tmp_path, streamer, discovery, monkeypatch
):
    from ndi_rmtp import youtube

    monkeypatch.setattr(youtube, "_fetch", lambda _: "<html></html>")
    channel = "UCbLlSmx8Wvg85m8jPgruTuQ"
    config_path = _ward_config(tmp_path, channel)
    app = build_app(config_path, streamer, discovery)
    with TestClient(app) as c:
        r = c.get("/api/youtube", headers=_basic("admin", "hunter2"))
    body = r.json()
    assert channel in body["control_room_url"]
    assert body["control_room_url"].endswith("/livestreaming/dashboard")


def test_api_youtube_stays_200_when_youtube_is_unreachable(
    tmp_path, streamer, discovery, monkeypatch
):
    import urllib.error

    from ndi_rmtp import youtube

    def boom(_):
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(youtube, "_fetch", boom)
    config_path = _ward_config(tmp_path, "UCbLlSmx8Wvg85m8jPgruTuQ")
    app = build_app(config_path, streamer, discovery)
    with TestClient(app) as c:
        r = c.get("/api/youtube", headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    assert r.json()["state"] == "unavailable"


def test_api_youtube_requires_auth(tmp_path, streamer, discovery):
    config_path = _ward_config(tmp_path, "")
    app = build_app(config_path, streamer, discovery)
    with TestClient(app) as c:
        assert c.get("/api/youtube").status_code == 401


def test_ward_setup_page_is_gone(client):
    assert client.get("/setup", headers=_basic("admin", "hunter2")).status_code == 404


from ndi_rmtp.broadcasts import PrepareError, Prepared, YouTubeServices
from ndi_rmtp.config import YoutubeConfig, update_ward_credentials

AUTH = _basic("admin", "hunter2")


@pytest.fixture
def yt():
    manager = MagicMock()
    manager.prepare = AsyncMock(return_value=Prepared("b1", "api-key", "https://www.youtube.com/watch?v=b1"))
    manager.finish = AsyncMock(return_value=None)
    manager.started_ward = None
    manager.is_manual = MagicMock(return_value=False)
    manager.status = AsyncMock(return_value={"mode": "api", "connected": True, "state": "live",
                                             "watch_url": "u", "needs_reconnect": False, "channel_title": "C"})
    return YouTubeServices(manager=manager, flows=MagicMock())


def _yt_client(tmp_path, config, streamer, discovery, yt, *, enabled=True, linked=True, **ward_fields):
    config_path = tmp_path / "config.toml"
    if enabled:
        config.youtube = YoutubeConfig(client_id="cid", client_secret="s")
    config.save(config_path)
    if linked:
        ward_fields.setdefault("yt_refresh_token", "rt")
        update_ward_credentials(credentials_path_for(config_path), "Primary",
                                yt_stream_key="api-key", **ward_fields)
    elif ward_fields:
        update_ward_credentials(credentials_path_for(config_path), "Primary", **ward_fields)
    return TestClient(build_app(config_path=config_path, streamer=streamer, discovery=discovery, youtube_services=yt))


def test_start_prepares_broadcast_before_spawning(tmp_path, config, streamer, discovery, yt):
    order = []
    yt.manager.prepare.side_effect = lambda w, **kw: order.append("prepare") or Prepared("b1", "api-key", "u")
    streamer.start.side_effect = lambda **kw: order.append("start")
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    r = c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    assert r.status_code == 200 and order == ["prepare", "start"]
    assert streamer.start.call_args.kwargs["stream_key"] == "api-key"


def test_start_prepare_failure_is_424_and_does_not_spawn(tmp_path, config, streamer, discovery, yt):
    yt.manager.prepare.side_effect = PrepareError("quota gone")
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    r = c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    assert r.status_code == 424 and r.json()["detail"] == "quota gone"
    streamer.start.assert_not_called()


def test_start_skip_youtube_uses_ingest_key_without_pasted_key(tmp_path, config, streamer, discovery, yt):
    config.stream.wards[0].key = ""
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    r = c.post("/api/start", data={"source": "SRC1", "quality": "high", "skip_youtube": "true"}, headers=AUTH)
    assert r.status_code == 200
    yt.manager.prepare.assert_not_called()
    assert streamer.start.call_args.kwargs["stream_key"] == "api-key"


def test_start_needs_reconnect_offers_fallback(tmp_path, config, streamer, discovery, yt):
    yt.manager.prepare.side_effect = PrepareError("This ward needs to reconnect YouTube")
    c = _yt_client(tmp_path, config, streamer, discovery, yt, linked=False, yt_needs_reconnect=True)
    r = c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    assert r.status_code == 424
    streamer.start.assert_not_called()


def test_start_unlinked_ward_uses_manual_key(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt, linked=False)
    c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    yt.manager.prepare.assert_not_called()
    assert streamer.start.call_args.kwargs["stream_key"] == "abc-key"


def test_youtube_disabled_ignores_linked_ward(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt, enabled=False)
    c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    yt.manager.prepare.assert_not_called()
    assert streamer.start.call_args.kwargs["stream_key"] == "abc-key"


def test_stop_finishes_after_streamer_stops(tmp_path, config, streamer, discovery, yt):
    order = []
    streamer.stop.side_effect = lambda: order.append("stop")
    yt.manager.finish.side_effect = lambda w: order.append("finish") or "may still show as live"
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    r = c.post("/api/stop", headers=AUTH)
    assert order == ["stop", "finish"] and r.json()["warning"] == "may still show as live"


def test_api_youtube_uses_api_status_for_linked_ward(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    assert c.get("/api/youtube", headers=AUTH).json()["mode"] == "api"


def test_api_youtube_scrape_mode_for_unlinked_ward(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt, linked=False)
    assert c.get("/api/youtube", headers=AUTH).json()["mode"] == "scrape"


from ndi_rmtp.youtube_auth import FlowState
from ndi_rmtp.youtube_api import YouTubeError


def test_connect_begins_device_flow(tmp_path, config, streamer, discovery, yt):
    yt.flows.begin = AsyncMock(return_value=FlowState("pending", "ABCD-EFGH", "https://www.google.com/device", 1800))
    c = _yt_client(tmp_path, config, streamer, discovery, yt, linked=False)
    r = c.post("/api/youtube/connect", data={"ward": "Primary"}, headers=AUTH)
    assert r.json()["user_code"] == "ABCD-EFGH"
    yt.flows.begin.assert_awaited_once_with("Primary")


def test_connect_status_none_before_begin(tmp_path, config, streamer, discovery, yt):
    yt.flows.state = MagicMock(return_value=None)
    c = _yt_client(tmp_path, config, streamer, discovery, yt, linked=False)
    assert c.get("/api/youtube/connect", params={"ward": "Primary"}, headers=AUTH).json() == {"state": "none"}


def test_connect_rejects_unknown_ward(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt, linked=False)
    assert c.post("/api/youtube/connect", data={"ward": "Nope"}, headers=AUTH).status_code == 400


def test_disconnect_calls_manager(tmp_path, config, streamer, discovery, yt):
    yt.manager.disconnect = AsyncMock()
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    assert c.post("/api/youtube/disconnect", data={"ward": "Primary"}, headers=AUTH).status_code == 200
    yt.manager.disconnect.assert_awaited_once_with("Primary")


def test_privacy_saves_and_validates(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    assert c.post("/api/youtube/privacy", data={"ward": "Primary", "privacy": "unlisted"}, headers=AUTH).status_code == 200
    assert Credentials.load(credentials_path_for(tmp_path / "config.toml")).for_ward("Primary").privacy == "unlisted"
    assert c.post("/api/youtube/privacy", data={"ward": "Primary", "privacy": "secret"}, headers=AUTH).status_code == 400


def test_past_streams_page_is_gone(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    assert c.get("/streams", headers=AUTH).status_code == 404


def test_keep_and_delete(tmp_path, config, streamer, discovery, yt):
    yt.manager.set_keep = MagicMock()
    yt.manager.delete_now = AsyncMock(side_effect=PrepareError("is live"))
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    assert c.post("/api/youtube/streams/v1/keep", data={"ward": "Primary", "keep": "true"}, headers=AUTH).status_code == 200
    yt.manager.set_keep.assert_called_once_with("Primary", "v1", True)
    r = c.post("/api/youtube/streams/v1/delete", data={"ward": "Primary"}, headers=AUTH)
    assert r.status_code == 409 and r.json()["detail"] == "is live"


def test_index_renders_with_youtube_enabled(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    html = c.get("/", headers=AUTH).text
    assert 'id="pick-step"' in html and 'href="/streams"' not in html


def test_delete_now_youtube_failure_is_502(tmp_path, config, streamer, discovery, yt):
    import httpx
    yt.manager.delete_now = AsyncMock(side_effect=httpx.ConnectError("down"))
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    r = c.post("/api/youtube/streams/v1/delete", data={"ward": "Primary"}, headers=AUTH)
    assert r.status_code == 502


def test_connect_network_failure_is_502(tmp_path, config, streamer, discovery, yt):
    import httpx
    yt.flows.begin = AsyncMock(side_effect=httpx.ConnectError("down"))
    c = _yt_client(tmp_path, config, streamer, discovery, yt, linked=False)
    assert c.post("/api/youtube/connect", data={"ward": "Primary"}, headers=AUTH).status_code == 502


def test_fallback_prefers_pasted_key(tmp_path, config, streamer, discovery, yt):
    # Studio's default broadcast listens on the pasted key, not the appliance's API stream.
    yt.manager.mark_manual = MagicMock()
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/start", data={"source": "SRC1", "quality": "high", "skip_youtube": "true"}, headers=AUTH)
    assert streamer.start.call_args.kwargs["stream_key"] == "abc-key"
    yt.manager.mark_manual.assert_called_once_with("Primary")


def test_stop_finishes_the_ward_that_started(tmp_path, config, streamer, discovery, yt):
    yt.manager.started_ward = "Primary"
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    cfg = Config.load(tmp_path / "config.toml")
    cfg.stream.wards.append(Ward(name="Other", key="k2"))
    cfg.stream.active_ward = "Other"
    cfg.save(tmp_path / "config.toml")
    c.post("/api/stop", headers=AUTH)
    yt.manager.finish.assert_awaited_once_with("Primary")


def test_api_youtube_scrape_mode_after_manual_start(tmp_path, config, streamer, discovery, yt):
    yt.manager.is_manual = MagicMock(return_value=True)
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    assert c.get("/api/youtube", headers=AUTH).json()["mode"] == "scrape"


def _progress_client(tmp_path, config, streamer, discovery, yt, **kw):
    c = _yt_client(tmp_path, config, streamer, discovery, yt, **kw)
    return c, c.app.state.start_progress


def test_start_progress_reports_each_phase_in_order(tmp_path, config, streamer, discovery, yt):
    seen = []
    c, progress = _progress_client(tmp_path, config, streamer, discovery, yt)
    yt.manager.prepare.side_effect = lambda w, **kw: seen.append(dict(progress)) or Prepared("b1", "api-key", "u", reused=True)
    streamer.start.side_effect = lambda **kw: seen.append(dict(progress))
    c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    assert [s["phase"] for s in seen] == ["youtube", "encoder"]
    assert seen[0]["steps"] == ["camera", "youtube", "encoder", "video", "live"]
    assert "SRC1" in seen[0]["done"]["camera"]
    assert seen[1]["done"]["youtube"] == "Reusing today's broadcast"
    final = c.get("/api/start/progress", headers=AUTH).json()
    assert final["phase"] == "video" and final["error"] is None and final["watch_url"] == "u"


def test_start_progress_for_unlinked_ward_skips_youtube_steps(tmp_path, config, streamer, discovery, yt):
    c, _ = _progress_client(tmp_path, config, streamer, discovery, yt, linked=False)
    c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    p = c.get("/api/start/progress", headers=AUTH).json()
    assert p["steps"] == ["camera", "encoder", "video"]


def test_start_progress_records_failure(tmp_path, config, streamer, discovery, yt):
    yt.manager.prepare.side_effect = PrepareError("quota gone")
    c, _ = _progress_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    p = c.get("/api/start/progress", headers=AUTH).json()
    assert p["phase"] == "youtube" and p["error"] == "quota gone" and p["fallback"] is True


def test_start_progress_records_missing_camera(tmp_path, config, streamer, discovery, yt):
    c, _ = _progress_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/start", data={"source": "GONE", "quality": "high"}, headers=AUTH)
    p = c.get("/api/start/progress", headers=AUTH).json()
    assert p["phase"] == "camera" and "Camera not found" in p["error"]


def test_second_start_while_first_in_flight_is_refused_without_clobbering_progress(tmp_path, config, streamer, discovery, yt):
    c, progress = _progress_client(tmp_path, config, streamer, discovery, yt)
    progress.update(in_flight=True, phase="youtube")
    r = c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    assert r.status_code == 409 and progress["phase"] == "youtube"
    streamer.start.assert_not_called()


def test_start_new_broadcast_starts_on_intro(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    assert streamer.start.call_args.kwargs["mode"] == "intro"


def test_start_resume_of_live_broadcast_starts_live(tmp_path, config, streamer, discovery, yt):
    yt.manager.prepare.return_value = Prepared("b1", "api-key", "u", reused=True, went_live=True)
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    assert streamer.start.call_args.kwargs["mode"] == "live"


def test_start_skip_youtube_starts_on_intro(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/start", data={"source": "SRC1", "quality": "high", "skip_youtube": "true"}, headers=AUTH)
    assert streamer.start.call_args.kwargs["mode"] == "intro"


def test_start_on_intro_records_the_broadcast(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    yt.manager.note_on_intro.assert_called_once_with("b1")


def test_start_live_or_skip_youtube_records_nothing(tmp_path, config, streamer, discovery, yt):
    yt.manager.prepare.return_value = Prepared("b1", "api-key", "u", reused=True, went_live=True)
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=AUTH)
    c.post("/api/start", data={"source": "SRC1", "quality": "high", "skip_youtube": "true"}, headers=AUTH)
    yt.manager.note_on_intro.assert_not_called()


def test_begin_meeting_and_sacrament_record_began_only_on_success(tmp_path, config, streamer, discovery, yt):
    streamer.set_intro_mode = AsyncMock()
    streamer.set_sacrament_mode = AsyncMock()
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/intro", data={"enabled": "true"}, headers=AUTH)
    c.post("/api/sacrament", data={"enabled": "false"}, headers=AUTH)
    yt.manager.note_began.assert_not_called()
    streamer.set_intro_mode.side_effect = RuntimeError("no")
    assert c.post("/api/intro", data={"enabled": "false"}, headers=AUTH).status_code == 400
    yt.manager.note_began.assert_not_called()
    streamer.set_intro_mode.side_effect = None
    c.post("/api/intro", data={"enabled": "false"}, headers=AUTH)
    c.post("/api/sacrament", data={"enabled": "true"}, headers=AUTH)
    assert yt.manager.note_began.call_count == 2


def test_api_intro_toggles(client, streamer):
    streamer.set_intro_mode = AsyncMock()
    r = client.post("/api/intro", data={"enabled": "false"}, headers=AUTH)
    assert r.status_code == 200 and r.json()["intro_mode"] is False
    streamer.set_intro_mode.assert_awaited_once_with(False)
    streamer.set_intro_mode.side_effect = RuntimeError("Exit sacrament first.")
    r = client.post("/api/intro", data={"enabled": "true"}, headers=AUTH)
    assert r.status_code == 400 and "Exit sacrament first." in r.text


def test_start_passes_picked_broadcast_and_title(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    c.post("/api/start", data={"source": "SRC1", "quality": "high", "broadcast_id": "b9"}, headers=AUTH)
    assert yt.manager.prepare.call_args.kwargs == {"broadcast_id": "b9", "title": ""}
    assert c.get("/api/start/progress", headers=AUTH).json()["done"]["youtube"] == "Using the picked broadcast"


def test_broadcasts_api_lists_choices_past_and_default_title(tmp_path, config, streamer, discovery, yt):
    yt.manager.overview = AsyncMock(return_value={"broadcasts": [{"id": "b1", "title": "T"}], "past": [{"id": "v1"}]})
    yt.manager.last_sweep = {"at": None, "error": None}
    c = _yt_client(tmp_path, config, streamer, discovery, yt, yt_channel_title="C")
    data = c.get("/api/youtube/broadcasts", params={"ward": "Primary"}, headers=AUTH).json()
    assert data["broadcasts"] == [{"id": "b1", "title": "T"}] and data["past"] == [{"id": "v1"}]
    assert data["channel_title"] == "C"
    assert data["default_title"].startswith("Primary Sacrament - ")


def test_broadcasts_api_refuses_unconnected_ward(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt, linked=False)
    assert c.get("/api/youtube/broadcasts", params={"ward": "Primary"}, headers=AUTH).status_code == 409


def test_broadcasts_api_youtube_failure_is_502(tmp_path, config, streamer, discovery, yt):
    yt.manager.overview = AsyncMock(side_effect=YouTubeError("backendError", 500))
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    assert c.get("/api/youtube/broadcasts", params={"ward": "Primary"}, headers=AUTH).status_code == 502


def test_index_tells_the_page_which_wards_are_connected(tmp_path, config, streamer, discovery, yt):
    c = _yt_client(tmp_path, config, streamer, discovery, yt)
    html = c.get("/", headers=AUTH).text
    assert '"Primary": {"connected": true' in html


def _ptz_client(tmp_path, streamer, discovery, nudge_ms=150):
    config = Config(
        auth=AuthConfig(username="admin", password="hunter2"),
        ptz=PtzConfig(nudge_ms=nudge_ms),
    )
    config_path = tmp_path / "config.toml"
    config.save(config_path)
    ptz = MagicMock()
    ptz.pan_tilt = AsyncMock()
    ptz.zoom = AsyncMock()
    app = build_app(config_path=config_path, streamer=streamer, discovery=discovery, ptz=ptz)
    return TestClient(app), ptz


def test_ptz_nudge_pans_then_stops_after_configured_time(tmp_path, streamer, discovery):
    """A tap is timed server-side so phone latency can't stretch it."""
    client, ptz = _ptz_client(tmp_path, streamer, discovery, nudge_ms=150)
    t0 = time.monotonic()
    r = client.post("/api/ptz/nudge", data={"pan": "0.3", "tilt": "0"},
                    headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    assert time.monotonic() - t0 >= 0.15
    assert ptz.pan_tilt.await_args_list == [call(0.3, 0.0), call(0.0, 0.0)]
    ptz.zoom.assert_not_awaited()


def test_ptz_nudge_zoom(tmp_path, streamer, discovery):
    client, ptz = _ptz_client(tmp_path, streamer, discovery, nudge_ms=10)
    r = client.post("/api/ptz/nudge", data={"zoom": "-0.2"},
                    headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    assert ptz.zoom.await_args_list == [call(-0.2), call(0.0)]
    ptz.pan_tilt.assert_not_awaited()


def test_ptz_nudge_stops_even_if_interrupted(tmp_path, streamer, discovery):
    client, ptz = _ptz_client(tmp_path, streamer, discovery, nudge_ms=10)
    with patch("ndi_rmtp.app.asyncio.sleep", AsyncMock(side_effect=RuntimeError("boom"))):
        with pytest.raises(RuntimeError):
            client.post("/api/ptz/nudge", data={"pan": "0.3"},
                        headers=_basic("admin", "hunter2"))
    assert ptz.pan_tilt.await_args_list[-1] == call(0.0, 0.0)


def test_camera_card_renders_phone_mode_switch(client):
    """The Presets / Move switch lives in the shared partial, defaulting to presets."""
    r = client.get("/camera", headers=_basic("admin", "hunter2"))
    assert 'data-ptz-mode="presets"' in r.text
    assert 'class="ptz-mode"' in r.text


def _streaming(streamer):
    streamer.status.return_value.to_dict.return_value = {"state": "STREAMING", "uptime_s": 0, "last_error": None, "log_tail": []}


def test_auto_stop_70_min_after_page_last_open(tmp_path, config, streamer, discovery):
    import asyncio
    from ndi_rmtp.app import AUTO_STOP_AFTER_S
    config_path = tmp_path / "config.toml"
    config.save(config_path)
    app = build_app(config_path=config_path, streamer=streamer, discovery=discovery)
    _streaming(streamer)
    app.state.presence.update(started=0.0, seen=500.0)
    assert not asyncio.run(app.state.auto_stop_check(AUTO_STOP_AFTER_S + 1))
    assert asyncio.run(app.state.auto_stop_check(AUTO_STOP_AFTER_S + 501))
    streamer.stop.assert_awaited_once()
    assert app.state.presence["started"] is None


def test_no_auto_stop_within_70_min_of_start_or_page_visit(tmp_path, config, streamer, discovery):
    import asyncio
    from ndi_rmtp.app import AUTO_STOP_AFTER_S
    config_path = tmp_path / "config.toml"
    config.save(config_path)
    app = build_app(config_path=config_path, streamer=streamer, discovery=discovery)
    _streaming(streamer)
    check = app.state.auto_stop_check
    app.state.presence.update(started=1000.0, seen=0.0)
    assert not asyncio.run(check(AUTO_STOP_AFTER_S + 500))
    streamer.stop.assert_not_awaited()


def test_status_poll_and_start_feed_auto_stop(client):
    app = client.app
    app.state.presence.update(started=None, seen=0.0)
    client.get("/api/status", headers=_basic("admin", "hunter2"))
    assert app.state.presence["seen"] > 0
    r = client.post("/api/start", data={"source": "SRC1", "quality": "high"}, headers=_basic("admin", "hunter2"))
    assert r.status_code == 200
    assert app.state.presence["started"] is not None
    client.post("/api/stop", headers=_basic("admin", "hunter2"))
    assert app.state.presence["started"] is None
