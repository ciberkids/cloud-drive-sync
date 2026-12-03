"""A rename in place must not pass the parent as both added and removed."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

gdrive = pytest.importorskip("cloud_drive_sync.providers.gdrive.client")


def _client(parents: list[str]) -> tuple[object, MagicMock]:
    client = gdrive.GoogleDriveClient.__new__(gdrive.GoogleDriveClient)
    service = MagicMock()
    client._service = service

    async def get_file(file_id):
        return {"id": file_id, "parents": parents}

    async def execute(request):
        return {"id": "f", "name": "new.txt"}

    client.get_file = get_file
    client._execute = execute
    return client, service


async def test_a_rename_in_place_leaves_the_parents_alone():
    client, service = _client(["folder-1"])
    await client.move_file("f", "folder-1", new_name="new.txt")
    kwargs = service.files.return_value.update.call_args.kwargs
    assert "addParents" not in kwargs and "removeParents" not in kwargs, kwargs
    assert kwargs["body"] == {"name": "new.txt"}


async def test_a_move_to_another_folder_swaps_the_parent():
    client, service = _client(["folder-1"])
    await client.move_file("f", "folder-2")
    kwargs = service.files.return_value.update.call_args.kwargs
    assert kwargs["addParents"] == "folder-2" and kwargs["removeParents"] == "folder-1"
