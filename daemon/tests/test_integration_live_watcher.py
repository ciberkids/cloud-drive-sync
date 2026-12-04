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
from pathlib import Path

import pytest

from tests.live_harness import DEADLINE, QUIET, Live, _conflict_copies, _read, _until

pytestmark = pytest.mark.integration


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


async def test_a_folder_renamed_twice_in_quick_succession_is_moved_not_reuploaded(running: Live):
    """#73: A to B, then B to C, inside one batch.

    The second move looked up B in the stored entries read before the batch,
    found nothing, and treated C as a new folder: everything in it was uploaded
    again and the remote kept the folder under the middle name.
    """
    folder_before = {p: i for p, i in (await running.stored()).items() if p.startswith("folder")}
    # What the engine received, printed on failure: the event shape differs by OS.
    engine = running.engine
    seen: list[tuple] = []
    real_apply = engine._apply_local_folder_moves

    async def recording(ps, changes, *a, **k):
        seen.append(tuple((c.change_type.value, c.path, c.dest_path, c.is_directory) for c in changes))
        return await real_apply(ps, changes, *a, **k)

    engine._apply_local_folder_moves = recording  # type: ignore[method-assign]
    (running.local / "folder").rename(running.local / "middle")
    (running.local / "middle").rename(running.local / "final")

    async def moved() -> bool:
        return "final/sub/deep.txt" in await running.stored()

    end = time.monotonic() + DEADLINE
    while time.monotonic() < end and not await moved():
        await asyncio.sleep(0.1)
    assert await moved(), f"the stored paths were never rewritten: {sorted(await running.stored())}"
    await asyncio.sleep(QUIET)

    after = await running.stored()
    assert not any(p.startswith(("folder", "middle")) for p in after), (sorted(after), seen)
    for old, remote_id in folder_before.items():
        assert after["final" + old[len("folder"):]] == remote_id, f"{old} changed remote id; batches seen: {seen}"
    assert running.client._files[folder_before["folder"]]["name"] == "final"
    assert running.uploads == [], f"the folder was uploaded again: {running.uploads}"


async def test_a_rename_whose_destination_is_already_gone_waits_for_the_next_one(running: Live):
    """#73, across batches: A to B is processed when B is already renamed to C.

    Deterministic: the watcher is stopped and the two events are handed to the
    engine in separate batches, as a slow machine would deliver them.
    """
    from cloud_drive_sync.local.watcher import ChangeType, LocalChange

    ps = running.engine._pairs["pair_0"]
    folder_id = (await running.stored())["folder"]
    await ps.watcher.stop()
    (running.local / "folder").rename(running.local / "final")

    await ps.watcher.changes.put(LocalChange(ChangeType.MOVED, "folder", True, "middle"))
    await asyncio.sleep(1.5)  # its own batch: "middle" no longer exists
    await ps.watcher.changes.put(LocalChange(ChangeType.MOVED, "middle", True, "final"))

    async def moved() -> bool:
        return (await running.stored()).get("final") == folder_id

    end = time.monotonic() + DEADLINE
    while time.monotonic() < end and not await moved():
        await asyncio.sleep(0.1)
    assert await moved(), f"the folder was not moved: {sorted(await running.stored())}"
    assert running.client._files[folder_id]["name"] == "final"
    assert running.uploads == [], f"the folder was uploaded again: {running.uploads}"


async def _inject_after_rename(running: Live, events) -> str:
    """Stop the watcher, rename folder -> final on disk, hand the engine `events`."""
    ps = running.engine._pairs["pair_0"]
    folder_id = (await running.stored())["folder"]
    await ps.watcher.stop()
    (running.local / "folder").rename(running.local / "final")
    for e in events:
        await ps.watcher.changes.put(e)
    return folder_id


async def _moved_to_final(running: Live, folder_id: str) -> None:
    async def moved() -> bool:
        return (await running.stored()).get("final") == folder_id

    end = time.monotonic() + DEADLINE
    while time.monotonic() < end and not await moved():
        await asyncio.sleep(0.1)
    assert await moved(), f"the folder was not moved: {sorted(await running.stored())}"
    await asyncio.sleep(1.0)
    assert running.client._files[folder_id]["name"] == "final"
    assert running.uploads == [], f"the folder was uploaded again: {running.uploads}"


async def test_a_deleted_folder_and_a_new_one_with_its_files_are_a_move(running: Live):
    """#73: what Windows reports for two fast renames."""
    from cloud_drive_sync.local.watcher import ChangeType as T
    from cloud_drive_sync.local.watcher import LocalChange as C

    folder_id = await _inject_after_rename(running, [
        C(T.DELETED, "folder", True), C(T.DELETED, "folder/inner.txt"),
        C(T.CREATED, "final", True), C(T.CREATED, "final/inner.txt"),
    ])
    await _moved_to_final(running, folder_id)


async def test_a_move_to_a_vanished_name_and_a_new_folder_with_its_files_are_a_move(running: Live):
    """#73: what macOS reports: a move to B, which is gone, and a new C."""
    from cloud_drive_sync.local.watcher import ChangeType as T
    from cloud_drive_sync.local.watcher import LocalChange as C

    folder_id = await _inject_after_rename(running, [
        C(T.MOVED, "folder", True, "middle"), C(T.CREATED, "final", True),
    ])
    await _moved_to_final(running, folder_id)


async def test_a_new_folder_whose_files_differ_is_not_taken_for_the_old_one(running: Live):
    from cloud_drive_sync.local.watcher import ChangeType as T
    from cloud_drive_sync.local.watcher import LocalChange as C

    ps = running.engine._pairs["pair_0"]
    folder_id = (await running.stored())["folder"]
    await ps.watcher.stop()
    (running.local / "folder").rename(running.local / "final")
    (running.local / "final" / "inner.txt").write_text("changed while renamed")
    for e in (C(T.DELETED, "folder", True), C(T.CREATED, "final", True)):
        await ps.watcher.changes.put(e)

    await _until(lambda: "inner.txt" in running.uploads, "the different folder was not uploaded")
    assert running.client._files[folder_id]["name"] == "folder", "a folder with other content was moved"


async def test_two_identical_new_folders_are_not_guessed_between(running: Live):
    import shutil

    from cloud_drive_sync.local.watcher import ChangeType as T
    from cloud_drive_sync.local.watcher import LocalChange as C

    ps = running.engine._pairs["pair_0"]
    folder_id = (await running.stored())["folder"]
    await ps.watcher.stop()
    shutil.copytree(running.local / "folder", running.local / "copy")
    (running.local / "folder").rename(running.local / "final")
    for e in (C(T.DELETED, "folder", True), C(T.CREATED, "final", True), C(T.CREATED, "copy", True)):
        await ps.watcher.changes.put(e)

    await _until(lambda: running.uploads.count("inner.txt") >= 2, "the two new folders were not uploaded")
    assert running.client._files[folder_id]["name"] == "folder", "the daemon guessed which copy was the move"


async def test_windows_reports_a_deleted_folder_as_a_file_and_only_the_new_files(running: Live):
    """#73: on Windows a deleted folder cannot be inspected, so watchdog calls it a
    file, and the new folder may arrive only as events for the files in it."""
    from cloud_drive_sync.local.watcher import ChangeType as T
    from cloud_drive_sync.local.watcher import LocalChange as C

    folder_id = await _inject_after_rename(running, [
        C(T.DELETED, "folder", False), C(T.DELETED, "folder/inner.txt"),
        C(T.CREATED, "final/inner.txt"), C(T.CREATED, "final/sub/deep.txt"),
    ])
    await _moved_to_final(running, folder_id)


async def test_the_sequence_windows_ci_reported_for_two_fast_renames_is_a_move(running: Live):
    """Measured on the Windows runner: deleted A (as a file), created B, moved B -> C."""
    from cloud_drive_sync.local.watcher import ChangeType as T
    from cloud_drive_sync.local.watcher import LocalChange as C

    folder_id = await _inject_after_rename(running, [
        C(T.DELETED, "folder", False), C(T.CREATED, "middle", False), C(T.MOVED, "middle", True, "final"),
    ])
    await _moved_to_final(running, folder_id)


async def test_an_edit_between_a_download_and_its_hash_is_uploaded(running: Live):
    """The download read the file back after writing it. An edit landing between
    the two became the synced version, and was never uploaded (seen on macOS CI)."""
    from cloud_drive_sync.local.watcher import ChangeType, LocalChange

    real_download = running.ops.download_file
    ps = running.engine._pairs["pair_0"]

    async def edit_right_after_write(remote_id, local_path, *a, **k):
        result = await real_download(remote_id, local_path, *a, **k)
        Path(local_path).write_text("edited before the hash")
        await ps.watcher.changes.put(LocalChange(ChangeType.MODIFIED, "seed.txt"))
        return result

    running.ops.download_file = edit_right_after_write  # type: ignore[method-assign]
    (running.remote / "seed.txt").write_text("remote edit")

    await _until(lambda: _read(running.remote / "seed.txt") == "edited before the hash",
                 "the edit made during the download was never uploaded")
    assert _read(running.local / "seed.txt") == "edited before the hash"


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
    # No new event: the one skipped during the hold is checked again (#77).
    await _until(lambda: seed_id in running.remote_deletes, "after release the deletion was never planned")


def test_a_path_is_held_until_every_hold_is_released():
    from cloud_drive_sync.sync.executor import SyncExecutor

    ex = SyncExecutor.__new__(SyncExecutor)
    ex._held = {}
    ex.hold("a.txt")
    ex.hold("a.txt")
    ex.release("a.txt")
    assert ex.is_held("a.txt"), "released once of twice"
    ex.release("a.txt")
    assert not ex.is_held("a.txt"), "no grace after the write: #77"


async def test_an_edit_right_after_a_download_is_uploaded(running: Live):
    """The 5 s hold after a download used to swallow it until the next start (#77)."""
    (running.remote / "seed.txt").write_text("remote edit")
    await _until(lambda: _read(running.local / "seed.txt") == "remote edit", "the remote edit was never downloaded")

    (running.local / "seed.txt").write_text("my edit, right after")

    await _until(lambda: _read(running.remote / "seed.txt") == "my edit, right after",
                 "an edit made right after a download was never uploaded", deadline=8)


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


# ── Pause and resume (#66) ──────────────────────────────────────────


async def _remote_changes(live: Live):
    """What the remote poll would hand the engine right now."""
    engine = live.engine
    assert engine is not None
    poller = engine._pairs["pair_0"].poller or engine._poller
    changes, _ = await poller.poll_changes("probe")
    return changes


async def test_a_remote_edit_never_overwrites_a_local_edit_the_engine_missed(running: Live):
    """The remote path must look at the disk, not only at the stored hashes.

    Deterministic: the pair is paused so neither loop runs, and the remote changes
    are handed to the engine directly. The local edit was never seen as an event,
    which is what a pause, a refused batch or a lost watcher event all leave behind.
    """
    engine = running.engine
    assert engine is not None
    ps = engine._pairs["pair_0"]
    await engine.pause_pair("pair_0")

    (running.local / "seed.txt").write_text("local edit")
    (running.remote / "seed.txt").write_text("remote edit")
    changes = await _remote_changes(running)
    assert changes, "the mock did not report the remote edit"

    await engine._process_remote_changes(ps, changes)

    copies = _conflict_copies(running.local, "seed")
    assert "local edit" in copies.values() or _read(running.local / "seed.txt") == "local edit", (
        "the remote version was downloaded over a local edit and no copy of it was kept"
    )


async def test_a_remote_deletion_never_removes_a_local_edit_the_engine_missed(running: Live):
    engine = running.engine
    assert engine is not None
    ps = engine._pairs["pair_0"]
    await engine.pause_pair("pair_0")

    (running.local / "seed.txt").write_text("local edit")
    (running.remote / "seed.txt").unlink()
    changes = await _remote_changes(running)
    assert any(c.removed for c in changes), "the mock did not report the remote deletion"

    await engine._process_remote_changes(ps, changes)

    assert _read(running.local / "seed.txt") == "local edit", "a remote deletion removed an unsynced local edit"
    assert _read(running.remote / "seed.txt") == "local edit", "the local edit was not uploaded again"


async def test_an_edit_made_while_paused_is_uploaded_on_resume(running: Live):
    """The MCP pause_sync tool promises changes are queued while paused."""
    engine = running.engine
    assert engine is not None
    await engine.pause_pair("pair_0")
    (running.local / "seed.txt").write_text("edited while paused")
    (running.local / "made-while-paused.txt").write_text("new")
    await asyncio.sleep(QUIET)
    assert _read(running.remote / "seed.txt") == "seed", "a paused pair uploaded"

    await engine.resume_pair("pair_0")
    await _until(lambda: _read(running.remote / "seed.txt") == "edited while paused",
                 "the edit made while paused was never uploaded")
    await _until(lambda: _read(running.remote / "made-while-paused.txt") == "new",
                 "the file created while paused was never uploaded")


async def test_both_sides_edited_while_paused_keeps_both_on_resume(running: Live):
    """The reported loss: the remote version used to be downloaded over the edit.

    This also pins the order on resume. If the local edit were replayed before the
    remote catch-up, it would be uploaded over the remote edit instead, and the
    remote version would be the one lost.
    """
    engine = running.engine
    assert engine is not None
    await engine.pause_pair("pair_0")
    (running.local / "seed.txt").write_text("local edit")
    await asyncio.sleep(1.0)
    (running.remote / "seed.txt").write_text("remote edit")

    await engine.resume_pair("pair_0")

    def both_kept() -> bool:
        versions = {_read(running.local / "seed.txt"), *_conflict_copies(running.local, "seed").values()}
        return {"local edit", "remote edit"} <= versions

    await _until(both_kept, "one of the two edits was lost on resume")
    await asyncio.sleep(QUIET)
    assert _read(running.remote / "seed.txt") == "remote edit", "the remote edit was overwritten"


async def test_a_pause_during_the_resume_catch_up_is_kept(running: Live):
    engine = running.engine
    assert engine is not None
    await engine.pause_pair("pair_0")
    await engine.resume_pair("pair_0")
    await engine.pause_pair("pair_0")
    await asyncio.sleep(QUIET)
    assert engine._pairs["pair_0"].paused, "the resume catch-up undid a later pause"


async def test_force_sync_does_not_start_a_second_set_of_loops(running: Live):
    """#67: every manual sync used to add a watcher and two more loops."""
    engine = running.engine
    assert engine is not None
    before = len(engine._tasks)
    await engine.force_sync("pair_0")
    await asyncio.sleep(QUIET)
    assert len(engine._tasks) == before


async def test_deferred_edits_wait_for_a_slow_remote_catch_up(running: Live):
    """The order on resume, with a catch-up slow enough for the race to happen.

    With the mock the catch-up poll returns in milliseconds, before the local loop
    next wakes, so the test above would pass even with no ordering at all. Here the
    first poll after resume takes seconds. If the local edit were replayed during
    it, it would be uploaded over the remote edit.
    """
    engine = running.engine
    assert engine is not None
    poller = engine._pairs["pair_0"].poller or engine._poller
    real_poll = poller.poll_changes
    slowed = {"done": False}

    async def slow_first_poll(token):
        if not slowed["done"]:
            slowed["done"] = True
            await asyncio.sleep(QUIET)
        return await real_poll(token)

    await engine.pause_pair("pair_0")
    (running.local / "seed.txt").write_text("local edit")
    await asyncio.sleep(1.0)
    (running.remote / "seed.txt").write_text("remote edit")
    await asyncio.sleep(1.5)  # let any in-flight poll of the paused loop finish
    poller.poll_changes = slow_first_poll  # type: ignore[method-assign]

    await engine.resume_pair("pair_0")

    def both_kept() -> bool:
        versions = {_read(running.local / "seed.txt"), *_conflict_copies(running.local, "seed").values()}
        return {"local edit", "remote edit"} <= versions

    await _until(both_kept, "one of the two edits was lost on resume")
    assert slowed["done"], "the catch-up never polled"
    assert running.uploads == [], "the deferred local edit was uploaded before the remote caught up"


async def test_ask_user_through_pause_and_resume_overwrites_neither_side(running: Live):
    """ask_user leaves the conflict for a person, so both sides must stay as they are.

    The executor only marks the entry. The replayed local edit then meets a stored
    base that still says both sides match, so the local planner must not take it
    as a plain local edit and upload it over the remote one.
    """
    engine = running.engine
    assert engine is not None
    engine._pairs["pair_0"].pair.conflict_strategy = "ask_user"
    await engine.pause_pair("pair_0")
    (running.local / "seed.txt").write_text("local edit")
    await asyncio.sleep(1.0)
    (running.remote / "seed.txt").write_text("remote edit")

    await engine.resume_pair("pair_0")
    await asyncio.sleep(QUIET + 2)

    assert _read(running.local / "seed.txt") == "local edit", "the local edit was overwritten"
    assert _read(running.remote / "seed.txt") == "remote edit", "the remote edit was overwritten"


async def test_a_remote_folder_deletion_keeps_unsynced_files_inside_it(running: Live):
    """Deleting a folder locally used to be one rmtree, whatever it held.

    An edit not yet synced, or a file never uploaded at all, went with it. The
    files that match their synced version are still deleted; the others stay and
    are uploaded again.
    """
    from cloud_drive_sync.drive.changes import RemoteChange

    engine = running.engine
    assert engine is not None
    ps = engine._pairs["pair_0"]
    folder_id = (await running.stored())["folder"]
    assert folder_id

    await engine.pause_pair("pair_0")
    (running.local / "folder" / "inner.txt").write_text("edited, not synced")
    (running.local / "folder" / "brand-new.txt").write_text("never uploaded")

    # Trashed for real, so the re-upload below cannot reuse the old folder: a file
    # uploaded into a trashed folder would come back as a remote deletion.
    await running.client.trash_file(folder_id)
    await engine._process_remote_changes(ps, [RemoteChange(file_id=folder_id, removed=True)])

    assert _read(running.local / "folder" / "inner.txt") == "edited, not synced"
    assert _read(running.local / "folder" / "brand-new.txt") == "never uploaded"
    assert not (running.local / "folder" / "sub" / "deep.txt").exists(), (
        "an unchanged synced file under the deleted folder was kept"
    )

    await engine.resume_pair("pair_0")
    # The mock copies the bytes before it registers the file, so wait for the
    # entry, not the bytes: on a slow runner the test saw one without the other.
    await _until(lambda: "brand-new.txt" in running.live_files()
                 and _read(running.remote / "brand-new.txt") == "never uploaded",
                 "the never-uploaded file was not uploaded after the folder deletion")
    await _until(lambda: _read(running.remote / "inner.txt") == "edited, not synced",
                 "the unsynced edit was not uploaded after the folder deletion")
    new_parent = running.live_files()["brand-new.txt"]["parents"]
    assert folder_id not in new_parent, "the kept file was uploaded into the trashed folder"
    await asyncio.sleep(QUIET)  # several remote polls
    assert _read(running.local / "folder" / "brand-new.txt") == "never uploaded", "a later poll deleted the kept file"


async def test_a_failed_catch_up_poll_keeps_the_local_changes_deferred(running: Live):
    """A network blip at resume must not count as having caught up with the remote."""
    engine = running.engine
    assert engine is not None
    ps = engine._pairs["pair_0"]
    poller = ps.poller or engine._poller
    real_poll = poller.poll_changes
    failures = {"left": 2}

    async def flaky_poll(token):
        if failures["left"]:
            failures["left"] -= 1
            raise ConnectionError("offline")
        return await real_poll(token)

    await engine.pause_pair("pair_0")
    (running.local / "seed.txt").write_text("local edit")
    await asyncio.sleep(1.5)
    (running.remote / "seed.txt").write_text("remote edit")
    await asyncio.sleep(1.5)
    poller.poll_changes = flaky_poll  # type: ignore[method-assign]

    await engine.resume_pair("pair_0")
    await asyncio.sleep(1.0)
    assert ps.catching_up, "a failed catch-up poll released the deferred local changes"

    def both_kept() -> bool:
        versions = {_read(running.local / "seed.txt"), *_conflict_copies(running.local, "seed").values()}
        return {"local edit", "remote edit"} <= versions

    await _until(both_kept, "one of the two edits was lost after the catch-up recovered", deadline=30)
    assert _read(running.remote / "seed.txt") == "remote edit"


async def test_an_edit_during_an_emergency_stop_survives_a_remote_edit(running: Live):
    """The watcher is stopped during an emergency stop, so the edit is never an event.

    The remote catch-up after resume must still find it on disk.
    """
    engine = running.engine
    assert engine is not None
    await engine.emergency_stop()
    (running.local / "seed.txt").write_text("local edit")
    await asyncio.sleep(1.0)
    (running.remote / "seed.txt").write_text("remote edit")

    await engine.emergency_resume()

    def both_kept() -> bool:
        versions = {_read(running.local / "seed.txt"), *_conflict_copies(running.local, "seed").values()}
        return {"local edit", "remote edit"} <= versions

    await _until(both_kept, "the edit made during the emergency stop was lost")
