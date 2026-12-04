"""Box folder renames and moves go through the folders API (#71).

Box keeps file ids and folder ids apart, and each has its own endpoint:
``PUT /files/{id}`` and ``PUT /folders/{id}``. ``BoxClient.move_file`` used the
files endpoint only, and the executor moved a folder with that same call. So a
folder rename or move failed on Box, and the folder kept its old name there.

The executor now calls ``move_folder`` for a folder. ``CloudClient`` gives it a
default that calls ``move_file``, so the providers that move a folder and a file
with one call (Drive, OneDrive, Dropbox, Nextcloud, and the demo client) do what
they did before. Only Box overrides it.

The SDK is an optional extra and is absent from CI, so a fake ``box_sdk_gen``
tree stands in for it. The fakes copy the real keyword-only signatures of
box-sdk-gen 1.0.0 to 1.17.0, so a positional call fails here as it would there.
They record calls and never raise: a raise would go through ``async_retry`` and
its backoff.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from cloud_drive_sync.db.database import Database
from cloud_drive_sync.db.models import FileState, SyncEntry
from cloud_drive_sync.sync.executor import SyncExecutor
from cloud_drive_sync.sync.planner import ActionType, SyncAction

# ── Fake box_sdk_gen ────────────────────────────────────────────────────


class FakeUpdateFileByIdParent:
    def __init__(self, *, id: str | None = None, **kwargs: Any) -> None:
        self.id = id


class FakeUpdateFolderByIdParent:
    def __init__(self, *, id: str | None = None, **kwargs: Any) -> None:
        self.id = id


def _build_fake_box_sdk() -> dict[str, ModuleType]:
    """The ``box_sdk_gen`` modules that the move paths import."""
    root = ModuleType("box_sdk_gen")
    managers = ModuleType("box_sdk_gen.managers")
    files = ModuleType("box_sdk_gen.managers.files")
    folders = ModuleType("box_sdk_gen.managers.folders")

    files.UpdateFileByIdParent = FakeUpdateFileByIdParent
    folders.UpdateFolderByIdParent = FakeUpdateFolderByIdParent
    managers.files = files
    managers.folders = folders
    root.managers = managers

    return {
        "box_sdk_gen": root,
        "box_sdk_gen.managers": managers,
        "box_sdk_gen.managers.files": files,
        "box_sdk_gen.managers.folders": folders,
    }


def _item(item_id: str, name: str | None, item_type: str, parent_id: str | None) -> Any:
    return SimpleNamespace(
        id=item_id,
        name=name or "unchanged",
        type=item_type,
        parent=SimpleNamespace(id=parent_id) if parent_id else None,
        size=0,
    )


class FakeFilesManager:
    """``client.files``: records each ``update_file_by_id``."""

    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    def update_file_by_id(self, file_id: str, *, name: str | None = None, parent=None):
        parent_id = parent.id if parent is not None else None
        self.updates.append({"id": file_id, "name": name, "parent": parent_id})
        return _item(file_id, name, "file", parent_id)


class FakeFoldersManager:
    """``client.folders``: records each ``update_folder_by_id``.

    ``get_folder_items`` serves the folders in ``children``, so the executor can
    find an existing destination folder with ``find_child_folder``.
    """

    def __init__(self, children: dict[str, list[tuple[str, str]]] | None = None) -> None:
        self.updates: list[dict[str, Any]] = []
        self._children = children or {}

    def update_folder_by_id(self, folder_id: str, *, name: str | None = None, parent=None):
        parent_id = parent.id if parent is not None else None
        self.updates.append({"id": folder_id, "name": name, "parent": parent_id})
        return _item(folder_id, name, "folder", parent_id)

    def get_folder_items(self, folder_id: str, *, fields=None, offset: int = 0, limit: int = 100):
        entries = [
            SimpleNamespace(id=fid, name=fname, type="folder")
            for fid, fname in self._children.get(folder_id, [])
        ]
        return SimpleNamespace(entries=entries[offset:offset + limit], total_count=len(entries))


@pytest.fixture
def box(monkeypatch):
    """A ``BoxClient`` on the fake SDK, and its two managers."""
    for name, module in _build_fake_box_sdk().items():
        monkeypatch.setitem(sys.modules, name, module)

    from cloud_drive_sync.providers.box.client import BoxClient

    def _make(children: dict[str, list[tuple[str, str]]] | None = None):
        client = BoxClient.__new__(BoxClient)
        files = FakeFilesManager()
        folders = FakeFoldersManager(children)
        client._client = SimpleNamespace(files=files, folders=folders)
        return client, files, folders

    return _make


# ── Executor harness ────────────────────────────────────────────────────


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "claude-test-box-moves.db")
    await database.open()
    yield database
    await database.close()


def _executor(db: Database, tmp_path: Path, client: Any) -> SyncExecutor:
    local = tmp_path / "local"
    local.mkdir(exist_ok=True)
    # A MOVE does not use the transfer ops.
    return SyncExecutor(
        None, db, local, "pair_0", remote_folder_id="root-id", drive_client=client,
    )


async def _track(db: Database, path: str, remote_id: str) -> SyncEntry:
    entry = SyncEntry(
        path=path, pair_id="pair_0", remote_id=remote_id, state=FileState.SYNCED,
        local_mtime=0, remote_mtime=0,
    )
    await db.upsert_sync_entry(entry)
    return entry


def _move(path: str, dest: str, entry: SyncEntry, *, is_directory: bool) -> SyncAction:
    return SyncAction(
        action=ActionType.MOVE, path=path, dest_path=dest,
        stored_entry=entry, is_directory=is_directory,
    )


# ── Box: a folder goes to the folders API ───────────────────────────────


async def test_box_folder_rename_uses_the_folders_api(box, db, tmp_path):
    """The case in #71: rename a folder in place. On main this reached
    ``PUT /files/{id}`` with a folder id, and Box refused it."""
    client, files, folders = box()
    entry = await _track(db, "Reports", "folder-1")
    await _track(db, "Reports/q1.txt", "file-9")

    failed = await _executor(db, tmp_path, client).execute_all(
        [_move("Reports", "Reports 2026", entry, is_directory=True)]
    )

    assert failed == []
    assert folders.updates == [{"id": "folder-1", "name": "Reports 2026", "parent": "root-id"}]
    assert files.updates == []
    # The folder and its file are tracked under the new name, with the same ids.
    moved = await db.get_sync_entry("Reports 2026/q1.txt", "pair_0")
    assert moved is not None and moved.remote_id == "file-9"
    assert (await db.get_sync_entry("Reports 2026", "pair_0")).remote_id == "folder-1"


async def test_box_folder_move_sends_the_new_parent(box, db, tmp_path):
    """A move into another folder sends that folder's id as the parent."""
    client, files, folders = box(children={"root-id": [("folder-archive", "Archive")]})
    entry = await _track(db, "Reports", "folder-1")

    failed = await _executor(db, tmp_path, client).execute_all(
        [_move("Reports", "Archive/Reports", entry, is_directory=True)]
    )

    assert failed == []
    assert folders.updates == [{"id": "folder-1", "name": "Reports", "parent": "folder-archive"}]
    assert files.updates == []


async def test_box_move_folder_calls_update_folder_by_id(box):
    client, files, folders = box()

    result = await client.move_folder("folder-1", "folder-2", new_name="New")

    assert folders.updates == [{"id": "folder-1", "name": "New", "parent": "folder-2"}]
    assert files.updates == []
    assert result["id"] == "folder-1"
    assert result["mimeType"] == "folder"


async def test_box_move_folder_without_a_name_sends_only_the_parent(box):
    client, _, folders = box()

    await client.move_folder("folder-1", "folder-2")

    assert folders.updates == [{"id": "folder-1", "name": None, "parent": "folder-2"}]


# ── Box: a file still goes to the files API ─────────────────────────────


async def test_box_file_move_still_uses_the_files_api(box, db, tmp_path):
    client, files, folders = box()
    entry = await _track(db, "a.txt", "file-1")

    failed = await _executor(db, tmp_path, client).execute_all(
        [_move("a.txt", "b.txt", entry, is_directory=False)]
    )

    assert failed == []
    assert files.updates == [{"id": "file-1", "name": "b.txt", "parent": "root-id"}]
    assert folders.updates == []


# ── The other providers are unaffected ──────────────────────────────────


def _other_clients() -> list[Any]:
    from cloud_drive_sync.drive.mock_client import MockDriveClient
    from cloud_drive_sync.providers.dropbox.client import DropboxClient
    from cloud_drive_sync.providers.gdrive.client import GoogleDriveClient
    from cloud_drive_sync.providers.nextcloud.client import NextcloudClient
    from cloud_drive_sync.providers.onedrive.client import OneDriveClient

    return [GoogleDriveClient, OneDriveClient, DropboxClient, NextcloudClient, MockDriveClient]


@pytest.mark.parametrize("cls", _other_clients(), ids=lambda c: c.__name__)
@pytest.mark.parametrize("is_directory", [True, False], ids=["folder", "file"])
async def test_other_providers_move_with_move_file(cls, is_directory, db, tmp_path):
    """Drive, OneDrive, Dropbox, Nextcloud and the demo client move a folder and
    a file with the same call. Both still reach ``move_file`` once, with the same
    arguments as before the fix."""
    calls: list[dict[str, Any]] = []

    async def record_move_file(file_id, new_parent_id, new_name=None):
        calls.append({"file_id": file_id, "new_parent_id": new_parent_id, "new_name": new_name})
        return {"id": file_id}

    client = cls.__new__(cls)
    client.move_file = record_move_file
    entry = await _track(db, "old", "remote-1")

    failed = await _executor(db, tmp_path, client).execute_all(
        [_move("old", "new", entry, is_directory=is_directory)]
    )

    assert failed == []
    assert calls == [{"file_id": "remote-1", "new_parent_id": "root-id", "new_name": "new"}]
