"""A refused deletion batch is kept, and an approval carries it out (#68, #70).

#68: when the delete fail-safe refused a batch, the batch was dropped:
- local: the watcher events had been consumed;
- remote: the change token had already moved past the changes;
- at startup: _initial_sync returned before it saved the change token and
  started the loops, so the pair never synced again until a restart.
Approving then did nothing. And the bypass an approval sets was used up by the
next batch of any kind, a single upload say, so the deletions, once re-planned,
were blocked again.

#70: MCP withholds resolve_pending_deletions so a person decides, but
set_delete_failsafe_limit with 0, then resume_sync, reached the same end.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

import pytest

from cloud_drive_sync.config import Config, SyncConfig, SyncPair
from cloud_drive_sync.db.database import Database
from cloud_drive_sync.drive.mock_client import MockChangePoller, MockDriveClient, MockFileOperations
from cloud_drive_sync.local.watcher import DirectoryWatcher
from cloud_drive_sync.mcp import catalog
from cloud_drive_sync.sync.engine import SyncEngine
from cloud_drive_sync.sync.planner import ActionType, SyncAction
from tests.live_harness import QUIET, Live, _read, _until

pytestmark = pytest.mark.integration

SEEDS = ("seed.txt", "folder/inner.txt", "folder/sub/deep.txt")


async def _approve(engine: SyncEngine, db: Database) -> None:
    """What the resolve handler does on approve."""
    await db.clear_pending_deletions("pair_0")
    await engine.approve_pending_deletions("pair_0")


async def _blocked(db: Database) -> list[dict]:
    return await db.get_pending_deletions("pair_0")


async def test_an_approved_local_deletion_batch_is_carried_out(running: Live):
    engine = running.engine
    ps = engine._pairs["pair_0"]
    ps.pair.max_deletions_per_sync = 1
    ps.pair.deletion_window_seconds = 0

    for rel in SEEDS:
        (running.local / rel).unlink()
    end = asyncio.get_running_loop().time() + 15
    while not await _blocked(running.db):
        assert asyncio.get_running_loop().time() < end, "the batch was never refused"
        await asyncio.sleep(0.2)
    await asyncio.sleep(QUIET)
    assert running.remote_deletes == [], "the fail-safe let the batch through"
    assert ps.paused

    await _approve(engine, running.db)

    await _until(lambda: len(running.remote_deletes) == 3,
                 f"the approved deletions were never carried out ({running.remote_deletes})")


def _report_each_change_once(engine: SyncEngine) -> None:
    """Make the mock's change feed behave like Drive's: each change once.

    The mock re-reports a file that disappeared from its folder on every poll,
    which re-planned a refused batch on its own and hid the bug.
    """
    poller = engine._pairs["pair_0"].poller or engine._poller
    real = poller.poll_changes
    seen: set[tuple[str, bool, str | None]] = set()

    async def once(token):
        changes, new_token = await real(token)
        fresh = []
        for c in changes:
            key = (c.file_id, c.removed or c.trashed, c.md5)
            if key not in seen:
                seen.add(key)
                fresh.append(c)
        return fresh, new_token

    poller.poll_changes = once  # type: ignore[method-assign]


async def test_an_approved_remote_deletion_batch_is_carried_out(running: Live):
    engine = running.engine
    ps = engine._pairs["pair_0"]
    ps.pair.max_deletions_per_sync = 1
    ps.pair.deletion_window_seconds = 0
    _report_each_change_once(engine)

    for name in ("seed.txt", "inner.txt", "deep.txt"):
        (running.remote / name).unlink()
    end = asyncio.get_running_loop().time() + 15
    while not await _blocked(running.db):
        assert asyncio.get_running_loop().time() < end, "the remote batch was never refused"
        await asyncio.sleep(0.2)
    await asyncio.sleep(QUIET)
    assert all((running.local / rel).exists() for rel in SEEDS), "the fail-safe let the batch through"

    await _approve(engine, running.db)

    await _until(lambda: not any((running.local / rel).exists() for rel in SEEDS),
                 "the approved remote deletions were never carried out locally")


async def test_an_approval_is_not_used_up_by_a_batch_without_deletions(running: Live):
    engine = running.engine
    ps = engine._pairs["pair_0"]
    ps.pair.max_deletions_per_sync = 1
    engine._delete_overrides.add("pair_0")

    upload = [SyncAction(ActionType.UPLOAD, "x.txt")]
    deletes = [SyncAction(ActionType.DELETE_REMOTE, f"d{i}.txt") for i in range(5)]

    assert await engine._deletions_allowed(ps, upload)
    assert "pair_0" in engine._delete_overrides, "an upload used up the approval"
    assert await engine._deletions_allowed(ps, deletes), "the approved deletions were blocked"
    assert "pair_0" not in engine._delete_overrides
    assert not await engine._deletions_allowed(ps, deletes), "the approval was not one-shot"


@pytest.fixture
async def two_starts(tmp_path: Path):
    """A pair synced once, then started again after local deletions."""
    local, remote = tmp_path / "local", tmp_path / "remote"
    local.mkdir()
    remote.mkdir()
    for i in range(3):
        (local / f"f{i}.txt").write_text(f"file {i}")
    (local / "stays.txt").write_text("stays")
    config = Config()
    config.sync = SyncConfig(
        poll_interval=1, conflict_strategy="keep_both", debounce_delay=0.2,
        pairs=[SyncPair(local_path=str(local), remote_folder_id="root", enabled=True)],
    )
    db = Database(tmp_path / "state.db")
    await db.open()
    client = MockDriveClient(remote)
    ops = MockFileOperations(client)
    poller = MockChangePoller(client)
    first = SyncEngine(config, db, client, file_ops=ops, change_poller=poller)
    await first.start()
    await _until(lambda: all((remote / f"f{i}.txt").exists() for i in range(3)), "the first sync never ran")
    await asyncio.sleep(0.5)
    await first.stop()
    engines: list[SyncEngine] = []

    async def start_again() -> SyncEngine:
        e = SyncEngine(config, db, client, file_ops=ops, change_poller=poller)
        engines.append(e)
        await e.start()
        return e

    yield {"local": local, "remote": remote, "config": config, "db": db, "start": start_again}
    for e in engines:
        await e.stop()
    await db.close()


async def test_a_refused_startup_sync_still_starts_the_pair_and_an_approval_runs_it(two_starts):
    for i in range(3):
        (two_starts["local"] / f"f{i}.txt").unlink()
    two_starts["config"].sync.pairs[0].max_deletions_per_sync = 1
    two_starts["config"].sync.pairs[0].deletion_window_seconds = 0

    engine = await two_starts["start"]()
    db = two_starts["db"]
    end = asyncio.get_running_loop().time() + 15
    while not await db.get_pending_deletions("pair_0"):
        assert asyncio.get_running_loop().time() < end, "the startup batch was never refused"
        await asyncio.sleep(0.2)
    ps = engine._pairs["pair_0"]
    await _until(lambda: ps.continuous_started, "a refused startup sync left the pair with no loops")
    assert all((two_starts["remote"] / f"f{i}.txt").exists() for i in range(3))

    await db.clear_pending_deletions("pair_0")
    await engine.approve_pending_deletions("pair_0")

    await _until(lambda: not any((two_starts["remote"] / f"f{i}.txt").exists() for i in range(3)),
                 "the approved startup deletions were never carried out")
    assert _read(two_starts["remote"] / "stays.txt") == "stays"


async def test_a_pair_that_starts_halted_syncs_after_resume_activity(two_starts):
    two_starts["config"].sync.stopped = True

    engine = await two_starts["start"]()
    ps = await _wait_for_pair(engine)
    await _until(lambda: ps.continuous_started, "a halted startup left the pair with no loops")

    await engine.emergency_resume()
    await asyncio.sleep(1.0)
    (two_starts["local"] / "after.txt").write_text("after the stop")

    await _until(lambda: _read(two_starts["remote"] / "after.txt") == "after the stop",
                 "after resume-activity the pair never synced again")


async def _wait_for_pair(engine: SyncEngine):
    await _until(lambda: "pair_0" in engine._pairs, "the pair never started")
    return engine._pairs["pair_0"]


async def test_starting_a_running_watcher_again_does_not_add_an_observer(tmp_path: Path):
    watcher = DirectoryWatcher(tmp_path, debounce_delay=0.1)
    await watcher.start()
    try:
        first = watcher._observer
        await watcher.start()
        assert watcher._observer is first, "a second observer was started"
    finally:
        await watcher.stop()


# ── #70: MCP can make delete protection stricter, never looser ──────


@dataclass
class _Resp:
    result: object = None
    error: object = None


class _Handler:
    def __init__(self, config: Config, pending: list | None = None):
        self._config = config
        self._engine = None
        self.calls: list[tuple[str, dict]] = []
        pending = pending or []

        class _Db:
            async def get_pending_deletions(self, pair_id=None):
                return [p for p in pending if pair_id is None or p["pair_id"] == pair_id]

        self._db = _Db()

    def _pair_by_id(self, pair_id):
        return self._config.sync.pairs[int(str(pair_id).removeprefix("pair_"))]

    @staticmethod
    def _engine_pair_id(pair_id):
        text = str(pair_id)
        return text if text.startswith("pair_") else f"pair_{int(text)}"

    async def handle(self, request):
        self.calls.append((request.method, request.params))
        return _Resp(result={"status": "ok"})


def _config(global_limit=100, pair_limit=None) -> Config:
    cfg = Config()
    cfg.sync.max_deletions_per_sync = global_limit
    cfg.sync.pairs = [SyncPair(local_path="/tmp/claude-test-unused", max_deletions_per_sync=pair_limit)]
    return cfg


async def _call(handler, name, args):
    return await catalog.dispatch(handler, name, args, allow_writes=True)


@pytest.mark.parametrize("value", [0, 101])
async def test_mcp_cannot_turn_off_or_raise_the_global_limit(value):
    handler = _Handler(_config(global_limit=100))
    with pytest.raises(RuntimeError, match="only be made stricter"):
        await _call(handler, "set_delete_failsafe_limit", {"max_deletions_per_sync": value})
    assert handler.calls == []


async def test_mcp_can_lower_the_limit():
    handler = _Handler(_config(global_limit=100))
    await _call(handler, "set_delete_failsafe_limit", {"max_deletions_per_sync": 10})
    assert handler.calls == [("set_max_deletions", {"max_deletions_per_sync": 10})]


async def test_a_pair_override_is_the_limit_mcp_compares_with():
    handler = _Handler(_config(global_limit=100, pair_limit=5))
    with pytest.raises(RuntimeError):
        await _call(handler, "set_delete_failsafe_limit", {"max_deletions_per_sync": 50, "pair_id": "0"})
    await _call(handler, "set_delete_failsafe_limit", {"max_deletions_per_sync": 3, "pair_id": "0"})
    assert handler.calls[-1][1]["max_deletions_per_sync"] == 3


async def test_mcp_cannot_set_the_window_through_the_limit_tool():
    handler = _Handler(_config())
    with pytest.raises(RuntimeError, match="only max_deletions_per_sync"):
        await _call(handler, "set_delete_failsafe_limit", {"max_deletions_per_sync": 5, "deletion_window_seconds": 0})


async def test_mcp_cannot_resume_a_pair_with_a_refused_deletion_batch():
    handler = _Handler(_config(), pending=[{"pair_id": "pair_0", "count": 500}])
    with pytest.raises(RuntimeError, match="waiting for a person"):
        await _call(handler, "resume_sync", {})
    with pytest.raises(RuntimeError, match="waiting for a person"):
        await _call(handler, "resume_sync", {"pair_id": "0"})
    assert handler.calls == []


async def test_mcp_can_resume_when_nothing_is_waiting():
    handler = _Handler(_config())
    await _call(handler, "resume_sync", {})
    assert handler.calls == [("resume_sync", {})]
