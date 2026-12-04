"""Conflicts reach the Conflicts list, and a person's decision is carried out (#75).

Nothing called ``Database.add_conflict``. The live path only marked the entry,
and at startup an ask_user conflict was dropped because it had no id. So the
Conflicts page, ``conflicts`` and ``get_conflicts`` were always empty. The
``resolve_conflict`` handler only completed a waiting future, and nothing ever
waited, so a resolution was dropped with a warning.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from cloud_drive_sync.config import Config, SyncConfig, SyncPair
from cloud_drive_sync.db.database import Database
from cloud_drive_sync.db.models import FileState
from cloud_drive_sync.drive.mock_client import MockChangePoller, MockDriveClient, MockFileOperations
from cloud_drive_sync.ipc.handlers import RequestHandler
from cloud_drive_sync.sync.engine import SyncEngine
from tests.live_harness import QUIET, Live, _conflict_copies, _read, _until

pytestmark = pytest.mark.integration


async def _ask_user_conflict(live: Live):
    """Both sides of seed.txt edited during a pause, on an ask_user pair."""
    engine = live.engine
    assert engine is not None
    engine._pairs["pair_0"].pair.conflict_strategy = "ask_user"
    await engine.pause_pair("pair_0")
    (live.local / "seed.txt").write_text("local edit")
    await asyncio.sleep(1.0)
    (live.remote / "seed.txt").write_text("remote edit")
    await engine.resume_pair("pair_0")

    async def recorded():
        return [c for c in await live.db.get_unresolved_conflicts() if c.path == "seed.txt"]

    end = asyncio.get_running_loop().time() + 15
    while not await recorded():
        assert asyncio.get_running_loop().time() < end, "the conflict was never recorded"
        await asyncio.sleep(0.2)
    [record] = await recorded()
    return engine, record


async def test_a_live_ask_user_conflict_is_recorded_and_both_sides_kept(running: Live):
    _, record = await _ask_user_conflict(running)

    assert record.id is not None and record.pair_id == "pair_0"
    await asyncio.sleep(QUIET)
    assert _read(running.local / "seed.txt") == "local edit"
    assert _read(running.remote / "seed.txt") == "remote edit"
    entry = await running.db.get_sync_entry("seed.txt", "pair_0")
    assert entry.state == FileState.CONFLICT
    assert len([c for c in await running.db.get_unresolved_conflicts() if c.path == "seed.txt"]) == 1


async def test_keep_local_uploads_the_local_copy(running: Live):
    engine, record = await _ask_user_conflict(running)

    result = await engine.resolve_conflict(record.id, "keep_local")

    assert result["status"] == "resolved", result
    assert _read(running.remote / "seed.txt") == "local edit"
    assert await running.db.get_unresolved_conflicts() == []
    entry = await running.db.get_sync_entry("seed.txt", "pair_0")
    assert entry.state == FileState.SYNCED
    # And the file syncs normally afterwards.
    await asyncio.sleep(6)  # past the hold on the path
    (running.local / "seed.txt").write_text("after the decision")
    await _until(lambda: _read(running.remote / "seed.txt") == "after the decision",
                 "an edit after the decision was not uploaded")


async def test_keep_remote_downloads_the_remote_copy(running: Live):
    engine, record = await _ask_user_conflict(running)

    result = await engine.resolve_conflict(record.id, "keep_remote")

    assert result["status"] == "resolved", result
    assert _read(running.local / "seed.txt") == "remote edit"
    assert _conflict_copies(running.local, "seed") == {}
    assert await running.db.get_unresolved_conflicts() == []


async def test_keep_both_keeps_a_local_copy_and_downloads_the_remote(running: Live):
    engine, record = await _ask_user_conflict(running)

    result = await engine.resolve_conflict(record.id, "keep_both")

    assert result["status"] == "resolved", result
    assert _read(running.local / "seed.txt") == "remote edit"
    assert "local edit" in _conflict_copies(running.local, "seed").values()
    assert _read(running.remote / "seed.txt") == "remote edit"


async def test_an_unknown_conflict_is_not_found(running: Live):
    assert (await running.engine.resolve_conflict(99999, "keep_local"))["status"] == "not_found"


async def test_an_unknown_resolution_is_refused(running: Live):
    with pytest.raises(ValueError):
        await running.engine.resolve_conflict(1, "delete_everything")


async def test_a_first_sync_conflict_is_recorded_not_dropped(tmp_path: Path):
    """At startup, ask_user conflicts were handed to resolve(), which returned
    None for them, so they were silently dropped."""
    local, remote = tmp_path / "local", tmp_path / "remote"
    local.mkdir()
    remote.mkdir()
    (local / "both.txt").write_text("local version")
    (remote / "both.txt").write_text("remote version")

    config = Config()
    config.sync = SyncConfig(
        poll_interval=1, conflict_strategy="ask_user", debounce_delay=0.2,
        pairs=[SyncPair(local_path=str(local), remote_folder_id="root", enabled=True)],
    )
    db = Database(tmp_path / "state.db")
    await db.open()
    client = MockDriveClient(remote)
    engine = SyncEngine(config, db, client, file_ops=MockFileOperations(client), change_poller=MockChangePoller(client))
    await engine.start()
    try:
        await _until(lambda: "pair_0" in engine._pairs and engine._pairs["pair_0"].continuous_started,
                     "the initial sync never finished")
        await asyncio.sleep(0.5)
        conflicts = await db.get_unresolved_conflicts()
        assert [c.path for c in conflicts] == ["both.txt"]
        assert _read(local / "both.txt") == "local version"
        assert _read(remote / "both.txt") == "remote version"
        entry = await db.get_sync_entry("both.txt", "pair_0")
        assert entry is not None and entry.state == FileState.CONFLICT, (
            "without an entry the next local edit would upload a second remote file"
        )
    finally:
        await engine.stop()
        await db.close()


async def test_the_ipc_handler_carries_the_resolution_out():
    engine = AsyncMock()
    engine.resolve_conflict.return_value = {"status": "resolved", "conflict_id": 7, "resolution": "keep_local"}
    handler = RequestHandler(engine=engine, config=Config())

    result = await handler._resolve_conflict({"conflict_id": "7", "resolution": "keep_local"})

    engine.resolve_conflict.assert_awaited_once_with(7, "keep_local")
    assert result["status"] == "resolved"


async def test_a_resolution_that_did_not_happen_is_an_error_not_a_success():
    """The CLI printed "resolved" whatever came back."""
    engine = AsyncMock()
    engine.resolve_conflict.return_value = {"status": "failed", "conflict_id": 7, "detail": "the local copy no longer exists"}
    handler = RequestHandler(engine=engine, config=Config())

    with pytest.raises(RuntimeError, match="the local copy no longer exists"):
        await handler._resolve_conflict({"conflict_id": 7, "resolution": "keep_local"})
