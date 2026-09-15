"""Regression test for issue #62: the demo remote poll failed every cycle.

`_setup_demo` seeds two folders ("Documents", "Photos") so the remote folder
browser has something to show. Folder metadata carries no `_local_path`, and the
poll loop read it as `Path(meta.get("_local_path", ""))` -- but `Path("")` is
`Path(".")`, a directory that exists -- so `_compute_md5` was handed the process
working directory and raised `IsADirectoryError: [Errno 21] Is a directory: '.'`
on every poll after startup.

The second assertion in each test is the one that matters most. Simply making a
folder fail the `is_file()` guard drops it into the "file disappeared from disk"
branch instead, which emits `removed=True` for both demo folders on every cycle.
They are tracked entries by then, so that plans a *local delete* of the demo
folders -- strictly worse than the crash it replaces.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cloud_drive_sync.drive.mock_client import MockChangePoller, MockDriveClient


@pytest.fixture
def demo_client(tmp_path: Path) -> MockDriveClient:
    """A client seeded exactly the way `Daemon._setup_demo` seeds one."""
    return MockDriveClient(tmp_path / "remote")


async def _seed_demo_folders(client: MockDriveClient) -> None:
    await client.create_file("Documents", "root", is_folder=True)
    await client.create_file("Photos", "root", is_folder=True)


@pytest.mark.asyncio
async def test_poll_survives_the_seeded_demo_folders(demo_client):
    """The reported crash: the first poll after startup raised and never recovered."""
    await _seed_demo_folders(demo_client)
    poller = MockChangePoller(demo_client)
    token = await poller.get_start_page_token()

    changes, _ = await poller.poll_changes(token)

    assert changes == [], f"a quiet demo remote reported changes: {changes}"


@pytest.mark.asyncio
async def test_repeated_polls_never_report_the_demo_folders_as_deleted(demo_client):
    """Folders must not drift into the removal branch on any later cycle either."""
    await _seed_demo_folders(demo_client)
    poller = MockChangePoller(demo_client)
    token = await poller.get_start_page_token()

    for cycle in range(3):
        changes, token = await poller.poll_changes(token)
        removals = [c for c in changes if c.removed]
        assert not removals, f"cycle {cycle} reported the demo folders deleted: {removals}"


@pytest.mark.asyncio
async def test_a_real_remote_file_is_still_detected_next_to_a_folder(demo_client):
    """The folder skip must not cost us the change detection it sits in front of."""
    await _seed_demo_folders(demo_client)
    poller = MockChangePoller(demo_client)
    token = await poller.get_start_page_token()

    (demo_client._remote_root / "notes.txt").write_text("hello", encoding="utf-8")
    changes, token = await poller.poll_changes(token)

    assert [c.file_name for c in changes] == ["notes.txt"]


@pytest.mark.asyncio
async def test_trashing_a_folder_is_still_reported_as_a_removal(demo_client):
    """The trashed branch runs before the folder skip and must keep working."""
    folder = await demo_client.create_file("Documents", "root", is_folder=True)
    poller = MockChangePoller(demo_client)
    token = await poller.get_start_page_token()

    await demo_client.trash_file(folder["id"])
    changes, _ = await poller.poll_changes(token)

    assert [(c.file_id, c.removed, c.trashed) for c in changes] == [
        (folder["id"], True, True)
    ]


@pytest.mark.asyncio
async def test_folder_operations_do_not_touch_the_working_directory(demo_client):
    """`export`, `delete` and `rename` all defaulted to `Path(".")` for a folder.

    Every one of them acted on the daemon's working directory rather than on a
    file of its own: hashing it, unlinking it, or renaming it.
    """
    folder = await demo_client.create_file("Documents", "root", is_folder=True)
    fid = folder["id"]

    assert await demo_client.export_file(fid, "text/plain") == b""

    renamed = await demo_client.update_file(fid, new_name="Papers")
    assert renamed["name"] == "Papers"
    assert "_local_path" not in renamed, "a folder was given a path on disk"

    moved = await demo_client.move_file(fid, "root", new_name="Archive")
    assert moved["name"] == "Archive"

    await demo_client.delete_file(fid)
    assert fid not in demo_client._files
