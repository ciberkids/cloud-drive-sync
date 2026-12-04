"""Remote deletes on Box, and the order of folder deletes in a batch (#97).

BoxClient.trash_file called ``trashed_files.trash_file``, which box-sdk-gen does
not have (1.0.0 to 1.17.0): its trashed_files manager only gets, restores and
purges. So every remote delete on Box failed. Deleting a file already moves it to
the trash; a folder needs the folders endpoint, because on Box a folder id is
not a file id.

Folder deletes now also run after the rest of their batch, so a folder's delete
cannot remove children whose own deletes then fail with "not found".
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from cloud_drive_sync.db.database import Database
from cloud_drive_sync.db.models import FileState, SyncEntry
from cloud_drive_sync.sync.executor import SyncExecutor
from cloud_drive_sync.sync.planner import ActionType, SyncAction, plan_continuous_sync


class _Files:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete_file_by_id(self, file_id: str, *, if_match=None, extra_headers=None) -> None:
        self.deleted.append(file_id)


class _Folders:
    def __init__(self) -> None:
        self.deleted: list[tuple[str, bool | None]] = []

    def delete_folder_by_id(self, folder_id: str, *, recursive=None, if_match=None, extra_headers=None) -> None:
        self.deleted.append((folder_id, recursive))


class _TrashedFiles:
    """What box-sdk-gen really has: no trash_file."""

    def get_trashed_file_by_id(self, file_id): ...
    def restore_file_from_trash(self, file_id): ...
    def delete_trashed_file_by_id(self, file_id): ...


@pytest.fixture
def box(monkeypatch):
    monkeypatch.setitem(sys.modules, "box_sdk_gen", ModuleType("box_sdk_gen"))
    from cloud_drive_sync.providers.box.client import BoxClient

    client = BoxClient.__new__(BoxClient)
    files, folders = _Files(), _Folders()
    client._client = SimpleNamespace(files=files, folders=folders, trashed_files=_TrashedFiles())
    return client, files, folders


async def test_trashing_a_box_file_deletes_it_through_the_files_api(box):
    client, files, _ = box

    await client.trash_file("f1")

    assert files.deleted == ["f1"]


async def test_a_box_folder_is_deleted_through_the_folders_api_with_its_contents(box):
    client, files, folders = box

    await client.delete_folder("d1")

    assert folders.deleted == [("d1", True)]
    assert files.deleted == []


async def test_box_ops_route_a_folder_to_the_folder_call(box):
    from cloud_drive_sync.providers.box.operations import BoxFileOps

    client, files, folders = box
    ops = BoxFileOps.__new__(BoxFileOps)
    ops._client = client

    await ops.delete_remote("f1", trash=True)
    await ops.delete_remote_folder("d1")

    assert files.deleted == ["f1"]
    assert folders.deleted == [("d1", True)]


# ── Executor ─────────────────────────────────────────────────────────


class _Ops:
    """Records the order of remote deletes; optionally has a folder call."""

    def __init__(self, with_folder_call: bool) -> None:
        self.calls: list[tuple[str, str]] = []
        if with_folder_call:
            self.delete_remote_folder = self._folder

    async def delete_remote(self, remote_id: str, trash: bool = True) -> None:
        await asyncio.sleep(0.05)
        self.calls.append(("file", remote_id))

    async def _folder(self, remote_id: str) -> None:
        self.calls.append(("folder", remote_id))


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "claude-test-box-deletes.db")
    await database.open()
    yield database
    await database.close()


def _delete(path: str, rid: str, *, folder: bool) -> SyncAction:
    return SyncAction(
        ActionType.DELETE_REMOTE,
        path,
        stored_entry=SyncEntry(path=path, remote_id=rid, pair_id="pair_0", state=FileState.SYNCED),
        is_directory=folder,
    )


def _executor(db, tmp_path, ops) -> SyncExecutor:
    (tmp_path / "local").mkdir(exist_ok=True)
    return SyncExecutor(ops, db, tmp_path / "local", "pair_0", remote_folder_id="root")


async def test_a_folder_delete_uses_the_folder_call_where_there_is_one(db, tmp_path):
    ops = _Ops(with_folder_call=True)
    failed = await _executor(db, tmp_path, ops).execute_all([_delete("docs", "d1", folder=True)])
    assert failed == []
    assert ops.calls == [("folder", "d1")]


async def test_other_providers_delete_a_folder_as_before(db, tmp_path):
    ops = _Ops(with_folder_call=False)
    failed = await _executor(db, tmp_path, ops).execute_all([_delete("docs", "d1", folder=True)])
    assert failed == []
    assert ops.calls == [("file", "d1")]


async def test_a_folder_delete_runs_after_the_deletes_of_its_children(db, tmp_path):
    ops = _Ops(with_folder_call=True)
    batch = [
        _delete("docs", "d1", folder=True),
        _delete("docs/a.txt", "f1", folder=False),
        _delete("docs/b.txt", "f2", folder=False),
    ]

    failed = await _executor(db, tmp_path, ops).execute_all(batch)

    assert failed == []
    assert ops.calls[-1] == ("folder", "d1"), ops.calls
    assert sorted(ops.calls[:2]) == [("file", "f1"), ("file", "f2")]


async def test_a_stop_during_the_first_phase_does_not_start_the_folder_delete(db, tmp_path):
    ops = _Ops(with_folder_call=True)
    executor = _executor(db, tmp_path, ops)
    real = ops.delete_remote

    async def stop_while_deleting(remote_id, trash=True):
        await real(remote_id, trash)
        executor.stop()

    ops.delete_remote = stop_while_deleting

    failed = await executor.execute_all([_delete("docs", "d1", folder=True), _delete("docs/a.txt", "f1", folder=False)])

    assert ("folder", "d1") not in ops.calls
    assert any(a.path == "docs" for a in failed)


def test_the_planner_marks_a_local_folder_deletion():
    stored = {"docs": SyncEntry(path="docs", remote_id="d1", pair_id="p", state=FileState.SYNCED)}
    [action] = plan_continuous_sync(
        [{"path": "docs", "source": "local", "deleted": True, "md5": None, "mtime": 0, "is_directory": True}],
        stored,
    )
    assert action.action == ActionType.DELETE_REMOTE
    assert action.is_directory
