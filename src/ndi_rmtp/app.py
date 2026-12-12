"""FastAPI app: routes, dependency injection, template rendering."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import date
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import youtube
from .broadcasts import PrepareError, YouTubeServices, broadcast_title
from .auth import make_auth_dependency
from .config import PRIVACY_CHOICES, Config, Credentials, credentials_path_for, update_ward_credentials
from .ndi import NDIDiscovery
from .streamer import Streamer
from .youtube import LivenessChecker
from .youtube_api import YouTubeError
from .youtube_auth import AuthError, ReauthRequired

# PtzController depends on cyndilib (an optional dependency). Only import for
# type hints when available; the runtime treats `ptz` as an opaque object.
if False:  # TYPE_CHECKING
    from .ptz import PtzController  # noqa: F401

logger = logging.getLogger(__name__)

# Everything a YouTube call can raise that isn't a programming error.
_YT_FAILURES = (YouTubeError, httpx.HTTPError, ReauthRequired, AuthError)

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"


_CPU_TEMP_PATH = Path("/sys/class/thermal/thermal_zone0/temp")

# Where we send an operator to create today's broadcast. Loading the Live
# Control Room is what mints it — YouTube will accept RTMP into a channel with
# no broadcast forever and never publish it, so this link is the fix, not a
# convenience. With no channel_id we can still send them to Studio, which lands
# on whichever account they are signed into (Create → Go Live from there).
YOUTUBE_CONTROL_ROOM_URL = "https://studio.youtube.com/channel/{channel_id}/livestreaming/dashboard"
YOUTUBE_STUDIO_URL = "https://studio.youtube.com/"

# A stream stops itself once nobody has had the stream page open this long (a forgotten Stop).
AUTO_STOP_AFTER_S = 70 * 60
AUTO_STOP_CHECK_S = 30


def _read_cpu_temp_c() -> Optional[float]:
    """Return CPU temperature in Celsius, or None if unavailable.

    Reads the standard Linux thermal interface (present on the Pi).
    Returns None on macOS dev (no /sys), so the UI just hides the chip.
    """
    try:
        millideg = int(_CPU_TEMP_PATH.read_text().strip())
        return round(millideg / 1000, 1)
    except (OSError, ValueError):
        return None


def _clamp_speed(v: float) -> float:
    """Clamp PTZ speed values into NDI's expected [-1.0, 1.0] range."""
    return max(-1.0, min(1.0, float(v)))


def build_app(
    config_path: Path,
    streamer: Streamer,
    discovery: NDIDiscovery,
    ptz: Optional["PtzController"] = None,  # noqa: F821 — string-only forward ref
    youtube_services: Optional[YouTubeServices] = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app):
        tasks = [asyncio.create_task(_auto_stop_loop())]
        if youtube_services:
            tasks.append(asyncio.create_task(youtube_services.manager.run_sweeper()))
        yield
        for task in tasks:
            task.cancel()

    app = FastAPI(title="ndi-rmtp", lifespan=lifespan)
    # What /api/start is doing right now, so the page can narrate a start that takes seconds.
    progress: dict = {"phase": None, "steps": [], "done": {}, "error": None, "fallback": False, "watch_url": None}
    app.state.start_progress = progress

    def _progress_reset(steps: list[str]) -> None:
        progress.update(phase=None, steps=steps, done={}, error=None, fallback=False, watch_url=None)

    def _progress_fail(message: str, fallback: bool = False) -> str:
        progress.update(error=message, fallback=fallback)
        return message
    # Monotonic times of the last Start and the last stream-page poll.
    presence: dict = {"started": None, "seen": time.monotonic()}
    app.state.presence = presence

    async def _stop_stream() -> Optional[str]:
        presence["started"] = None
        await streamer.stop()
        cfg = get_config()
        ward = (youtube_services.manager.started_ward if youtube_services else None) or cfg.stream.active_ward
        if _yt_ward(cfg, ward) is not None:
            return await youtube_services.manager.finish(ward)
        return None

    async def auto_stop_check(now: Optional[float] = None) -> bool:
        """Stop a stream once no page has polled /api/status for AUTO_STOP_AFTER_S."""
        now = time.monotonic() if now is None else now
        started = presence["started"]
        if started is None or now - max(started, presence["seen"]) < AUTO_STOP_AFTER_S:
            return False
        if streamer.status().to_dict()["state"] == "IDLE":
            presence["started"] = None
            return False
        logger.warning("auto-stop: nobody on the stream page for %d min", (now - presence["seen"]) // 60)
        await _stop_stream()
        return True
    app.state.auto_stop_check = auto_stop_check

    async def _auto_stop_loop() -> None:
        while True:
            await asyncio.sleep(AUTO_STOP_CHECK_S)
            try:
                await auto_stop_check()
            except Exception:
                logger.exception("auto-stop check crashed")

    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    liveness = LivenessChecker()

    # Config is reloaded on every request so disk edits are picked up.
    def get_config() -> Config:
        return Config.load(config_path)

    require_auth = make_auth_dependency(get_config)

    def _yt_ward(cfg: Config, ward_name: str):
        """The ward's credentials if it uses the YouTube API path, else None."""
        if youtube_services is None or not cfg.youtube.enabled:
            return None
        w = Credentials.load(credentials_path_for(config_path)).for_ward(ward_name)
        return w if w.yt_linked else None

    # `no-cache` means "revalidate before reusing", NOT "don't cache" — the
    # browser still stores the file and StaticFiles' ETag turns each check into
    # a tiny 304. Without it, a code-only deploy (which leaves config_version
    # untouched, so there's no cache-buster to change) leaves operators staring
    # at a stale style.css until they hard-refresh. Revalidation is free on a
    # LAN appliance; a stale UI costs a service call.
    class _RevalidatingStatic(StaticFiles):
        def file_response(self, *args, **kwargs):  # type: ignore[override]
            resp = super().file_response(*args, **kwargs)
            resp.headers["Cache-Control"] = "no-cache"
            return resp

    app.mount("/static", _RevalidatingStatic(directory=str(_STATIC_DIR)), name="static")

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_auth)])
    def index(request: Request):
        cfg = get_config()
        ward = cfg.stream.active()
        channel_id = ward.channel_id if ward else ""
        youtube_enabled = youtube_services is not None and cfg.youtube.enabled
        creds = Credentials.load(credentials_path_for(config_path)) if youtube_enabled else None
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "config": cfg,
                "qualities": ["low", "medium", "high"],
                # Rendered server-side so the link works on first paint,
                # before /api/youtube has answered (or if it never does).
                "youtube_url": (
                    YOUTUBE_CONTROL_ROOM_URL.format(channel_id=channel_id)
                    if youtube.valid_channel_id(channel_id)
                    else YOUTUBE_STUDIO_URL
                ),
                "has_channel_id": youtube.valid_channel_id(channel_id),
                "youtube_enabled": youtube_enabled,
                # Lets Next pick the connect or broadcast screen without a round-trip.
                "wards_yt": {
                    w.name: {"connected": creds.for_ward(w.name).yt_connected,
                             "needs_reconnect": creds.for_ward(w.name).yt_needs_reconnect}
                    for w in cfg.stream.wards
                } if creds else {},
            },
        )

    @app.get("/camera", response_class=HTMLResponse, dependencies=[Depends(require_auth)])
    def camera(request: Request):
        """PTZ-only page for sites that encode in OBS rather than through this
        appliance. Shares the camera card with `/` (templates/_ptz.html) but
        exposes nothing that touches the streamer."""
        return templates.TemplateResponse(
            request,
            "camera.html",
            {"config": get_config()},
        )

    def _require_youtube_ward(ward: str) -> Config:
        cfg = get_config()
        if youtube_services is None or not cfg.youtube.enabled:
            raise HTTPException(status_code=404, detail="YouTube integration isn't configured on this appliance.")
        if cfg.stream.find_ward(ward) is None:
            raise HTTPException(status_code=400, detail=f"No ward named {ward!r} on this appliance.")
        return cfg

    @app.post("/api/youtube/connect", dependencies=[Depends(require_auth)])
    async def api_youtube_connect(ward: str = Form(...)):
        _require_youtube_ward(ward)
        try:
            return (await youtube_services.flows.begin(ward)).to_dict()
        except AuthError as e:
            raise HTTPException(status_code=502, detail=str(e))
        except httpx.HTTPError as e:
            raise HTTPException(status_code=502, detail=f"Couldn't reach Google ({e}).")

    @app.get("/api/youtube/connect", dependencies=[Depends(require_auth)])
    def api_youtube_connect_status(ward: str):
        _require_youtube_ward(ward)
        st = youtube_services.flows.state(ward)
        return st.to_dict() if st else {"state": "none"}

    @app.post("/api/youtube/disconnect", dependencies=[Depends(require_auth)])
    async def api_youtube_disconnect(ward: str = Form(...)):
        _require_youtube_ward(ward)
        await youtube_services.manager.disconnect(ward)
        return {"ok": True}

    @app.post("/api/youtube/privacy", dependencies=[Depends(require_auth)])
    def api_youtube_privacy(ward: str = Form(...), privacy: str = Form(...)):
        _require_youtube_ward(ward)
        if privacy not in PRIVACY_CHOICES:
            raise HTTPException(status_code=400, detail=f"Privacy must be one of {', '.join(PRIVACY_CHOICES)}.")
        update_ward_credentials(credentials_path_for(config_path), ward, privacy=privacy)
        return {"ok": True}

    @app.get("/api/youtube/broadcasts", dependencies=[Depends(require_auth)])
    async def api_youtube_broadcasts(ward: str):
        cfg = _require_youtube_ward(ward)
        wc = _yt_ward(cfg, ward)
        if wc is None or not wc.yt_connected:
            raise HTTPException(status_code=409, detail="This ward isn't connected to YouTube.")
        try:
            data = await youtube_services.manager.overview(ward)
        except _YT_FAILURES as e:
            raise HTTPException(status_code=502, detail=f"Couldn't load this ward's YouTube streams ({e}).")
        return {"channel_title": wc.yt_channel_title, "default_title": broadcast_title(ward, date.today()),
                "privacy": wc.privacy, "privacy_choices": PRIVACY_CHOICES,
                "last_sweep": youtube_services.manager.last_sweep, **data}

    @app.post("/api/youtube/streams/{video_id}/keep", dependencies=[Depends(require_auth)])
    def api_youtube_keep(video_id: str, ward: str = Form(...), keep: bool = Form(...)):
        _require_youtube_ward(ward)
        youtube_services.manager.set_keep(ward, video_id, keep)
        return {"ok": True}

    @app.post("/api/youtube/streams/{video_id}/delete", dependencies=[Depends(require_auth)])
    async def api_youtube_delete(video_id: str, ward: str = Form(...)):
        _require_youtube_ward(ward)
        try:
            await youtube_services.manager.delete_now(ward, video_id)
        except PrepareError as e:
            raise HTTPException(status_code=409, detail=str(e))
        except _YT_FAILURES as e:
            raise HTTPException(status_code=502, detail=f"YouTube couldn't delete it: {e}")
        return {"ok": True}

    @app.get("/api/status", dependencies=[Depends(require_auth)])
    def api_status():
        presence["seen"] = time.monotonic()
        data = streamer.status().to_dict()
        data["cpu_temp_c"] = _read_cpu_temp_c()
        return data

    @app.get("/api/sources", dependencies=[Depends(require_auth)])
    async def api_sources():
        sources = await discovery.list()
        return [{"name": s.name, "address": s.address} for s in sources]

    @app.get("/api/youtube", dependencies=[Depends(require_auth)])
    async def api_youtube():
        """Best-effort liveness for the active ward's channel.

        Returns a claim ("live"/"scheduled") or an admission of ignorance
        ("not_visible"/"unavailable"/"unconfigured"). The UI must never turn
        the latter into a warning — see youtube.py for why a negative
        observation is uninformative here.

        Always 200, even when the check fails: this is decoration on a page
        whose real job is streaming, and a YouTube outage must not surface as
        an error banner over a working stream.
        """
        cfg = get_config()
        ward = cfg.stream.active()
        if ward is not None and _yt_ward(cfg, ward.name) is not None \
                and not youtube_services.manager.is_manual(ward.name):
            return await youtube_services.manager.status(ward.name)
        channel_id = ward.channel_id if ward else ""
        result = await liveness.check(channel_id)
        data = result.to_dict()
        data["channel_id"] = channel_id
        data["control_room_url"] = (
            YOUTUBE_CONTROL_ROOM_URL.format(channel_id=channel_id)
            if youtube.valid_channel_id(channel_id)
            else YOUTUBE_STUDIO_URL
        )
        data["mode"] = "scrape"
        return data

    @app.post("/api/youtube/go-live", dependencies=[Depends(require_auth)])
    async def api_youtube_go_live():
        cfg = get_config()
        ward = cfg.stream.active()
        if ward is None or _yt_ward(cfg, ward.name) is None or youtube_services.manager.is_manual(ward.name):
            raise HTTPException(status_code=409, detail="This stream isn't using a YouTube broadcast the appliance can start.")
        return await youtube_services.manager.go_live_now(ward.name)

    @app.post("/api/start", dependencies=[Depends(require_auth)])
    async def api_start(
        source: str = Form(...),
        quality: str = Form(...),
        skip_youtube: bool = Form(False),
        broadcast_id: str = Form(""),
        title: str = Form(""),
    ):
        cfg = get_config()
        active = cfg.stream.active()
        if active is None:
            raise HTTPException(
                status_code=400,
                detail="No ward is selected or the selected ward isn't set up correctly. Please contact your Stake Technology Specialist.",
            )
        if quality not in ("low", "medium", "high"):
            raise HTTPException(status_code=400, detail=f"Bad quality {quality!r}")

        # Validate the source exists in the discovery cache and resolve its address.
        # ndi-streamer's -n flag puts its value into NDIlib_source_t.p_url_address,
        # which expects an IP:port URL. Passing the friendly NDI name (e.g.,
        # "MACHINE (Source)") causes NDI to fail to connect — the subprocess
        # then hangs producing no stderr output. Send the discovered address
        # instead, falling back to the name only if discovery has no address.
        yt_ward = _yt_ward(cfg, active.name)
        use_api = yt_ward is not None and not skip_youtube
        if progress.get("in_flight"):
            raise HTTPException(status_code=409, detail="Already starting — hang on a few seconds.")
        _progress_reset(["camera", "youtube", "encoder", "video", "live"] if use_api else ["camera", "encoder", "video"])
        progress["in_flight"] = True
        try:
            progress["phase"] = "camera"
            sources = await discovery.list()
            matched = next((s for s in sources if s.name == source), None)
            if matched is None:
                raise HTTPException(status_code=409, detail=_progress_fail(
                    "Camera not found on the network. Make sure it is powered on, then wait a moment and try again."))
            progress["done"]["camera"] = f"Found {source}"

            # The broadcast must exist before the encoder connects or YouTube parks it in "Preparing stream".
            stream_key, watch_url = active.key, None
            prepared = None
            if yt_ward is not None and skip_youtube:
                # Studio's own broadcast listens on the pasted key, so prefer it over the API stream.
                stream_key = active.key or yt_ward.yt_stream_key
                youtube_services.manager.mark_manual(active.name)
            elif use_api:
                progress["phase"] = "youtube"
                try:
                    prepared = await youtube_services.manager.prepare(active.name, broadcast_id=broadcast_id, title=title)
                except PrepareError as e:
                    raise HTTPException(status_code=424, detail=_progress_fail(str(e), fallback=True))
                stream_key, watch_url = prepared.stream_key, prepared.watch_url
                progress["done"]["youtube"] = "Using the picked broadcast" if broadcast_id else (
                    "Reusing today's broadcast" if prepared.reused else "Created the broadcast")
                progress["watch_url"] = watch_url
            if not stream_key or stream_key.startswith("REPLACE_WITH"):
                raise HTTPException(status_code=400, detail=_progress_fail(
                    "No ward is selected or the selected ward isn't set up correctly. Please contact your Stake Technology Specialist."))

            # Persist the friendly name so the UI restores the selection across restarts.
            cfg.stream.last_source = source
            cfg.stream.quality = quality
            cfg.save(config_path)

            progress["phase"] = "encoder"
            connect_target = matched.address or matched.name
            # Only a broadcast already live skips the intro card.
            mode = "live" if prepared and prepared.went_live else "intro"
            try:
                await streamer.start(source=connect_target, stream_key=stream_key, quality=quality, mode=mode)
            except RuntimeError as e:
                raise HTTPException(status_code=409, detail=_progress_fail(str(e)))
            if prepared and mode == "intro":
                youtube_services.manager.note_on_intro(prepared.broadcast_id)
            presence["started"] = time.monotonic()
            progress["done"]["encoder"] = "Encoder running"
            progress["phase"] = "video"
        finally:
            progress["in_flight"] = False
        return {"ok": True, "watch_url": watch_url}

    @app.get("/api/start/progress", dependencies=[Depends(require_auth)])
    def api_start_progress():
        return {k: v for k, v in progress.items() if k != "in_flight"}

    @app.post("/api/stop", dependencies=[Depends(require_auth)])
    async def api_stop():
        return {"ok": True, "warning": await _stop_stream()}

    @app.post("/api/mute", dependencies=[Depends(require_auth)])
    async def api_mute(muted: bool = Form(...)):
        """Toggle audio output. If currently streaming, the subprocess restarts
        so the new audio mode takes effect — YouTube may briefly reconnect."""
        await streamer.set_muted(muted)
        return {"ok": True, "muted": muted}

    @app.post("/api/intro", dependencies=[Depends(require_auth)])
    async def api_intro(enabled: bool = Form(...)):
        """Toggle the intro card (hymns + ward card) without touching the RTMP session."""
        try:
            await streamer.set_intro_mode(enabled)
        except (FileNotFoundError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not enabled and youtube_services:
            youtube_services.manager.note_began()
        return {"ok": True, "intro_mode": enabled}

    @app.post("/api/sacrament", dependencies=[Depends(require_auth)])
    async def api_sacrament(enabled: bool = Form(...)):
        """Toggle sacrament mode: video swapped for a still image, audio off."""
        try:
            await streamer.set_sacrament_mode(enabled)
        except (FileNotFoundError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))
        if enabled and youtube_services:
            youtube_services.manager.note_began()
        return {"ok": True, "sacrament_mode": enabled}

    # ---- PTZ ---------------------------------------------------------------

    @app.get("/api/ptz/info", dependencies=[Depends(require_auth)])
    async def api_ptz_info():
        if ptz is None:
            cfg = get_config()
            return {
                "supported": False,
                "connected": False,
                "source": None,
                "presets": [{"name": p.name, "slot": p.slot} for p in cfg.ptz.presets],
                "default_preset": cfg.ptz.default_preset,
                "recall_speed": cfg.ptz.recall_speed,
                "move_speed": cfg.ptz.move_speed,
            }
        return await ptz.info()

    @app.post("/api/ptz/preset/{slot}", dependencies=[Depends(require_auth)])
    async def api_ptz_recall(slot: int, speed: Optional[float] = Form(None)):
        if ptz is None:
            raise HTTPException(status_code=503, detail="Camera controls are unavailable. Make sure the camera is connected on the network.")
        if not (0 <= slot <= 99):
            raise HTTPException(status_code=400, detail="slot must be 0..99")
        await ptz.recall_preset(slot, speed)
        return {"ok": True}

    @app.post("/api/ptz/preset/{slot}/store", dependencies=[Depends(require_auth)])
    async def api_ptz_store(slot: int):
        if ptz is None:
            raise HTTPException(status_code=503, detail="Camera controls are unavailable. Make sure the camera is connected on the network.")
        if not (0 <= slot <= 99):
            raise HTTPException(status_code=400, detail="slot must be 0..99")
        await ptz.store_preset(slot)
        return {"ok": True}

    @app.post("/api/ptz/pan_tilt", dependencies=[Depends(require_auth)])
    async def api_ptz_pan_tilt(pan: float = Form(...), tilt: float = Form(...)):
        if ptz is None:
            raise HTTPException(status_code=503, detail="Camera controls are unavailable. Make sure the camera is connected on the network.")
        await ptz.pan_tilt(_clamp_speed(pan), _clamp_speed(tilt))
        return {"ok": True}

    @app.post("/api/ptz/zoom", dependencies=[Depends(require_auth)])
    async def api_ptz_zoom(speed: float = Form(...)):
        if ptz is None:
            raise HTTPException(status_code=503, detail="Camera controls are unavailable. Make sure the camera is connected on the network.")
        await ptz.zoom(_clamp_speed(speed))
        return {"ok": True}

    @app.post("/api/ptz/nudge", dependencies=[Depends(require_auth)])
    async def api_ptz_nudge(pan: float = Form(0.0), tilt: float = Form(0.0), zoom: float = Form(0.0)):
        if ptz is None:
            raise HTTPException(status_code=503, detail="Camera controls are unavailable. Make sure the camera is connected on the network.")
        # Timed here, not by the browser, so a slow phone can't stretch a tap.
        seconds = get_config().ptz.nudge_ms / 1000
        if zoom:
            try:
                await ptz.zoom(_clamp_speed(zoom))
                await asyncio.sleep(seconds)
            finally:
                await ptz.zoom(0.0)
        else:
            try:
                await ptz.pan_tilt(_clamp_speed(pan), _clamp_speed(tilt))
                await asyncio.sleep(seconds)
            finally:
                await ptz.pan_tilt(0.0, 0.0)
        return {"ok": True}

    @app.post("/api/ptz/stop", dependencies=[Depends(require_auth)])
    async def api_ptz_stop():
        if ptz is None:
            raise HTTPException(status_code=503, detail="Camera controls are unavailable. Make sure the camera is connected on the network.")
        await ptz.stop()
        return {"ok": True}

    @app.get("/api/preview.jpg", dependencies=[Depends(require_auth)])
    async def api_preview():
        # 503s here are normal during boot and whenever the camera isn't on
        # the network yet; the UI hides the preview frame and silently
        # retries, so the operator never sees these unless they're looking
        # at the network tab.
        if ptz is None:
            raise HTTPException(status_code=503, detail="Camera not connected yet")
        jpg = await ptz.snapshot_jpeg()
        if jpg is None:
            raise HTTPException(status_code=503, detail="Waiting for first frame from camera")
        return Response(
            content=jpg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.post("/api/config", dependencies=[Depends(require_auth)])
    def api_config(
        active_ward: Optional[str] = Form(None),
        quality: Optional[str] = Form(None),
        last_source: Optional[str] = Form(None),
    ):
        cfg = get_config()
        if last_source is not None:
            # Deliberately unvalidated against the discovery cache. This is the
            # source PtzController connects to, and the /camera page writes it
            # whenever the operator picks a camera. Rejecting names that are
            # momentarily absent from discovery (cameras drop off the network
            # for a beat all the time) would lose the operator's choice.
            # /api/start takes the same permissive approach.
            cfg.stream.last_source = last_source
        if active_ward is not None:
            if cfg.stream.find_ward(active_ward) is None:
                raise HTTPException(
                    status_code=400,
                    detail="The selected ward is no longer set up on this appliance. Please contact your Stake Technology Specialist.",
                )
            cfg.stream.active_ward = active_ward
        if quality is not None:
            if quality not in ("low", "medium", "high"):
                raise HTTPException(status_code=400, detail=f"Bad quality {quality!r}")
            cfg.stream.quality = quality
        cfg.save(config_path)
        return {"ok": True}

    return app
