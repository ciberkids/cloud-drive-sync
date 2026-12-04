"""Shared test fixtures."""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

import pytest

from cloud_drive_sync.config import Config, SyncConfig, SyncPair
from cloud_drive_sync.db.database import Database
from cloud_drive_sync.drive.mock_client import MockChangePoller, MockDriveClient, MockFileOperations
from cloud_drive_sync.sync.engine import SyncEngine
from tests.live_harness import Live, _until


@pytest.fixture(autouse=True)
def _never_write_the_real_config(tmp_path_factory, monkeypatch):
    """Point Config's default location at a temp file for every test.

    ``Config.save()`` with no path writes the user's real config.toml. Any test
    that built ``Config()`` and reached a saving code path (emergency stop,
    pair edits) replaced the developer's own config with its fixture, including
    a pair that syncs a pytest temp folder to the Drive root.
    """
    isolated = tmp_path_factory.mktemp("config") / "config.toml"
    monkeypatch.setattr("cloud_drive_sync.config.config_path", lambda: isolated)


@pytest.fixture
def short_tmp(tmp_path: Path):
    """Provide a short temp directory suitable for Unix sockets.

    macOS has a 104-char limit for Unix socket paths.  pytest's default
    ``tmp_path`` lives under ``/var/folders/…`` and can easily exceed that,
    so on macOS we create a directory under ``/tmp`` instead.
    """
    if sys.platform == "darwin":
        with tempfile.TemporaryDirectory(prefix="cds", dir="/tmp") as d:
            yield Path(d)
    else:
        yield tmp_path


# ── Live-path fixtures (see tests/live_harness.py) ──────────────────

@pytest.fixture
def dirs(tmp_path: Path):
    local, remote = tmp_path / "local", tmp_path / "remote"
    local.mkdir()
    remote.mkdir()
    return local, remote


@pytest.fixture
async def running(tmp_path: Path, dirs):
    """An engine whose initial sync has finished and whose watcher is live.

    ``uploads`` and ``remote_deletes`` record only what the engine did after it
    settled, so a test can tell a rename (no upload, same id) from a re-upload.
    """
    local, remote = dirs
    (local / "seed.txt").write_text("seed")
    (local / "folder" / "sub").mkdir(parents=True)
    (local / "folder" / "inner.txt").write_text("inner")
    (local / "folder" / "sub" / "deep.txt").write_text("deep")

    config = Config()
    config.sync = SyncConfig(
        poll_interval=1,
        conflict_strategy="keep_both",
        max_concurrent_transfers=2,
        debounce_delay=0.2,
        pairs=[SyncPair(local_path=str(local), remote_folder_id="root", enabled=True)],
    )
    db = Database(tmp_path / "live.db")
    await db.open()
    client = MockDriveClient(remote)
    ops = MockFileOperations(client)
    live = Live(local, remote, client, db, ops=ops)

    real_upload, real_delete = ops.upload_file, ops.delete_remote

    async def counting_upload(local_path: Path, *args, **kwargs):
        live.uploads.append(Path(local_path).name)
        return await real_upload(local_path, *args, **kwargs)

    async def counting_delete(remote_id: str, *args, **kwargs):
        live.remote_deletes.append(remote_id)
        return await real_delete(remote_id, *args, **kwargs)

    ops.upload_file = counting_upload  # type: ignore[method-assign]
    ops.delete_remote = counting_delete  # type: ignore[method-assign]

    engine = SyncEngine(config, db, client, file_ops=ops, change_poller=MockChangePoller(client))
    live.engine = engine
    await engine.start()
    try:
        await _until(
            lambda: {"seed.txt", "inner.txt", "deep.txt"} <= set(live.live_files()),
            "the initial sync never uploaded the seed files",
        )
        # The watcher starts after the initial sync; give it a moment to be armed.
        await asyncio.sleep(1.0)
        live.uploads.clear()
        live.remote_deletes.clear()
        yield live
    finally:
        await engine.stop()
        await db.close()
