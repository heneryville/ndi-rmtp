"""Per-ward YouTube broadcast lifecycle (create+bind before the encoder connects) and retention."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import httpx

from .config import Credentials, update_ward_credentials
from .youtube_api import MARKER_LINE, Broadcast, YouTubeClient, YouTubeError
from .youtube_auth import AuthError, DeviceFlows, ReauthRequired, TokenStore

logger = logging.getLogger(__name__)

REUSE_WINDOW = timedelta(hours=12)
RETENTION = timedelta(days=2)
SWEEP_FIRST_DELAY_S = 120
SWEEP_INTERVAL_S = 6 * 3600
STATUS_CACHE_S = 5.0
# A stopped broadcast stays open this long so a mistaken Stop can restart into it.
FINISH_DELAY_S = 600
TITLE_MAX = 100
STREAM_TITLE = "ndi-rmtp appliance"
_OPEN_STATES = ("created", "ready", "testStarting", "testing", "liveStarting", "live")

_REASON_MESSAGES = {
    "liveStreamingNotEnabled": "This YouTube channel doesn't have live streaming turned on. Enable it in YouTube Studio (new channels wait 24 hours).",
    "quotaExceeded": "The appliance has used up today's YouTube quota. Use Start without YouTube setup.",
    "insufficientLivePermissions": "This Google account can't live stream on this channel.",
}


_STILL_LIVE = "The stream stopped, but YouTube may still show as live. End it in YouTube Studio."


class PrepareError(Exception):
    pass


@dataclass
class Prepared:
    broadcast_id: str
    stream_key: str
    watch_url: str
    reused: bool = False
    went_live: bool = False


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _description_prefix(ward: str) -> str:
    return f"{ward} sacrament meeting."


def broadcast_title(ward: str, day: date) -> str:
    suffix = f" Sacrament - {day:%b} {day.day}, {day.year}"
    name = ward.removesuffix(" Ward")
    return name[: TITLE_MAX - len(suffix)] + suffix


class BroadcastManager:
    def __init__(self, client: YouTubeClient, tokens: TokenStore, creds_path: Path,
                 now: Callable[[], datetime] = _utcnow, today: Callable[[], date] = date.today,
                 clock: Callable[[], float] = time.monotonic,
                 pasted_key: Callable[[str], str] = lambda ward: "",
                 finish_delay_s: float = FINISH_DELAY_S, sleep=asyncio.sleep):
        self._client = client
        self._pasted_key = pasted_key
        self._tokens = tokens
        self._path = creds_path
        self._now = now
        self._today = today
        self._clock = clock
        self._locks: dict[str, asyncio.Lock] = {}
        self._active: dict[str, str] = {}
        # Picked broadcasts made in Studio without auto-start; status() pushes them live.
        self._go_live: set[str] = set()
        self._finish_delay = finish_delay_s
        self._sleep = sleep
        # ward -> (broadcast id, delayed-complete task, when it ends)
        self._pending: dict[str, tuple[str, asyncio.Task, datetime]] = {}
        # The ward whose stream is running, so Stop ends it even if the selector changed.
        self.started_ward: str | None = None
        self._manual: set[str] = set()
        self._status_cache: dict[str, tuple[float, dict]] = {}
        self.last_sweep: dict = {"at": None, "error": None}
        # broadcast id -> left the intro card; auto-start sets actualStartTime while the intro is still up.
        self._began: dict[str, bool] = {}

    def _ward(self, ward: str):
        return Credentials.load(self._path).for_ward(ward)

    async def complete_connection(self, ward: str, tokens: dict) -> None:
        self._tokens.seed(ward, tokens)
        channel_id, title = await self._client.my_channel(ward)
        # Bind to the stream behind the pasted key so one key works for API, fallback and OBS alike.
        key = self._pasted_key(ward).strip()
        stream_id = await self._client.find_stream_by_key(ward, key) if key and not key.startswith("REPLACE_WITH") else None
        if stream_id is None:
            stream_id, key = await self._client.create_stream(ward, STREAM_TITLE)
        update_ward_credentials(self._path, ward, channel_id=channel_id, yt_channel_title=title,
                                yt_stream_id=stream_id, yt_stream_key=key)
        logger.info("ward %r connected to YouTube channel %r", ward, title)

    async def disconnect(self, ward: str) -> None:
        await self._flush_pending(ward)  # end it while we still hold a token
        await self._tokens.revoke(ward)
        self._active.pop(ward, None)
        self._status_cache.pop(ward, None)

    def _is_ours_on(self, b: Broadcast, ward: str, stream_id: str) -> bool:
        # Wards sharing a channel can share a stream; the description prefix says whose broadcast it is.
        return b.is_ours and b.bound_stream_id == stream_id and b.description.startswith(_description_prefix(ward))

    def _recent(self, b: Broadcast) -> bool:
        return b.scheduled_start is not None and self._now() - b.scheduled_start < REUSE_WINDOW

    async def prepare(self, ward: str, broadcast_id: str = "", title: str = "") -> Prepared:
        """Broadcast for this Start: the picked one, a new one titled `title`, or today's (reused or new)."""
        lock = self._locks.setdefault(ward, asyncio.Lock())
        async with lock:
            try:
                if broadcast_id:
                    return await self._prepare_picked(ward, broadcast_id)
                title = title.strip()[:TITLE_MAX]
                if title:
                    await self._flush_pending(ward)
                else:
                    self._resume_pending(ward)
                return await self._prepare(ward, title=title)
            except ReauthRequired:
                raise PrepareError("This ward's YouTube sign-in stopped working. Go Back, then Next, to connect it again.")
            except YouTubeError as e:
                raise PrepareError(_REASON_MESSAGES.get(e.reason, f"YouTube refused to create the broadcast ({e.reason})."))
            except (httpx.HTTPError, AuthError) as e:
                raise PrepareError(f"Couldn't reach YouTube ({e}).")

    def mark_manual(self, ward: str) -> None:
        """A Start that skipped the API: Stop must not end anything and status falls back to scraping."""
        self._manual.add(ward)
        self._active.pop(ward, None)
        self.started_ward = ward

    def is_manual(self, ward: str) -> bool:
        return ward in self._manual

    def note_on_intro(self, broadcast_id: str) -> None:
        """This process started `broadcast_id` on the intro card."""
        self._began[broadcast_id] = False

    def note_began(self) -> None:
        """The running stream left the intro for the meeting."""
        bid = self._active.get(self.started_ward or "")
        if bid:
            self._began[bid] = True

    def _went_live(self, b: Broadcast) -> bool:
        return self._began.get(b.id, b.actual_start is not None)

    async def _recorded(self, ward: str) -> Broadcast | None:
        # The list endpoint can lag a just-created broadcast; trust our own record first.
        bid = self._active.get(ward)
        if not bid:
            return None
        b = await self._client.get_broadcast(ward, bid)
        if b and b.is_ours and b.description.startswith(_description_prefix(ward)) \
                and self._recent(b) and b.life_cycle_status in _OPEN_STATES:
            return b
        return None

    def _other_wards(self, b: Broadcast, ward: str) -> bool:
        return b.is_ours and not b.description.startswith(_description_prefix(ward))

    async def choices(self, ward: str) -> list[dict]:
        """Scheduled or running broadcasts this ward could stream into, soonest first."""
        rows = []
        for status in ("active", "upcoming"):
            for b in await self._client.list_broadcasts(ward, status):
                if self._other_wards(b, ward) or b.life_cycle_status not in _OPEN_STATES:
                    continue
                # Studio's hidden "Stream now" placeholder is the only upcoming broadcast with no time.
                if status == "upcoming" and b.scheduled_start is None:
                    continue
                rows.append({
                    "id": b.id, "title": b.title, "status": b.life_cycle_status, "privacy": b.privacy,
                    "scheduled_start": b.scheduled_start.isoformat() if b.scheduled_start else None,
                    "watch_url": b.watch_url, "auto_start": b.auto_start,
                    "ending_at": self._ending_at(ward, b.id),
                })
        rows.sort(key=lambda r: r["scheduled_start"] or "")
        return rows

    async def _prepare_picked(self, ward: str, broadcast_id: str) -> Prepared:
        w = self._ward(ward)
        if not w.yt_connected:
            raise ReauthRequired(ward)
        pending = self._pending.get(ward)
        if pending and pending[0] == broadcast_id:
            self._resume_pending(ward)
        else:
            await self._flush_pending(ward)
        b = await self._client.get_broadcast(ward, broadcast_id)
        if b is None or b.life_cycle_status not in _OPEN_STATES:
            raise PrepareError("That broadcast has ended or was deleted on YouTube. Pick another or make a new one.")
        if self._other_wards(b, ward):
            raise PrepareError("That broadcast belongs to another ward. Pick another or make a new one.")
        if b.bound_stream_id != w.yt_stream_id:
            if b.life_cycle_status in ("testStarting", "testing", "liveStarting", "live"):
                raise PrepareError("That broadcast is already live from another encoder. Pick another or make a new one.")
            await self._client.bind(ward, b.id, w.yt_stream_id)
        stream_key = w.yt_stream_key or await self._client.get_stream_key(ward, w.yt_stream_id)
        if not b.auto_start:
            self._go_live.add(b.id)
        self._active[ward] = b.id
        self._manual.discard(ward)
        self.started_ward = ward
        self._status_cache.pop(ward, None)
        logger.info("using picked broadcast %s for %r", b.id, ward)
        return Prepared(b.id, stream_key, b.watch_url, reused=True, went_live=self._went_live(b))

    async def _prepare(self, ward: str, title: str = "") -> Prepared:
        w = self._ward(ward)
        if not w.yt_connected:
            raise ReauthRequired(ward)
        stream_key = w.yt_stream_key or await self._client.get_stream_key(ward, w.yt_stream_id)
        # An explicit title is a request for a brand-new broadcast, never a reuse.
        reuse = None if title else await self._recorded(ward)
        created = False
        for status in ("active", "upcoming") if reuse is None else ():
            for b in await self._client.list_broadcasts(ward, status):
                if not self._is_ours_on(b, ward, w.yt_stream_id):
                    continue
                if self._recent(b):
                    if not title:
                        reuse = reuse or b
                    continue
                # Stale leftovers stay bound to the reusable stream and could auto-start; clear them.
                try:
                    if status == "active":
                        await self._client.complete(ward, b.id)
                    else:
                        await self._client.delete_broadcast(ward, b.id)
                    logger.info("cleared stale %s broadcast %s for %r", status, b.id, ward)
                except YouTubeError as e:
                    logger.warning("couldn't clear stale broadcast %s for %r: %s", b.id, ward, e)
        if reuse is None:
            created = True
            reuse = await self._client.create_broadcast(
                ward, title=title or broadcast_title(ward, self._today()),
                description=f"{_description_prefix(ward)}\n\n{MARKER_LINE}",
                privacy=w.privacy, start=self._now(),
            )
            await self._client.bind(ward, reuse.id, w.yt_stream_id)
            logger.info("created broadcast %s for %r", reuse.id, ward)
        self._active[ward] = reuse.id
        self._manual.discard(ward)
        self.started_ward = ward
        self._status_cache.pop(ward, None)
        return Prepared(reuse.id, stream_key, reuse.watch_url, reused=not created,
                        went_live=not created and self._went_live(reuse))

    async def finish(self, ward: str) -> str | None:
        if self.started_ward == ward:
            self.started_ward = None
        if ward in self._manual:
            self._manual.discard(ward)
            return None
        bid = self._active.pop(ward, None)
        self._go_live.discard(bid)
        if bid is None:
            try:
                stream_id = self._ward(ward).yt_stream_id
                live = [b for b in await self._client.list_broadcasts(ward, "active") if self._is_ours_on(b, ward, stream_id)]
            except (YouTubeError, httpx.HTTPError, ReauthRequired, AuthError) as e:
                logger.warning("couldn't look up the live broadcast for %r: %s", ward, e)
                return _STILL_LIVE
            if not live:
                return None
            bid = live[0].id
        if self._finish_delay <= 0:
            return await self._complete(ward, bid)
        await self._flush_pending(ward)
        self._status_cache.pop(ward, None)
        self._pending[ward] = (bid, asyncio.create_task(self._complete_later(ward, bid)),
                               self._now() + timedelta(seconds=self._finish_delay))
        logger.info("broadcast %s for %r ends in %ds unless restarted", bid, ward, self._finish_delay)
        return None

    async def _complete_later(self, ward: str, bid: str) -> None:
        await self._sleep(self._finish_delay)
        self._pending.pop(ward, None)
        if warning := await self._complete(ward, bid):
            logger.warning("delayed end of %s for %r failed: %s", bid, ward, warning)

    async def _complete(self, ward: str, bid: str) -> str | None:
        try:
            await self._client.complete(ward, bid)
            logger.info("completed broadcast %s for %r", bid, ward)
        except YouTubeError as e:
            if e.reason in ("redundantTransition", "invalidTransition"):
                return None
            logger.warning("couldn't complete broadcast for %r: %s", ward, e)
            return _STILL_LIVE
        except (httpx.HTTPError, ReauthRequired, AuthError) as e:
            logger.warning("couldn't complete broadcast for %r: %s", ward, e)
            return _STILL_LIVE
        finally:
            self._status_cache.pop(ward, None)
        return None

    def _ending_at(self, ward: str, bid: str) -> str | None:
        pending = self._pending.get(ward)
        return pending[2].isoformat() if pending and pending[0] == bid else None

    def _resume_pending(self, ward: str) -> None:
        """Restarting within the grace window: keep the stopped broadcast instead of ending it."""
        pending = self._pending.pop(ward, None)
        if pending:
            pending[1].cancel()
            self._active[ward] = pending[0]
            logger.info("resuming stopped broadcast %s for %r", pending[0], ward)

    async def _flush_pending(self, ward: str) -> None:
        """End a stopped broadcast now, before something else takes its stream."""
        pending = self._pending.pop(ward, None)
        if pending:
            pending[1].cancel()
            await self._complete(ward, pending[0])

    async def status(self, ward: str) -> dict:
        cached = self._status_cache.get(ward)
        if cached and self._clock() - cached[0] < STATUS_CACHE_S:
            return cached[1]
        w = self._ward(ward)
        data = {"mode": "api", "connected": w.yt_connected, "needs_reconnect": w.yt_needs_reconnect,
                "channel_title": w.yt_channel_title, "state": "none", "watch_url": "",
                "manual_start": False, "go_live_error": None}
        bid = self._active.get(ward)
        if bid and w.yt_connected:
            try:
                b = await self._client.get_broadcast(ward, bid)
                if b:
                    data["state"], data["watch_url"] = b.life_cycle_status, b.watch_url
                    if bid in self._go_live:
                        data["manual_start"] = True
                        data["go_live_error"] = await self._push_live(ward, b)
            except (YouTubeError, httpx.HTTPError, ReauthRequired, AuthError) as e:
                data["state"] = "unavailable"
                logger.info("status check for %r failed: %s", ward, e)
        self._status_cache[ward] = (self._clock(), data)
        return data

    async def go_live_now(self, ward: str) -> dict:
        """The operator's "Go live now": push the picked broadcast on immediately, not at the next poll."""
        self._status_cache.pop(ward, None)
        return await self.status(ward)

    async def _push_live(self, ward: str, b: Broadcast) -> str | None:
        # Studio broadcasts usually have the monitor stream on, and then YouTube only accepts ready → testing → live.
        step = {"ready": "testing" if b.monitor_stream else "live", "testing": "live"}.get(b.life_cycle_status)
        if step is None:
            if b.life_cycle_status in ("live", "complete"):
                self._go_live.discard(b.id)
            return None
        try:
            await self._client.transition(ward, b.id, step)
            if step == "live":
                self._go_live.discard(b.id)
            logger.info("transitioned picked broadcast %s to %s for %r", b.id, step, ward)
            return None
        except YouTubeError as e:
            # Fails until YouTube sees the encoder's data; the next status poll retries.
            logger.info("broadcast %s not ready for %s yet: %s", b.id, step, e)
            if e.reason == "errorStreamInactive":
                return None
            return f"YouTube won't start it yet ({e.reason})."

    def _expired(self, b: Broadcast) -> bool:
        if b.life_cycle_status == "complete":
            return b.actual_end is not None and self._now() - b.actual_end > RETENTION
        # Created but never went live: age it from its scheduled start.
        return b.life_cycle_status in ("ready", "created") and b.scheduled_start is not None \
            and self._now() - b.scheduled_start > RETENTION

    async def sweep(self) -> list[str]:
        creds = Credentials.load(self._path)
        # Wards sharing a channel see the same broadcasts, so a keep from any ward protects it.
        kept = {vid for w in creds.wards.values() for vid in w.yt_keep}
        deleted, errors = [], []
        for name, w in creds.wards.items():
            if not w.yt_connected:
                continue
            try:
                # A restart loses delayed ends; finish any of ours left live with nothing feeding it.
                running = set(self._active.values()) | {v[0] for v in self._pending.values()}
                for b in await self._client.list_broadcasts(name, "active"):
                    if self._is_ours_on(b, name, w.yt_stream_id) and b.id not in running:
                        await self._complete(name, b.id)
                for status in ("completed", "upcoming"):
                    for b in await self._client.list_broadcasts(name, status):
                        if b.is_ours and b.id not in kept and b.id not in deleted and self._expired(b):
                            if b.life_cycle_status == "complete":
                                await self._client.delete_video(name, b.id)
                            else:
                                await self._client.delete_broadcast(name, b.id)
                            logger.info("retention: deleted %s %r for ward %r", b.id, b.title, name)
                            deleted.append(b.id)
            except (YouTubeError, httpx.HTTPError, ReauthRequired, AuthError) as e:
                logger.warning("retention sweep failed for %r: %s", name, e)
                errors.append(f"{name}: {e}")
        self.last_sweep = {"at": self._now().isoformat(timespec="seconds"),
                           "error": "; ".join(errors) or None}
        return deleted

    async def run_sweeper(self, sleep=asyncio.sleep) -> None:
        await sleep(SWEEP_FIRST_DELAY_S)
        while True:
            try:
                await self.sweep()
            except Exception:
                logger.exception("retention sweep crashed")
            await sleep(SWEEP_INTERVAL_S)

    async def overview(self, ward: str) -> dict:
        """What the stream picker shows: broadcasts to stream into, and this ward's past ones."""
        w = self._ward(ward)
        past = []
        for b in await self._client.list_broadcasts(ward, "completed"):
            if not b.is_ours or self._other_wards(b, ward):
                continue
            past.append({
                "id": b.id, "title": b.title, "privacy": b.privacy,
                "ended_at": b.actual_end.isoformat() if b.actual_end else None,
                "delete_on": (b.actual_end + RETENTION).date().isoformat() if b.actual_end else None,
                "kept": b.id in w.yt_keep, "watch_url": b.watch_url,
            })
        past.sort(key=lambda r: r["ended_at"] or "", reverse=True)
        return {"broadcasts": await self.choices(ward), "past": past}

    def set_keep(self, ward: str, video_id: str, keep: bool) -> None:
        current = [v for v in self._ward(ward).yt_keep if v != video_id]
        update_ward_credentials(self._path, ward, yt_keep=current + [video_id] if keep else current)

    async def delete_now(self, ward: str, video_id: str) -> None:
        b = await self._client.get_broadcast(ward, video_id)
        # Only ever delete what this appliance created, and never a broadcast people are watching.
        if b is None or not b.is_ours:
            raise PrepareError("That video wasn't created by this appliance, so it won't be deleted from here.")
        if b.life_cycle_status in ("live", "liveStarting", "testing", "testStarting"):
            raise PrepareError("That broadcast is live right now. Stop it before deleting.")
        await self._client.delete_video(ward, video_id)
        self.set_keep(ward, video_id, False)
        logger.info("deleted %s %r for ward %r on request", video_id, b.title, ward)


@dataclass
class YouTubeServices:
    manager: BroadcastManager
    flows: DeviceFlows
