"""Folders and remote deletions changed while the daemon was stopped (#72).

Measured before the fix:
- a folder renamed while stopped stayed on the remote, empty, and was also
  created again locally, next to the renamed one;
- a file deleted on the remote while stopped was uploaded again.

Now an emptied folder is deleted on the remote, and on an ask_user pair a
file the remote no longer has is a question for a person, not an upload.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from cloud_drive_sync.config import Config, SyncConfig, SyncPair
from cloud_drive_sync.db.database import Database
from cloud_drive_sync.drive.mock_client import MockChangePoller, MockDriveClient, MockFileOperations
from cloud_drive_sync.sync.engine import SyncEngine
from tests.live_harness import QUIET, _until

pytestmark = pytest.mark.integration


@pytest.fixture
async def stopped_pair(tmp_path: Path):
    local, remote = tmp_path / "local", tmp_path / "remote"
    (local / "projects").mkdir(parents=True)
    remote.mkdir()
    (local / "projects" / "a.txt").write_text("a")
    (local / "projects" / "b.txt").write_text("b")
    (local / "top.txt").write_text("top")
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
    engines: list[SyncEngine] = []

    async def start() -> SyncEngine:
        e = SyncEngine(config, db, client, file_ops=ops, change_poller=poller)
        engines.append(e)
        await e.start()
        await _until(lambda: "pair_0" in e._pairs and e._pairs["pair_0"].continuous_started, "never started")
        await asyncio.sleep(0.5)
        return e

    first = await start()
    await _until(lambda: (remote / "a.txt").exists() and (remote / "top.txt").exists(), "first sync")
    await first.stop()
    yield {"local": local, "remote": remote, "client": client, "db": db, "start": start, "config": config}
    for e in engines[1:]:
        await e.stop()
    await db.close()


def _live(client, name):
    return [m for m in client._files.values() if m.get("name") == name and not m.get("trashed")]


def _stored_paths(entries) -> set[str]:
    return {e.path for e in entries}


async def test_a_folder_renamed_while_stopped_leaves_no_empty_folder_on_either_side(stopped_pair):
    s = stopped_pair
    (s["local"] / "projects").rename(s["local"] / "work")

    await s["start"]()

    await _until(lambda: not _live(s["client"], "projects"), "the emptied remote folder was not deleted")
    await asyncio.sleep(QUIET)
    assert not (s["local"] / "projects").exists(), "the old folder was created again locally"
    assert len(_live(s["client"], "work")) == 1
    assert {m["name"] for m in s["client"]._files.values() if not m.get("trashed")} >= {"a.txt", "b.txt"}
    stored = _stored_paths(await s["db"].get_all_entries("pair_0"))
    assert "projects" not in stored and {"work/a.txt", "work/b.txt"} <= stored


async def test_a_folder_deleted_locally_while_stopped_is_deleted_on_the_remote(stopped_pair):
    s = stopped_pair
    for f in ("a.txt", "b.txt"):
        (s["local"] / "projects" / f).unlink()
    (s["local"] / "projects").rmdir()

    await s["start"]()

    await _until(lambda: not _live(s["client"], "projects"), "the remote folder was not deleted")
    assert not (s["local"] / "projects").exists()


async def test_a_folder_that_still_holds_a_remote_file_is_kept(stopped_pair):
    """Something on the remote the daemon never saw: the folder stays, and it comes down."""
    s = stopped_pair
    [folder] = _live(s["client"], "projects")
    src = s["local"].parent / "claude-test-new.txt"
    src.write_text("new on the remote")
    await s["client"].create_file("new.txt", folder["id"], content_path=str(src))
    for f in ("a.txt", "b.txt"):
        (s["local"] / "projects" / f).unlink()
    (s["local"] / "projects").rmdir()

    await s["start"]()

    await _until(lambda: (s["local"] / "projects" / "new.txt").exists(), "the remote file was not downloaded")
    assert len(_live(s["client"], "projects")) == 1


async def test_with_keep_both_a_file_deleted_remotely_is_uploaded_again_as_before(stopped_pair):
    s = stopped_pair
    [meta] = _live(s["client"], "top.txt")
    await s["client"].trash_file(meta["id"])

    await s["start"]()

    await _until(lambda: len(_live(s["client"], "top.txt")) == 1, "the file was not uploaded again")
    assert await s["db"].get_unresolved_conflicts() == []


async def _ask_user_remote_deletion(s):
    s["config"].sync.conflict_strategy = "ask_user"
    [meta] = _live(s["client"], "top.txt")
    await s["client"].trash_file(meta["id"])
    engine = await s["start"]()
    await asyncio.sleep(1.0)
    conflicts = await s["db"].get_unresolved_conflicts()
    return engine, conflicts


async def test_with_ask_user_a_file_deleted_remotely_is_asked_about(stopped_pair):
    s = stopped_pair
    _, conflicts = await _ask_user_remote_deletion(s)

    assert [(c.path, c.kind) for c in conflicts] == [("top.txt", "deleted_remotely")]
    await asyncio.sleep(QUIET)
    assert _live(s["client"], "top.txt") == [], "it was uploaded again before anyone answered"
    assert (s["local"] / "top.txt").exists()


async def test_keep_uploads_it_again_and_a_restart_asks_nothing(stopped_pair):
    s = stopped_pair
    engine, [c] = await _ask_user_remote_deletion(s)

    result = await engine.resolve_conflict(c.id, "keep_local")

    assert result["status"] == "resolved", result
    assert len(_live(s["client"], "top.txt")) == 1
    await engine.stop()
    await s["start"]()
    await asyncio.sleep(1.0)
    assert await s["db"].get_unresolved_conflicts() == []
    assert len(_live(s["client"], "top.txt")) == 1


async def test_delete_removes_it_locally_and_a_restart_asks_nothing(stopped_pair):
    s = stopped_pair
    engine, [c] = await _ask_user_remote_deletion(s)

    result = await engine.resolve_conflict(c.id, "keep_remote")

    assert result["status"] == "resolved", result
    assert not (s["local"] / "top.txt").exists()
    await engine.stop()
    await s["start"]()
    await asyncio.sleep(1.0)
    assert await s["db"].get_unresolved_conflicts() == []
    assert _live(s["client"], "top.txt") == []
    assert not (s["local"] / "top.txt").exists()


async def test_delete_is_refused_when_the_local_file_changed_after_the_question(stopped_pair):
    s = stopped_pair
    engine, [c] = await _ask_user_remote_deletion(s)
    (s["local"] / "top.txt").write_text("edited after the question")

    result = await engine.resolve_conflict(c.id, "keep_remote")

    assert result["status"] == "failed"
    assert (s["local"] / "top.txt").read_text() == "edited after the question"


async def test_nothing_is_asked_under_a_remote_folder_the_listing_could_not_read(stopped_pair):
    """Nextcloud skips a subfolder that answers 404 and returns the rest."""
    s = stopped_pair
    s["config"].sync.conflict_strategy = "ask_user"
    for name in ("a.txt", "b.txt"):
        [meta] = _live(s["client"], name)
        await s["client"].trash_file(meta["id"])
    s["client"].last_listing_incomplete = {"projects"}
    real = s["client"].list_all_recursive

    async def keep_marker(*a, **k):
        result = await real(*a, **k)
        s["client"].last_listing_incomplete = {"projects"}
        return result

    s["client"].list_all_recursive = keep_marker

    await s["start"]()
    await asyncio.sleep(QUIET)

    assert await s["db"].get_unresolved_conflicts() == []
    assert (s["local"] / "projects" / "a.txt").exists() and (s["local"] / "projects" / "b.txt").exists()
    assert not _live(s["client"], "a.txt"), "a file under an unreadable folder was uploaded again"


async def test_mcp_cannot_answer_delete_to_a_remote_deletion_question(stopped_pair):
    from cloud_drive_sync.ipc.handlers import RequestHandler
    from cloud_drive_sync.mcp import catalog

    s = stopped_pair
    engine, [c] = await _ask_user_remote_deletion(s)
    handler = RequestHandler(engine=engine, config=s["config"])
    handler._db = s["db"]

    with pytest.raises(RuntimeError, match="person's decision"):
        await catalog.dispatch(handler, "resolve_conflict", {"conflict_id": c.id, "resolution": "keep_remote"}, allow_writes=True)
    assert (s["local"] / "top.txt").exists()


async def test_a_v6_database_gains_the_conflict_kind(tmp_path: Path):
    """A database from v2.7.2 or earlier opens, and its conflicts read as content."""
    import sqlite3

    from tests.live_harness import _read  # noqa: F401  (keeps the import style)

    old = tmp_path / "v6.db"
    con = sqlite3.connect(old)
    con.executescript(
        "CREATE TABLE schema_version (version INTEGER NOT NULL);"
        "INSERT INTO schema_version VALUES (6);"
        "CREATE TABLE conflicts (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL, pair_id TEXT NOT NULL,"
        " local_md5 TEXT NOT NULL, remote_md5 TEXT NOT NULL, local_mtime REAL NOT NULL, remote_mtime REAL NOT NULL,"
        " detected_at TEXT NOT NULL, resolved INTEGER NOT NULL DEFAULT 0, resolution TEXT);"
        "INSERT INTO conflicts (path, pair_id, local_md5, remote_md5, local_mtime, remote_mtime, detected_at)"
        " VALUES ('old.txt', 'pair_0', 'a', 'b', 0, 0, '2026-01-01T00:00:00+00:00');"
    )
    con.commit()
    con.close()

    db = Database(old)
    await db.open()
    try:
        [c] = await db.get_unresolved_conflicts()
        assert (c.path, c.kind) == ("old.txt", "content")
    finally:
        await db.close()
    con = sqlite3.connect(old)
    assert con.execute("SELECT version FROM schema_version").fetchone()[0] == 7
    con.close()


async def _delete_remote_folder(s):
    [folder] = _live(s["client"], "projects")
    for name in ("a.txt", "b.txt"):
        [meta] = _live(s["client"], name)
        await s["client"].trash_file(meta["id"])
    await s["client"].trash_file(folder["id"])


async def test_with_keep_both_a_folder_deleted_remotely_is_created_again_with_its_files(stopped_pair):
    s = stopped_pair
    await _delete_remote_folder(s)

    await s["start"]()

    await _until(lambda: len(_live(s["client"], "projects")) == 1 and len(_live(s["client"], "a.txt")) == 1,
                 "the folder and its files were not uploaded again")


async def test_with_ask_user_a_folder_deleted_remotely_is_asked_about_file_by_file(stopped_pair):
    s = stopped_pair
    s["config"].sync.conflict_strategy = "ask_user"
    await _delete_remote_folder(s)

    await s["start"]()
    await asyncio.sleep(QUIET)

    asked = sorted((c.path, c.kind) for c in await s["db"].get_unresolved_conflicts())
    assert asked == [("projects/a.txt", "deleted_remotely"), ("projects/b.txt", "deleted_remotely")]
    assert _live(s["client"], "projects") == [], "the folder was created again before anyone answered"
    assert (s["local"] / "projects" / "a.txt").exists()
