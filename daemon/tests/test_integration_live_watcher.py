"""Live-path tests: a local change made while the engine runs must reach the remote.

The initial-sync tests in ``test_integration.py`` cover files that exist before the
engine starts. These cover what the watcher feeds: a change made *after* the first
sync settled, through ``DirectoryWatcher`` → ``_local_change_loop`` → planner →
executor → the mock remote. Each test asserts on the remote directory, polling to a
deadline instead of sleeping a fixed time.
"""

from __future__ import annotations

import asyncio
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from cloud_drive_sync.config import Config, SyncConfig, SyncPair
from cloud_drive_sync.db.database import Database
from cloud_drive_sync.drive.mock_client import MockChangePoller, MockDriveClient, MockFileOperations
from cloud_drive_sync.sync.engine import SyncEngine

pytestmark = pytest.mark.integration

DEADLINE = 15.0  # generous: Windows runners are slow, and the watcher, debounce and poll add up
QUIET = 3.0  # how long "nothing more happens" has to hold


@pytest.fixture
def dirs(tmp_path: Path):
    local, remote = tmp_path / "local", tmp_path / "remote"
    local.mkdir()
    remote.mkdir()
    return local, remote


@dataclass
class Live:
    local: Path
    remote: Path
    client: MockDriveClient
    db: Database
    engine: SyncEngine | None = None
    ops: MockFileOperations | None = None
    uploads: list[str] = field(default_factory=list)
    remote_deletes: list[str] = field(default_factory=list)

    def live_files(self) -> dict[str, dict]:
        """Non-trashed mock entries by name (the mock is flat: names are unique here)."""
        return {m["name"]: m for m in self.client._files.values() if not m.get("trashed")}

    def id_of(self, name: str) -> str | None:
        meta = self.live_files().get(name)
        return meta["id"] if meta else None

    async def stored(self) -> dict[str, str | None]:
        return {e.path: e.remote_id for e in await self.db.get_all_entries("pair_0")}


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


async def _until(condition: Callable[[], bool], message: str, deadline: float = DEADLINE) -> None:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if condition():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(message)


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


async def test_a_file_created_while_running_is_uploaded(running: Live):
    (running.local / "new.txt").write_text("created live")
    await _until(lambda: _read(running.remote / "new.txt") == "created live", "new.txt never reached the remote")


async def test_an_edit_is_uploaded_once_and_then_stays_quiet(running: Live):
    """One edit, one upload. More would mean the engine's own hashing feeds the watcher."""
    (running.local / "seed.txt").write_text("edited live")
    await _until(lambda: _read(running.remote / "seed.txt") == "edited live", "the edit never reached the remote")
    await asyncio.sleep(QUIET)
    assert running.uploads.count("seed.txt") == 1, f"expected one upload of seed.txt, got {running.uploads}"


async def test_an_edit_in_a_subfolder_updates_the_tracked_file(running: Live):
    """Watcher paths must match stored ones. On Windows they used to carry a
    backslash, so a nested edit looked like a new file and was uploaded beside it."""
    before = running.id_of("deep.txt")
    (running.local / "folder" / "sub" / "deep.txt").write_text("deeper")
    await _until(lambda: _read(running.remote / "deep.txt") == "deeper", "the nested edit never reached the remote")
    await asyncio.sleep(QUIET)
    assert running.id_of("deep.txt") == before
    names = [m["name"] for m in running.client._files.values() if not m.get("trashed")]
    assert names.count("deep.txt") == 1, names
    assert "folder/sub/deep.txt" in await running.stored()


async def test_a_deleted_file_stays_deleted(running: Live):
    (running.local / "seed.txt").unlink()
    await _until(lambda: "seed.txt" not in running.live_files(), "the deletion never reached the remote")
    await asyncio.sleep(QUIET)
    assert not (running.local / "seed.txt").exists(), "the deleted file came back"


async def test_a_new_remote_file_at_a_deleted_path_is_still_downloaded(running: Live):
    (running.local / "seed.txt").unlink()
    await _until(lambda: "seed.txt" not in running.live_files(), "the deletion never reached the remote")
    await asyncio.sleep(1.5)
    (running.remote / "seed.txt").write_text("a different file")
    await _until(lambda: _read(running.local / "seed.txt") == "a different file", "the new remote file was ignored")


async def test_a_renamed_file_is_moved_not_reuploaded(running: Live):
    before = running.id_of("seed.txt")
    (running.local / "seed.txt").rename(running.local / "renamed.txt")
    await _until(lambda: running.id_of("renamed.txt") is not None, "renamed.txt never reached the remote")
    await asyncio.sleep(QUIET)
    assert running.id_of("renamed.txt") == before, "the rename was a delete plus a new upload"
    assert "seed.txt" not in running.live_files(), "the old name stayed on the remote"
    assert running.uploads == [] and running.remote_deletes == [], (running.uploads, running.remote_deletes)
    assert (running.local / "renamed.txt").read_text() == "seed"


async def test_a_case_only_rename_is_moved(running: Live):
    before = running.id_of("seed.txt")
    (running.local / "seed.txt").rename(running.local / "Seed.txt")
    await _until(lambda: running.id_of("Seed.txt") is not None, "Seed.txt never reached the remote")
    await asyncio.sleep(QUIET)
    assert running.id_of("Seed.txt") == before
    assert "seed.txt" not in running.live_files()
    assert (running.local / "Seed.txt").read_text() == "seed"


async def test_renaming_over_a_tracked_file_replaces_it(running: Live):
    """`mv other.txt seed.txt`: seed.txt keeps its remote id with the new content,
    other.txt leaves the remote, and no second seed.txt appears."""
    (running.local / "other.txt").write_text("other")
    await _until(lambda: running.id_of("other.txt") is not None, "other.txt never reached the remote")
    seed_id = running.id_of("seed.txt")
    await asyncio.sleep(1.0)
    os.replace(running.local / "other.txt", running.local / "seed.txt")
    await _until(lambda: _read(running.remote / "seed.txt") == "other", "seed.txt was not updated")
    await _until(lambda: "other.txt" not in running.live_files(), "other.txt stayed on the remote")
    await asyncio.sleep(QUIET)
    names = [m["name"] for m in running.client._files.values() if not m.get("trashed")]
    assert names.count("seed.txt") == 1, names
    assert running.id_of("seed.txt") == seed_id


async def test_a_renamed_folder_is_moved_in_one_piece(running: Live):
    folder_before = {p: i for p, i in (await running.stored()).items() if p.startswith("folder")}
    (running.local / "folder").rename(running.local / "renamed_folder")

    async def moved() -> bool:
        return "renamed_folder/sub/deep.txt" in await running.stored()

    end = time.monotonic() + DEADLINE
    while time.monotonic() < end and not await moved():
        await asyncio.sleep(0.1)
    assert await moved(), f"the stored paths were never rewritten: {sorted(await running.stored())}"
    await asyncio.sleep(QUIET)

    after = await running.stored()
    assert not any(p.startswith("folder") for p in after), sorted(after)
    for old, remote_id in folder_before.items():
        assert after["renamed_" + old] == remote_id, f"{old} changed remote id"
    folder_meta = running.client._files[folder_before["folder"]]
    assert folder_meta["name"] == "renamed_folder" and not folder_meta.get("trashed")
    assert running.uploads == [] and running.remote_deletes == [], (running.uploads, running.remote_deletes)


async def test_a_folder_moved_in_from_outside_is_uploaded_whole(running: Live, tmp_path: Path):
    outside = tmp_path / "outside"
    (outside / "nested").mkdir(parents=True)
    (outside / "a.txt").write_text("a")
    (outside / "nested" / "b.txt").write_text("b")
    outside.rename(running.local / "arrived")
    await _until(lambda: {"a.txt", "b.txt"} <= set(running.live_files()), "the moved-in folder's files never arrived")
    stored = await running.stored()
    assert {"arrived", "arrived/a.txt", "arrived/nested/b.txt"} <= set(stored), sorted(stored)


async def test_a_permission_only_change_uploads_nothing(running: Live):
    """chmod now reaches the engine as a modification; unchanged content must plan nothing."""
    f = running.local / "seed.txt"
    os.chmod(f, stat.S_IREAD)
    try:
        await asyncio.sleep(QUIET)
        assert running.uploads == [], f"a permission-only change uploaded {running.uploads}"
    finally:
        os.chmod(f, stat.S_IREAD | stat.S_IWRITE)


async def test_an_atomic_save_is_uploaded(running: Live):
    """How many editors save: write a hidden temp file, then rename it over the original."""
    before = running.id_of("seed.txt")
    tmp = running.local / ".seed.txt.swp"
    tmp.write_text("saved atomically")
    os.replace(tmp, running.local / "seed.txt")
    await _until(lambda: _read(running.remote / "seed.txt") == "saved atomically", "the atomic save never reached the remote")
    assert running.id_of("seed.txt") == before


async def test_renaming_a_file_to_a_hidden_name_removes_it(running: Live):
    """Hidden names are outside the sync by default, so the file left it."""
    (running.local / "seed.txt").rename(running.local / ".seed.txt")
    await _until(lambda: "seed.txt" not in running.live_files(), "the file stayed on the remote")


async def test_a_deletion_event_for_a_file_that_still_exists_is_an_edit(running: Live):
    """What macOS FSEvents reports for an atomic save: the replaced file as deleted.

    Injected directly, so every platform runs it. Trusting the event type
    trashed the remote copy of a file the user had just saved.
    """
    from cloud_drive_sync.local.watcher import ChangeType, LocalChange

    before = running.id_of("seed.txt")
    (running.local / "seed.txt").write_text("saved on macOS")
    watcher = running.engine._pairs["pair_0"].watcher  # type: ignore[union-attr]
    await watcher.changes.put(LocalChange(ChangeType.DELETED, "seed.txt"))
    await _until(lambda: _read(running.remote / "seed.txt") == "saved on macOS", "the save never reached the remote")
    await asyncio.sleep(QUIET)
    assert running.remote_deletes == [], "a file that exists was deleted on the remote"
    assert running.id_of("seed.txt") == before


async def test_a_path_the_daemon_is_changing_is_not_read_as_a_user_deletion(running: Live):
    """keep_both renames the local file, then downloads the remote one to its name.

    Until that download lands, the original path is absent but tracked, which is
    exactly what a user deletion looks like. The executor holds such paths, and
    the local loop must leave them alone, or it trashes the file being downloaded.
    Released, with the grace period over, the same event is a deletion again:
    that half proves the test can fail.
    """
    from cloud_drive_sync.local.watcher import ChangeType, LocalChange

    engine = running.engine
    assert engine is not None
    ps = engine._pairs["pair_0"]
    seed_id = running.id_of("seed.txt")

    ps.executor.hold("seed.txt")
    (running.local / "seed.txt").unlink()  # as keep_both's rename leaves it
    await ps.watcher.changes.put(LocalChange(ChangeType.DELETED, "seed.txt"))
    await asyncio.sleep(QUIET)
    assert seed_id not in running.remote_deletes, "a held path was planned as a user deletion"

    ps.executor.release("seed.txt")
    ps.executor._held_until.clear()  # skip the grace period
    await ps.watcher.changes.put(LocalChange(ChangeType.DELETED, "seed.txt"))
    await _until(lambda: seed_id in running.remote_deletes, "after release the deletion was never planned")


def test_a_released_path_stays_held_for_the_grace_period():
    from cloud_drive_sync.sync.executor import SyncExecutor

    ex = SyncExecutor.__new__(SyncExecutor)
    ex._held, ex._held_until = {}, {}
    ex.hold("a.txt")
    ex.hold("a.txt")
    ex.release("a.txt")
    assert ex.is_held("a.txt"), "released once of twice"
    ex.release("a.txt")
    assert ex.is_held("a.txt"), "grace period"
    ex._held_until["a.txt"] = time.monotonic() - 1
    assert not ex.is_held("a.txt")


@pytest.mark.parametrize("form", ["NFC", "NFD"])
async def test_an_edit_to_an_accented_name_is_uploaded_not_deleted(running: Live, form: str):
    """Presence is a name comparison; macOS may report a different Unicode form."""
    import unicodedata

    name = unicodedata.normalize(form, "café.txt")
    (running.local / name).write_text("v1")
    await _until(lambda: any(unicodedata.normalize("NFC", n) == "café.txt" for n in running.live_files()),
                 "the accented file never reached the remote")
    await asyncio.sleep(1.0)
    (running.local / name).write_text("v2")
    await asyncio.sleep(QUIET)
    assert running.remote_deletes == [], "an edit to an accented name deleted it on the remote"


def test_a_folder_that_cannot_be_listed_is_unknown_not_absent(tmp_path: Path, monkeypatch):
    from cloud_drive_sync.sync import engine as engine_module

    def refuse(path):
        raise PermissionError("denied")

    monkeypatch.setattr(engine_module.os, "listdir", refuse)
    assert engine_module._ExactPresence(tmp_path)("a/b.txt") is None


def test_a_folder_that_is_gone_means_its_files_are_absent(tmp_path: Path):
    from cloud_drive_sync.sync.engine import _ExactPresence

    assert _ExactPresence(tmp_path)("gone/b.txt") is False
