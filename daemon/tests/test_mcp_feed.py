"""New-file notifications over MCP.

The feed itself is SDK-free and tested directly. The end-to-end test uses a real
client against a real server, because "the notification arrives" is a protocol-level
claim that a unit test of the publisher cannot make.
"""

from __future__ import annotations

import asyncio

import pytest

from cloud_drive_sync.events import EventBus
from cloud_drive_sync.mcp.feed import MAX_PATHS_PER_BUCKET, RECENT_FILES_URI, SyncFeed


def _complete(**over):
    params = {
        "pair_id": "pair_0",
        "uploaded": 0,
        "downloaded": 0,
        "mkdirs": 0,
        "deleted": 0,
        "errors": 0,
        "files": {"uploaded": [], "downloaded": [], "deleted": [], "conflicted": []},
    }
    params.update(over)
    return params


async def test_a_pass_that_moved_files_becomes_one_batch():
    feed = SyncFeed()
    await feed("sync_complete", _complete(
        uploaded=2, downloaded=1,
        files={"uploaded": ["a.txt", "b.txt"], "downloaded": ["c.txt"]},
    ))
    out = feed.since(0)
    assert out["latest_seq"] == 1
    (batch,) = out["batches"]
    assert batch["files"] == {"uploaded": ["a.txt", "b.txt"], "downloaded": ["c.txt"]}
    assert batch["more"] == {}


@pytest.mark.parametrize("event,params", [
    ("sync_complete", _complete()),                                  # nothing happened
    ("sync_complete", _complete(deleted=3, errors=1)),               # nothing *arrived*
    ("status_changed", _complete(uploaded=1)),                       # wrong event
])
async def test_things_that_are_not_a_new_file_make_no_batch(event, params):
    feed = SyncFeed()
    await feed(event, params)
    assert feed.since(0)["batches"] == []


async def test_a_huge_pass_is_capped_and_says_how_many_more():
    feed = SyncFeed()
    paths = [f"f{i}" for i in range(50)]
    await feed("sync_complete", _complete(uploaded=5000, files={"uploaded": paths}))
    (batch,) = feed.since(0)["batches"]
    assert len(batch["files"]["uploaded"]) == MAX_PATHS_PER_BUCKET
    # counted against the true total, not the engine's own truncated sample
    assert batch["more"]["uploaded"] == 5000 - MAX_PATHS_PER_BUCKET


async def test_since_returns_only_newer_batches_and_filters_by_pair():
    feed = SyncFeed()
    for pair in ("pair_0", "pair_1", "pair_0"):
        await feed("sync_complete", _complete(pair_id=pair, uploaded=1, files={"uploaded": ["x"]}))
    assert [b["seq"] for b in feed.since(1)["batches"]] == [2, 3]
    assert [b["seq"] for b in feed.since(0, pair_id="pair_0")["batches"]] == [1, 3]


async def test_dropped_is_reported_when_unseen_batches_aged_out():
    feed = SyncFeed(max_batches=2)
    for _ in range(5):
        await feed("sync_complete", _complete(uploaded=1, files={"uploaded": ["x"]}))
    assert feed.since(0)["dropped"] is True
    assert feed.since(3)["dropped"] is False  # saw everything still held
    assert feed.since(5)["dropped"] is False  # fully caught up


async def test_a_raising_listener_cannot_break_the_feed_or_other_listeners():
    feed = SyncFeed()
    seen = []

    def bad(_b):
        raise RuntimeError("boom")

    feed.subscribe(bad)
    feed.subscribe(seen.append)
    await feed("sync_complete", _complete(uploaded=1, files={"uploaded": ["x"]}))
    assert len(seen) == 1


async def test_malformed_params_never_raise():
    feed = SyncFeed()
    await feed("sync_complete", {"uploaded": "many", "files": None})
    await feed("sync_complete", {})


async def test_it_works_as_an_event_bus_subscriber():
    bus, feed = EventBus(), SyncFeed()
    bus.subscribe(feed)
    await bus.emit("sync_complete", _complete(uploaded=1, files={"uploaded": ["x"]}))
    assert feed.latest_seq == 1


async def test_unsubscribe_stops_delivery():
    feed = SyncFeed()
    seen = []
    off = feed.subscribe(seen.append)
    off()
    off()  # idempotent
    await feed("sync_complete", _complete(uploaded=1, files={"uploaded": ["x"]}))
    assert seen == []


# ── End to end ──────────────────────────────────────────────────────

mcp = pytest.importorskip("mcp", reason="mcp extra not installed")
pytest.importorskip("uvicorn", reason="mcp extra not installed")

from mcp.client import Client  # noqa: E402

from cloud_drive_sync.mcp.server import McpServer  # noqa: E402
from tests.test_mcp_server import FakeHandler  # noqa: E402

PORT = 18390


async def _server(feed, port):
    server = McpServer(FakeHandler(), host="127.0.0.1", port=port, feed=feed)
    await server.start()
    for _ in range(50):
        await asyncio.sleep(0.1)
        if getattr(server._uvicorn, "started", False):
            break
    return server


async def test_a_subscribed_client_is_told_when_a_file_is_synced():
    feed = SyncFeed()
    server = await _server(feed, PORT)
    try:
        async with (
            Client(f"http://127.0.0.1:{PORT}/mcp") as client,
            client.listen(resource_subscriptions=[RECENT_FILES_URI]) as sub,
        ):
            await feed("sync_complete", _complete(uploaded=1, files={"uploaded": ["new.txt"]}))
            event = await asyncio.wait_for(sub.__anext__(), timeout=5)
        assert getattr(event, "uri", None) == RECENT_FILES_URI
    finally:
        await server.stop()


async def test_the_resource_returns_the_batches_behind_the_notification():
    feed = SyncFeed()
    await feed("sync_complete", _complete(uploaded=1, files={"uploaded": ["new.txt"]}))
    server = await _server(feed, PORT + 1)
    try:
        async with Client(f"http://127.0.0.1:{PORT + 1}/mcp") as client:
            result = await client.read_resource(RECENT_FILES_URI)
        assert "new.txt" in result.contents[0].text
    finally:
        await server.stop()


async def test_stop_returns_promptly_with_a_listener_connected():
    feed = SyncFeed()
    server = await _server(feed, PORT + 2)
    async with (
        Client(f"http://127.0.0.1:{PORT + 2}/mcp") as client,
        client.listen(resource_subscriptions=[RECENT_FILES_URI]),
    ):
        await asyncio.wait_for(server.stop(), timeout=15)


async def test_no_feed_means_no_resources_and_no_change_for_existing_clients():
    server = await _server(None, PORT + 3)
    try:
        async with Client(f"http://127.0.0.1:{PORT + 3}/mcp") as client:
            tools = await client.list_tools()
        assert tools.tools
    finally:
        await server.stop()
