import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from ndi_rmtp.broadcasts import BroadcastManager, PrepareError, broadcast_title
from ndi_rmtp.config import Credentials, update_ward_credentials
from ndi_rmtp.youtube_api import MARKER_LINE, Broadcast, YouTubeError
from ndi_rmtp.youtube_auth import ReauthRequired

NOW = datetime(2026, 10, 11, 16, 0, tzinfo=timezone.utc)


def bc(id, status="ready", stream="s1", ours=True, start=NOW, end=None, privacy="public", actual_start=None):
    return Broadcast(id=id, title=f"title {id}", description=f"W sacrament meeting.\n\n{MARKER_LINE}" if ours else "obs",
                     privacy=privacy, life_cycle_status=status, bound_stream_id=stream,
                     scheduled_start=start, actual_end=end, actual_start=actual_start)


class FakeClient:
    def __init__(self):
        self.lists = {"active": [], "upcoming": [], "completed": []}
        self.created, self.bound, self.completed, self.deleted = [], [], [], []
        self.deleted_broadcasts = []
        self.fail_on = {}
        self.broadcasts = {}

    def _maybe_fail(self, name):
        if name in self.fail_on:
            raise self.fail_on[name]

    async def my_channel(self, ward): return ("UCchan", "Ward Channel")
    async def create_stream(self, ward, title):
        self.streams_created = getattr(self, "streams_created", 0) + 1
        return ("s1", "ingest-key")

    async def find_stream_by_key(self, ward, key):
        return {"pasted-key": "s-pasted"}.get(key)
    async def get_stream_key(self, ward, sid): return "ingest-key"

    async def list_broadcasts(self, ward, status, max_pages=10):
        self._maybe_fail("list")
        return list(self.lists[status])

    async def create_broadcast(self, ward, *, title, description, privacy, start):
        self._maybe_fail("create")
        await asyncio.sleep(0)  # yield so concurrent prepares would interleave without the lock
        b = bc(f"new{len(self.created) + 1}", stream="", privacy=privacy)
        self.created.append((title, description, privacy))
        self.lists["upcoming"].append(b)
        return b

    async def bind(self, ward, bid, sid):
        self._maybe_fail("bind")
        self.bound.append((bid, sid))
        for b in self.lists["upcoming"]:
            if b.id == bid:
                b.bound_stream_id = sid

    async def get_broadcast(self, ward, bid): return self.broadcasts.get(bid)

    async def complete(self, ward, bid):
        self._maybe_fail("complete")
        self.completed.append(bid)

    async def delete_broadcast(self, ward, bid):
        self.deleted_broadcasts.append(bid)

    async def delete_video(self, ward, vid):
        self._maybe_fail("delete")
        self.deleted.append(vid)


async def _transition(self, ward, bid, status):
    self._maybe_fail("transition")
    self.transitions = getattr(self, "transitions", []) + [(bid, status)]
FakeClient.transition = _transition


class FakeTokens:
    def __init__(self): self.seeded = []; self.revoked = []
    def seed(self, ward, tokens): self.seeded.append(ward)
    async def revoke(self, ward): self.revoked.append(ward)


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "credentials.toml"
    update_ward_credentials(path, "W", yt_refresh_token="rt", yt_stream_id="s1",
                            yt_stream_key="ingest-key", privacy="unlisted")
    client = FakeClient()
    mgr = BroadcastManager(client, FakeTokens(), path, now=lambda: NOW,
                           today=lambda: date(2026, 10, 11), finish_delay_s=0)
    return mgr, client, path


def test_title_format_and_truncation():
    assert broadcast_title("Jordan Willows 7th Ward", date(2036, 10, 23)) == "Jordan Willows 7th Sacrament - Oct 23, 2036"
    assert broadcast_title("Test Ward", date(2026, 10, 11)) == "Test Sacrament - Oct 11, 2026"
    long = broadcast_title("X" * 200, date(2026, 10, 11))
    assert len(long) == 100 and long.endswith("Sacrament - Oct 11, 2026")


async def test_complete_connection_stores_channel_and_stream(tmp_path):
    path = tmp_path / "credentials.toml"
    mgr = BroadcastManager(FakeClient(), FakeTokens(), path)
    await mgr.complete_connection("W", {"refresh_token": "rt", "access_token": "a", "expires_in": 1})
    w = Credentials.load(path).for_ward("W")
    assert (w.channel_id, w.yt_channel_title, w.yt_stream_id, w.yt_stream_key) == ("UCchan", "Ward Channel", "s1", "ingest-key")


async def test_prepare_creates_and_binds_with_ward_privacy(setup):
    mgr, client, _ = setup
    p = await mgr.prepare("W")
    assert client.created[0][0] == "W Sacrament - Oct 11, 2026"
    assert MARKER_LINE in client.created[0][1] and client.created[0][2] == "unlisted"
    assert client.bound == [("new1", "s1")]
    assert (p.broadcast_id, p.stream_key) == ("new1", "ingest-key")


async def test_prepare_reuses_recent_upcoming_ours(setup):
    mgr, client, _ = setup
    client.lists["upcoming"] = [bc("old", start=NOW - timedelta(hours=1))]
    assert (await mgr.prepare("W")).broadcast_id == "old"
    assert client.created == []


async def test_prepare_reuses_recent_active_ours(setup):
    mgr, client, _ = setup
    client.lists["active"] = [bc("live1", status="live", start=NOW - timedelta(minutes=30))]
    assert (await mgr.prepare("W")).broadcast_id == "live1"


async def test_prepare_ignores_unmarked_or_other_stream(setup):
    mgr, client, _ = setup
    client.lists["upcoming"] = [bc("obs", ours=False), bc("other", stream="s2")]
    assert (await mgr.prepare("W")).broadcast_id == "new1"


async def test_prepare_completes_stale_active_and_creates_new(setup):
    mgr, client, _ = setup
    client.lists["active"] = [bc("lastweek", status="live", start=NOW - timedelta(days=7))]
    p = await mgr.prepare("W")
    assert client.completed == ["lastweek"] and p.broadcast_id == "new1"


async def test_concurrent_prepare_creates_one_broadcast(setup):
    mgr, client, _ = setup
    a, b = await asyncio.gather(mgr.prepare("W"), mgr.prepare("W"))
    assert len(client.created) == 1 and a.broadcast_id == b.broadcast_id


@pytest.mark.parametrize("exc,needle", [
    (YouTubeError("liveStreamingNotEnabled", 403), "live streaming"),
    (YouTubeError("quotaExceeded", 403), "quota"),
    (ReauthRequired("W"), "sign-in stopped working"),
])
async def test_prepare_maps_errors_to_messages(setup, exc, needle):
    mgr, client, _ = setup
    client.fail_on["create"] = exc
    with pytest.raises(PrepareError) as e:
        await mgr.prepare("W")
    assert needle in str(e.value).lower()


async def test_prepare_network_failure_is_prepare_error(setup):
    import httpx
    mgr, client, _ = setup
    client.fail_on["list"] = httpx.ConnectError("down")
    with pytest.raises(PrepareError, match="reach YouTube"):
        await mgr.prepare("W")


async def test_finish_completes_prepared_broadcast(setup):
    mgr, client, _ = setup
    await mgr.prepare("W")
    assert await mgr.finish("W") is None
    assert client.completed == ["new1"]


async def test_finish_without_record_looks_up_active(setup):
    mgr, client, _ = setup
    client.lists["active"] = [bc("live1", status="live")]
    await mgr.finish("W")
    assert client.completed == ["live1"]


@pytest.mark.parametrize("reason", ["redundantTransition", "invalidTransition"])
async def test_finish_tolerates_expected_transitions(setup, reason):
    mgr, client, _ = setup
    await mgr.prepare("W")
    client.fail_on["complete"] = YouTubeError(reason, 403)
    assert await mgr.finish("W") is None


async def test_finish_other_error_returns_warning(setup):
    mgr, client, _ = setup
    await mgr.prepare("W")
    client.fail_on["complete"] = YouTubeError("backendError", 500)
    assert "still show as live" in await mgr.finish("W")


async def test_status_reports_lifecycle_and_caches(setup):
    mgr, client, _ = setup
    await mgr.prepare("W")
    client.broadcasts["new1"] = bc("new1", status="live")
    s = await mgr.status("W")
    assert s["state"] == "live" and s["watch_url"].endswith("new1") and s["connected"]
    client.broadcasts["new1"] = bc("new1", status="complete")
    assert (await mgr.status("W"))["state"] == "live"  # within 5 s cache


async def test_status_with_no_broadcast(setup):
    mgr, _, _ = setup
    assert (await mgr.status("W"))["state"] == "none"


async def test_disconnect_revokes_and_forgets_record(setup):
    mgr, client, _ = setup
    await mgr.prepare("W")
    await mgr.disconnect("W")
    assert mgr._tokens.revoked == ["W"] and "W" not in mgr._active


OLD_END = NOW - timedelta(days=8)
NEW_END = NOW - timedelta(days=1)


async def test_sweep_deletes_only_ours_older_than_retention(setup):
    mgr, client, _ = setup
    client.lists["completed"] = [
        bc("old", status="complete", end=OLD_END),
        bc("recent", status="complete", end=NEW_END),
        bc("obs", status="complete", end=OLD_END, ours=False),
    ]
    assert await mgr.sweep() == ["old"]
    assert client.deleted == ["old"]
    assert mgr.last_sweep["error"] is None and mgr.last_sweep["at"]


async def test_sweep_deletes_stale_upcoming_never_live(setup):
    mgr, client, _ = setup
    client.lists["upcoming"] = [bc("never", start=NOW - timedelta(days=8)), bc("fresh", start=NOW)]
    await mgr.sweep()
    assert client.deleted_broadcasts == ["never"]


async def test_sweep_respects_keep_from_any_ward(setup):
    mgr, client, path = setup
    update_ward_credentials(path, "Other", yt_keep=["old"])  # shared channel, kept by the other ward
    client.lists["completed"] = [bc("old", status="complete", end=OLD_END)]
    await mgr.sweep()
    assert client.deleted == []


async def test_sweep_skips_unconnected_wards(setup):
    mgr, client, path = setup
    update_ward_credentials(path, "W", yt_refresh_token="")
    client.lists["completed"] = [bc("old", status="complete", end=OLD_END)]
    await mgr.sweep()
    assert client.deleted == []


async def test_sweep_one_ward_failing_does_not_stop_others(tmp_path):
    path = tmp_path / "credentials.toml"
    for w in ("A", "B"):
        update_ward_credentials(path, w, yt_refresh_token="rt", yt_stream_id="s1")

    class Split(FakeClient):
        async def list_broadcasts(self, ward, status, max_pages=10):
            if ward == "A":
                raise YouTubeError("backendError", 500)
            return [bc("old", status="complete", end=OLD_END)] if status == "completed" else []

    client = Split()
    mgr = BroadcastManager(client, FakeTokens(), path, now=lambda: NOW, finish_delay_s=0)
    assert await mgr.sweep() == ["old"]
    assert "A" in mgr.last_sweep["error"]


async def test_overview_lists_this_wards_past_with_delete_date(setup):
    mgr, client, path = setup
    client.lists["completed"] = [bc("old", status="complete", end=OLD_END), bc("obs", status="complete", end=OLD_END, ours=False),
                                 other_ward("v", status="complete", end=OLD_END)]
    client.lists["upcoming"] = [bc("next")]
    update_ward_credentials(path, "W", yt_keep=["old"])
    data = await mgr.overview("W")
    rows = data["past"]
    assert [r["id"] for r in rows] == ["old"] and [r["id"] for r in data["broadcasts"]] == ["next"]
    assert rows[0]["kept"] is True and rows[0]["delete_on"] == (OLD_END + timedelta(days=2)).date().isoformat()


async def test_set_keep_toggles(setup):
    mgr, _, path = setup
    mgr.set_keep("W", "v1", True); mgr.set_keep("W", "v1", True)
    assert Credentials.load(path).for_ward("W").yt_keep == ["v1"]
    mgr.set_keep("W", "v1", False)
    assert Credentials.load(path).for_ward("W").yt_keep == []


async def test_delete_now_refuses_unmarked_video(setup):
    mgr, client, _ = setup
    client.broadcasts["obs"] = bc("obs", ours=False, status="complete")
    with pytest.raises(PrepareError):
        await mgr.delete_now("W", "obs")
    client.broadcasts["ours"] = bc("ours", status="complete")
    await mgr.delete_now("W", "ours")
    assert client.deleted == ["ours"]


async def test_delete_now_refuses_live_broadcast(setup):
    mgr, client, _ = setup
    client.broadcasts["live1"] = bc("live1", status="live")
    with pytest.raises(PrepareError):
        await mgr.delete_now("W", "live1")


async def test_prepare_deletes_stale_upcoming_so_it_cannot_auto_start(setup):
    mgr, client, _ = setup
    client.lists["upcoming"] = [bc("stale", start=NOW - timedelta(days=7))]
    p = await mgr.prepare("W")
    assert client.deleted_broadcasts == ["stale"] and p.broadcast_id == "new1"


async def test_prepare_survives_failed_stale_complete(setup):
    mgr, client, _ = setup
    client.lists["active"] = [bc("lastweek", status="live", start=NOW - timedelta(days=7))]
    client.fail_on["complete"] = YouTubeError("invalidTransition", 403)
    assert (await mgr.prepare("W")).broadcast_id == "new1"


async def test_prepare_reuses_recorded_broadcast_without_listing(setup):
    # The list may lag a just-created broadcast; the in-memory record must win.
    mgr, client, _ = setup
    first = await mgr.prepare("W")
    client.lists["upcoming"] = []
    client.broadcasts[first.broadcast_id] = bc(first.broadcast_id, status="ready")
    assert (await mgr.prepare("W")).broadcast_id == first.broadcast_id
    assert len(client.created) == 1


async def test_started_ward_survives_ward_switch(setup):
    mgr, client, _ = setup
    await mgr.prepare("W")
    assert mgr.started_ward == "W"
    await mgr.finish("W")
    assert mgr.started_ward is None


async def test_manual_start_is_not_finished_and_reports_scrape(setup):
    mgr, client, _ = setup
    mgr.mark_manual("W")
    assert mgr.is_manual("W") and mgr.started_ward == "W"
    assert await mgr.finish("W") is None
    assert client.completed == [] and not mgr.is_manual("W")


async def test_sweep_deletes_stale_upcoming_with_live_broadcasts_delete(setup):
    mgr, client, _ = setup
    client.lists["upcoming"] = [bc("never", start=NOW - timedelta(days=8))]
    await mgr.sweep()
    assert client.deleted_broadcasts == ["never"] and client.deleted == []


async def test_complete_connection_binds_to_the_pasted_key_stream(tmp_path):
    path = tmp_path / "credentials.toml"
    client = FakeClient()
    mgr = BroadcastManager(client, FakeTokens(), path, pasted_key=lambda w: "pasted-key")
    await mgr.complete_connection("W", {"refresh_token": "rt", "access_token": "a", "expires_in": 1})
    w = Credentials.load(path).for_ward("W")
    assert (w.yt_stream_id, w.yt_stream_key) == ("s-pasted", "pasted-key")
    assert getattr(client, "streams_created", 0) == 0


async def test_complete_connection_creates_stream_when_pasted_key_unknown(tmp_path):
    path = tmp_path / "credentials.toml"
    client = FakeClient()
    mgr = BroadcastManager(client, FakeTokens(), path, pasted_key=lambda w: "not-on-this-channel")
    await mgr.complete_connection("W", {"refresh_token": "rt", "access_token": "a", "expires_in": 1})
    assert Credentials.load(path).for_ward("W").yt_stream_key == "ingest-key"


async def test_prepare_never_reuses_another_wards_broadcast_on_a_shared_stream(setup):
    mgr, client, _ = setup
    other = bc("other-ward", status="live", start=NOW - timedelta(hours=1))
    other.description = "Other Ward sacrament meeting.\n\n" + MARKER_LINE
    client.lists["active"] = [other]
    assert (await mgr.prepare("W")).broadcast_id == "new1"
    assert client.completed == []  # recent, so not ours to end either


async def test_prepare_reports_went_live(setup):
    mgr, client, _ = setup
    client.lists["active"] = [bc("live1", status="live", start=NOW - timedelta(minutes=30), actual_start=NOW - timedelta(minutes=20))]
    assert (await mgr.prepare("W")).went_live is True


async def test_prepare_new_or_unstarted_broadcast_has_not_gone_live(setup):
    mgr, client, path = setup
    assert (await mgr.prepare("W")).went_live is False
    # A fresh manager has no _active record, so this exercises the list-and-reuse path.
    fresh = BroadcastManager(FakeClient(), FakeTokens(), path, now=lambda: NOW)
    fresh._client.lists["upcoming"] = [bc("up1", start=NOW - timedelta(minutes=5))]
    p = await fresh.prepare("W")
    assert (p.broadcast_id, p.reused, p.went_live) == ("up1", True, False)


async def test_test_start_stop_start_reopens_on_intro(setup):
    mgr, client, _ = setup
    p = await mgr.prepare("W")
    mgr.note_on_intro(p.broadcast_id)
    # Auto-start stamps actualStartTime while the intro card is still up.
    b = client.lists["upcoming"].pop()
    b.life_cycle_status, b.actual_start = "live", NOW
    client.lists["active"] = [b]
    again = await mgr.prepare("W")
    assert again.broadcast_id == p.broadcast_id and again.went_live is False


async def test_begin_meeting_then_stop_start_resumes_live(setup):
    mgr, client, _ = setup
    p = await mgr.prepare("W")
    mgr.note_on_intro(p.broadcast_id)
    mgr.note_began()
    b = client.lists["upcoming"].pop()
    b.life_cycle_status, b.actual_start = "live", NOW
    client.lists["active"] = [b]
    assert (await mgr.prepare("W")).went_live is True


async def test_no_record_falls_back_to_actual_start(setup):
    _, client, path = setup
    fresh = BroadcastManager(client, FakeTokens(), path, now=lambda: NOW)
    client.lists["active"] = [bc("live1", status="live", start=NOW - timedelta(minutes=5), actual_start=NOW)]
    assert (await fresh.prepare("W")).went_live is True
    client.broadcasts["live1"] = client.lists["active"][0]
    assert (await fresh.prepare("W", broadcast_id="live1")).went_live is True


async def test_prepared_says_whether_it_reused(setup):
    mgr, client, _ = setup
    assert (await mgr.prepare("W")).reused is False
    assert (await mgr.prepare("W")).reused is True


def other_ward(id, **kw):
    b = bc(id, **kw)
    b.description = f"V sacrament meeting.\n\n{MARKER_LINE}"
    return b


async def test_choices_lists_open_broadcasts_but_not_other_wards(setup):
    mgr, client, _ = setup
    client.lists["upcoming"] = [bc("later", start=NOW + timedelta(days=7)), bc("studio", ours=False, start=NOW),
                                other_ward("v1")]
    client.lists["active"] = [bc("now", status="live", start=NOW - timedelta(hours=1))]
    assert [r["id"] for r in await mgr.choices("W")] == ["now", "studio", "later"]


async def test_choices_hides_studios_untimed_stream_now_placeholder(setup):
    mgr, client, _ = setup
    client.lists["upcoming"] = [bc("placeholder", ours=False, start=None), bc("later", start=NOW + timedelta(days=7))]
    client.lists["active"] = [bc("now", status="live", ours=False, start=None)]
    assert [r["id"] for r in await mgr.choices("W")] == ["now", "later"]


async def test_prepare_with_title_creates_new_even_when_one_is_reusable(setup):
    mgr, client, _ = setup
    client.lists["upcoming"] = [bc("old", start=NOW - timedelta(hours=1))]
    p = await mgr.prepare("W", title="  Ward Conference  ")
    assert p.broadcast_id == "new1" and client.created[0][0] == "Ward Conference"
    assert client.deleted_broadcasts == []


async def test_prepare_picked_binds_studio_broadcast_to_ward_stream(setup):
    mgr, client, _ = setup
    client.broadcasts["studio"] = bc("studio", ours=False, stream="other")
    p = await mgr.prepare("W", broadcast_id="studio")
    assert (p.broadcast_id, p.stream_key) == ("studio", "ingest-key")
    assert client.bound == [("studio", "s1")] and client.created == []
    assert await mgr.finish("W") is None and client.completed == ["studio"]


async def test_prepare_picked_already_bound_skips_bind(setup):
    mgr, client, _ = setup
    client.broadcasts["mine"] = bc("mine")
    await mgr.prepare("W", broadcast_id="mine")
    assert client.bound == []


@pytest.mark.parametrize("b,needle", [
    (None, "ended"),
    (bc("x", status="complete"), "ended"),
    (other_ward("x"), "another ward"),
    (bc("x", ours=False, status="live", stream="obs"), "another encoder"),
])
async def test_prepare_picked_rejects_unusable(setup, b, needle):
    mgr, client, _ = setup
    if b:
        client.broadcasts["x"] = b
    with pytest.raises(PrepareError, match=needle):
        await mgr.prepare("W", broadcast_id="x")


async def test_status_pushes_non_autostart_pick_live(setup):
    mgr, client, _ = setup
    b = bc("studio", ours=False)
    b.auto_start = False
    client.broadcasts["studio"] = b
    await mgr.prepare("W", broadcast_id="studio")
    client.fail_on["transition"] = YouTubeError("errorStreamInactive", 403)
    data = await mgr.status("W")
    assert data["manual_start"] and data["go_live_error"] is None
    del client.fail_on["transition"]
    mgr._status_cache.clear()
    await mgr.status("W")
    assert client.transitions == [("studio", "live")]
    mgr._status_cache.clear()
    await mgr.status("W")
    assert client.transitions == [("studio", "live")]


async def test_monitor_stream_pick_goes_live_through_testing(setup):
    mgr, client, _ = setup
    b = bc("studio", ours=False)
    b.auto_start, b.monitor_stream = False, True
    client.broadcasts["studio"] = b
    await mgr.prepare("W", broadcast_id="studio")
    await mgr.status("W")
    assert client.transitions == [("studio", "testing")]
    b.life_cycle_status = "testStarting"
    await mgr.go_live_now("W")
    assert client.transitions == [("studio", "testing")]
    b.life_cycle_status = "testing"
    data = await mgr.go_live_now("W")
    assert client.transitions == [("studio", "testing"), ("studio", "live")]
    assert data["manual_start"]


async def test_go_live_surfaces_youtube_refusal(setup):
    mgr, client, _ = setup
    b = bc("studio", ours=False)
    b.auto_start = False
    client.broadcasts["studio"] = b
    await mgr.prepare("W", broadcast_id="studio")
    client.fail_on["transition"] = YouTubeError("invalidTransition", 403)
    data = await mgr.go_live_now("W")
    assert "invalidTransition" in data["go_live_error"]


class ManualSleep:
    """Lets a test decide when the 10-minute grace period is over."""
    def __init__(self): self.gate = asyncio.Event()
    async def __call__(self, _s): await self.gate.wait()


@pytest.fixture
def delayed(setup):
    _, client, path = setup
    sleep = ManualSleep()
    mgr = BroadcastManager(client, FakeTokens(), path, now=lambda: NOW, today=lambda: date(2026, 10, 11),
                           finish_delay_s=600, sleep=sleep)
    return mgr, client, sleep


async def test_stop_keeps_broadcast_open_then_ends_it(delayed):
    mgr, client, sleep = delayed
    await mgr.prepare("W")
    assert await mgr.finish("W") is None
    await asyncio.sleep(0)
    assert client.completed == []
    client.lists["upcoming"][0].life_cycle_status = "live"
    assert (await mgr.choices("W"))[0]["ending_at"] == (NOW + timedelta(seconds=600)).isoformat()
    sleep.gate.set()
    for _ in range(3):
        await asyncio.sleep(0)
    assert client.completed == ["new1"]


async def test_picking_the_stopped_broadcast_resumes_it(delayed):
    mgr, client, sleep = delayed
    await mgr.prepare("W")
    await mgr.finish("W")
    client.broadcasts["new1"] = bc("new1", status="live")
    p = await mgr.prepare("W", broadcast_id="new1")
    sleep.gate.set()
    for _ in range(3):
        await asyncio.sleep(0)
    assert p.broadcast_id == "new1" and client.completed == []


async def test_plain_restart_resumes_the_stopped_broadcast(delayed):
    mgr, client, _ = delayed
    await mgr.prepare("W")
    await mgr.finish("W")
    client.broadcasts["new1"] = bc("new1", status="live")
    assert (await mgr.prepare("W")).broadcast_id == "new1"
    assert client.completed == [] and len(client.created) == 1


@pytest.mark.parametrize("kw", [{"title": "Something else"}, {"broadcast_id": "other"}])
async def test_starting_something_else_ends_the_stopped_broadcast_first(delayed, kw):
    mgr, client, _ = delayed
    await mgr.prepare("W")
    await mgr.finish("W")
    client.broadcasts["other"] = bc("other")
    await mgr.prepare("W", **kw)
    assert client.completed == ["new1"]


async def test_disconnect_ends_the_stopped_broadcast_before_revoking(delayed):
    mgr, client, _ = delayed
    await mgr.prepare("W")
    await mgr.finish("W")
    await mgr.disconnect("W")
    assert client.completed == ["new1"]


async def test_sweep_ends_ours_left_live_after_a_restart(setup):
    mgr, client, _ = setup
    client.lists["active"] = [bc("orphan", status="live"), bc("obs", status="live", ours=False)]
    await mgr.sweep()
    assert client.completed == ["orphan"]


async def test_sweep_leaves_the_running_broadcast_alone(setup):
    mgr, client, _ = setup
    await mgr.prepare("W")
    client.lists["active"] = [bc("new1", status="live")]
    await mgr.sweep()
    assert client.completed == []
