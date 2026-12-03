"""Stored paths under a folder are matched as a literal prefix, never as a pattern."""

from __future__ import annotations

from pathlib import Path

import pytest

from cloud_drive_sync.db.database import Database
from cloud_drive_sync.db.models import FileState, SyncEntry


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "prefix.db")
    await database.open()
    yield database
    await database.close()


async def _put(db: Database, *paths: str) -> None:
    for p in paths:
        await db.upsert_sync_entry(SyncEntry(path=p, pair_id="p", remote_id=f"id-{p}", state=FileState.SYNCED))


async def _paths(db: Database) -> list[str]:
    return sorted(e.path for e in await db.get_all_entries("p"))


async def test_deleting_a_folder_with_an_underscore_leaves_its_lookalike_alone(db):
    await _put(db, "a_b", "a_b/x.txt", "axb", "axb/y.txt", "a%b/z.txt")
    await db.delete_sync_entries_by_prefix("a_b", "p")
    assert await _paths(db) == ["a%b/z.txt", "a_b", "axb", "axb/y.txt"]


async def test_moving_a_subtree_rewrites_the_folder_and_its_children_only(db):
    await _put(db, "old", "old/a.txt", "old/sub/b.txt", "older/c.txt", "o_d/d.txt", "top.txt")
    moved = await db.move_sync_subtree("old", "new", "p")
    assert moved == 3
    assert await _paths(db) == ["new", "new/a.txt", "new/sub/b.txt", "o_d/d.txt", "older/c.txt", "top.txt"]
    kept = {e.path: e.remote_id for e in await db.get_all_entries("p")}
    assert kept["new/sub/b.txt"] == "id-old/sub/b.txt"  # remote ids survive the rename


async def test_moving_onto_a_tracked_path_changes_nothing(db):
    await _put(db, "old", "old/a.txt", "new/b.txt")
    with pytest.raises(ValueError):
        await db.move_sync_subtree("old", "new", "p")
    assert await _paths(db) == ["new/b.txt", "old", "old/a.txt"]


async def test_path_style_remote_ids_follow_the_folder(db):
    """Dropbox and Nextcloud ids are paths: a child's id must move with its folder."""
    for path, rid in [("old", "/old"), ("old/a.txt", "/old/a.txt"), ("old/sub/b.txt", "/old/sub/b.txt"),
                      ("other.txt", "/old-ish/other.txt")]:
        await db.upsert_sync_entry(SyncEntry(path=path, pair_id="p", remote_id=rid, state=FileState.SYNCED))
    await db.move_sync_subtree("old", "new", "p", old_remote_id="/old", new_remote_id="/new")
    ids = {e.path: e.remote_id for e in await db.get_all_entries("p")}
    assert ids == {"new": "/new", "new/a.txt": "/new/a.txt", "new/sub/b.txt": "/new/sub/b.txt",
                   "other.txt": "/old-ish/other.txt"}


async def test_opaque_remote_ids_are_left_alone(db):
    await _put(db, "old", "old/a.txt")
    await db.move_sync_subtree("old", "new", "p", old_remote_id="id-old", new_remote_id="id-old")
    ids = {e.path: e.remote_id for e in await db.get_all_entries("p")}
    assert ids == {"new": "id-old", "new/a.txt": "id-old/a.txt"}
