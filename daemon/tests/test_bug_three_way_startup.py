"""The sync at startup is a three-way merge (#76).

It compared the local file with the remote one only, and used the stored base
just to spot local deletions. So, for changes made while the daemon was stopped:

- a file edited on one side was a conflict, not an upload or a download. With
  keep_both, a local edit went to a conflict copy and the old remote version was
  downloaded over the original name;
- a file deleted locally but edited remotely was deleted on the remote;
- for Dropbox, OneDrive and Box, a file present on both sides was never
  compared at all: the planner read md5Checksum, which they do not report.

The stored base now decides a one-sided change: each side is compared with its
own half of the base, like with like. Only when there is no base, or both sides
moved, are the two copies compared directly, by the provider's own algorithm.
"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest

from cloud_drive_sync.config import Config, SyncConfig, SyncPair
from cloud_drive_sync.db.database import Database
from cloud_drive_sync.db.models import FileState, SyncEntry
from cloud_drive_sync.drive.mock_client import MockChangePoller, MockDriveClient, MockFileOperations
from cloud_drive_sync.local.hasher import dropbox_content_hash, hashes_match
from cloud_drive_sync.local.scanner import LocalFileInfo
from cloud_drive_sync.sync.engine import SyncEngine
from cloud_drive_sync.sync.planner import ActionType, plan_initial_sync
from tests.live_harness import QUIET, _read, _until

# ── Planner ──────────────────────────────────────────────────────────

DRIVE = "md5Checksum"
DROPBOX = "content_hash"


def _local(md5: str) -> dict[str, LocalFileInfo]:
    return {"a.txt": LocalFileInfo(md5=md5, mtime=1.0, size=1)}


def _remote(field: str, value: str | None) -> list[dict]:
    return [{"id": "rid", "name": "a.txt", "relativePath": "a.txt", "mimeType": "text/plain", field: value}]


def _base(local_md5: str | None, remote_md5: str | None, **kw) -> dict[str, SyncEntry]:
    return {"a.txt": SyncEntry(path="a.txt", local_md5=local_md5, remote_md5=remote_md5, remote_id="rid",
                               state=kw.pop("state", FileState.SYNCED), pair_id="p", **kw)}


def _plan(local, remote, stored, field, **kw):
    [a] = [x for x in plan_initial_sync(local, remote, stored_entries=stored, hash_field=field, **kw) if x.path == "a.txt"]
    return a


@pytest.mark.parametrize(("field", "rv1"), [(DRIVE, "m1"), (DROPBOX, "ch1")])
def test_nothing_changed_plans_nothing(field, rv1):
    """The regression guard: an old database and an unchanged tree."""
    a = _plan(_local("m1"), _remote(field, rv1), _base("m1", rv1), field)
    assert a.action == ActionType.NOOP


@pytest.mark.parametrize(("field", "rv1"), [(DRIVE, "m1"), (DROPBOX, "ch1")])
def test_a_local_only_edit_uploads_over_the_same_remote_file(field, rv1):
    a = _plan(_local("m2"), _remote(field, rv1), _base("m1", rv1), field)
    assert a.action == ActionType.UPLOAD
    assert a.stored_entry is not None, "without the entry the upload creates a second remote file"


@pytest.mark.parametrize(("field", "rv1", "rv2"), [(DRIVE, "m1", "m9"), (DROPBOX, "ch1", "ch9")])
def test_a_remote_only_edit_downloads(field, rv1, rv2):
    a = _plan(_local("m1"), _remote(field, rv2), _base("m1", rv1), field)
    assert a.action == ActionType.DOWNLOAD


@pytest.mark.parametrize(("field", "rv1", "rv2"), [(DRIVE, "m1", "m9"), (DROPBOX, "ch1", "ch9")])
def test_both_edited_is_a_conflict_unless_the_content_is_the_same(field, rv1, rv2):
    differ = _plan(_local("m2"), _remote(field, rv2), _base("m1", rv1), field, same_content={"a.txt": False})
    same = _plan(_local("m2"), _remote(field, rv2), _base("m1", rv1), field, same_content={"a.txt": True})
    assert differ.action == ActionType.CONFLICT
    assert same.action == ActionType.NOOP


def test_without_a_base_the_content_decides():
    assert _plan(_local("m1"), _remote(DROPBOX, "ch1"), None, DROPBOX, same_content={"a.txt": True}).action == ActionType.NOOP
    assert _plan(_local("m1"), _remote(DROPBOX, "ch1"), None, DROPBOX, same_content={"a.txt": False}).action == ActionType.CONFLICT


def test_without_a_base_or_a_content_check_a_non_md5_provider_plans_a_conflict():
    """Unknown is not "in sync": the conflict strategy then keeps both."""
    assert _plan(_local("m1"), _remote(DROPBOX, "ch1"), None, DROPBOX).action == ActionType.CONFLICT


def test_an_entry_without_a_remote_hash_is_decided_by_content():
    """Entries the old live download path wrote for Dropbox have remote_md5 = None."""
    a = _plan(_local("m1"), _remote(DROPBOX, "ch1"), _base("m1", None), DROPBOX, same_content={"a.txt": True})
    assert a.action == ActionType.NOOP


def test_a_dropbox_file_on_both_sides_is_compared_at_all():
    """It used to be skipped: the planner looked for md5Checksum and found none."""
    a = _plan(_local("m2"), _remote(DROPBOX, "ch1"), _base("m1", "ch1"), DROPBOX)
    assert a.action == ActionType.UPLOAD


def _remote_only(field: str, value: str) -> list[dict]:
    # Another file keeps the local tree non-empty, as the planner requires
    # before it reads a missing file as a local deletion.
    return _remote(field, value)


def test_deleted_locally_and_edited_remotely_keeps_the_remote_edit():
    local = {"other.txt": LocalFileInfo(md5="o", mtime=1.0, size=1)}
    a = _plan(local, _remote_only(DROPBOX, "ch9"), _base("m1", "ch1"), DROPBOX)
    assert a.action == ActionType.DOWNLOAD


def test_deleted_locally_and_unchanged_remotely_is_deleted_on_the_remote():
    local = {"other.txt": LocalFileInfo(md5="o", mtime=1.0, size=1)}
    a = _plan(local, _remote_only(DROPBOX, "ch1"), _base("m1", "ch1"), DROPBOX)
    assert a.action == ActionType.DELETE_REMOTE


def test_an_ask_user_conflict_waits():
    a = _plan(_local("m2"), _remote(DRIVE, "m9"), _base("m1", "m1", state=FileState.CONFLICT), DRIVE, hold_conflicts=True)
    assert a.action == ActionType.NOOP


def test_quickxor_is_compared_across_encodings():
    """OneDrive reports quickXorHash in base64; the local hasher returns hex."""
    digest = bytes(range(20))
    assert hashes_match("quickxor", digest.hex(), base64.b64encode(digest).decode())
    assert not hashes_match("quickxor", digest.hex(), base64.b64encode(bytes(20)).decode())
    assert hashes_match("md5", "ABC", "abc")
    assert not hashes_match("md5", "abc", None)


# ── Engine, across a restart ─────────────────────────────────────────


class RealContentHashClient(MockDriveClient):
    """Reports Dropbox's real content_hash of each file's bytes, and no md5."""

    hash_field = DROPBOX
    hash_algorithm = "content_hash"

    async def _decorate(self, meta: dict) -> dict:
        out = dict(meta)
        path = meta.get("_local_path")
        out[DROPBOX] = await dropbox_content_hash(Path(path)) if path and Path(path).is_file() else None
        out.pop("md5Checksum", None)
        return out

    async def list_all_recursive(self, *args, **kwargs):
        return [await self._decorate(m) for m in await super().list_all_recursive(*args, **kwargs)]

    async def get_file(self, file_id):
        return await self._decorate(await super().get_file(file_id))

    async def create_file(self, *args, **kwargs):
        return await self._decorate(await super().create_file(*args, **kwargs))

    async def update_file(self, *args, **kwargs):
        return await self._decorate(await super().update_file(*args, **kwargs))


class RealContentHashPoller(MockChangePoller):
    async def poll_changes(self, page_token):
        changes, token = await super().poll_changes(page_token)
        for c in changes:
            meta = self._client._files.get(c.file_id, {})
            path = meta.get("_local_path")
            c.md5 = await dropbox_content_hash(Path(path)) if path and Path(path).is_file() else None
        return changes, token


@pytest.fixture(params=["drive", "dropbox"])
async def restartable(request, tmp_path: Path):
    local, remote = tmp_path / "local", tmp_path / "remote"
    local.mkdir()
    remote.mkdir()
    (local / "doc.txt").write_text("v1")
    (local / "keep.txt").write_text("unchanged")

    config = Config()
    config.sync = SyncConfig(
        poll_interval=1, conflict_strategy="keep_both", debounce_delay=0.2,
        pairs=[SyncPair(local_path=str(local), remote_folder_id="root", enabled=True)],
    )
    db = Database(tmp_path / "state.db")
    await db.open()
    if request.param == "drive":
        client = MockDriveClient(remote)
        poller = MockChangePoller(client)
    else:
        client = RealContentHashClient(remote)
        poller = RealContentHashPoller(client)
    ops = MockFileOperations(client)
    calls: dict[str, list[str]] = {"up": [], "down": []}
    real_up, real_down = ops.upload_file, ops.download_file

    async def up(local_path, *a, **k):
        calls["up"].append(Path(local_path).name)
        return await real_up(local_path, *a, **k)

    async def down(remote_id, local_path, *a, **k):
        calls["down"].append(Path(local_path).name)
        return await real_down(remote_id, local_path, *a, **k)

    ops.upload_file, ops.download_file = up, down  # type: ignore[method-assign]

    async def start() -> SyncEngine:
        engine = SyncEngine(config, db, client, file_ops=ops, change_poller=poller)
        await engine.start()
        await _until(lambda: "pair_0" in engine._pairs and engine._pairs["pair_0"].continuous_started,
                     "the initial sync never finished")
        await asyncio.sleep(0.5)
        return engine

    first = await start()
    await _until(lambda: _read(remote / "doc.txt") == "v1", "the first sync never uploaded")
    await first.stop()
    calls["up"].clear()
    calls["down"].clear()

    async def remote_edit(name: str, text: str) -> None:
        fid = next(f for f, m in client._files.items() if m.get("name") == name and not m.get("trashed"))
        src = tmp_path / f"claude-test-remote-edit-{name}"
        src.write_text(text)
        await client.update_file(fid, content_path=str(src))

    engines: list[SyncEngine] = []

    async def restart() -> SyncEngine:
        engines.append(await start())
        return engines[-1]

    yield {"local": local, "remote": remote, "calls": calls, "restart": restart, "remote_edit": remote_edit, "db": db}
    for e in engines:
        await e.stop()
    await db.close()


def _copies(local: Path) -> list[str]:
    return [p.name for p in local.iterdir() if "_conflict_" in p.name]


async def test_a_restart_with_nothing_changed_transfers_nothing(restartable):
    await restartable["restart"]()
    await asyncio.sleep(QUIET)
    assert restartable["calls"] == {"up": [], "down": []}
    assert _copies(restartable["local"]) == []


async def test_an_edit_made_while_stopped_is_uploaded_not_a_conflict(restartable):
    (restartable["local"] / "doc.txt").write_text("v2 local, while stopped")

    await restartable["restart"]()

    await _until(lambda: _read(restartable["remote"] / "doc.txt") == "v2 local, while stopped",
                 "the edit made while stopped was never uploaded")
    assert _copies(restartable["local"]) == [], "a one-sided edit became a conflict"
    assert restartable["calls"]["down"] == [], "the old remote version was downloaded"


async def test_a_remote_edit_made_while_stopped_is_downloaded_not_a_conflict(restartable):
    await restartable["remote_edit"]("doc.txt", "v2 remote, while stopped")

    await restartable["restart"]()

    await _until(lambda: _read(restartable["local"] / "doc.txt") == "v2 remote, while stopped",
                 "the remote edit made while stopped was never downloaded")
    assert _copies(restartable["local"]) == []
    assert "doc.txt" not in restartable["calls"]["up"]


async def test_a_local_delete_does_not_trash_a_remote_edit_made_meanwhile(restartable):
    (restartable["local"] / "doc.txt").unlink()
    await restartable["remote_edit"]("doc.txt", "v2 remote, while stopped")

    await restartable["restart"]()

    await _until(lambda: _read(restartable["local"] / "doc.txt") == "v2 remote, while stopped",
                 "the remote edit was deleted instead of downloaded")
    assert _read(restartable["remote"] / "doc.txt") == "v2 remote, while stopped"


async def _mark_conflict_as_v271_did(db, path: str) -> None:
    """Before #89, a live edit on Dropbox, OneDrive and Box only set this state."""
    entry = await db.get_sync_entry(path, "pair_0")
    entry.state = FileState.CONFLICT
    await db.upsert_sync_entry(entry)


async def test_an_upgrade_from_v271_uploads_an_edit_its_live_bug_only_marked(restartable):
    """The first start after the upgrade must not turn the stale mark into a conflict.

    With keep_both that copied the edit aside and downloaded the old remote
    version over the original name; with remote_wins the edit was lost.
    """
    (restartable["local"] / "doc.txt").write_text("edited under v2.7.1")
    await _mark_conflict_as_v271_did(restartable["db"], "doc.txt")

    await restartable["restart"]()

    await _until(lambda: _read(restartable["remote"] / "doc.txt") == "edited under v2.7.1",
                 "the edit was not uploaded")
    assert _read(restartable["local"] / "doc.txt") == "edited under v2.7.1"
    assert _copies(restartable["local"]) == [], "a stale mark became a conflict copy"
    entry = await restartable["db"].get_sync_entry("doc.txt", "pair_0")
    assert entry.state == FileState.SYNCED, "the stale mark was not repaired"


async def test_after_the_upgrade_a_stale_mark_does_not_turn_the_next_live_edit_into_a_conflict(restartable):
    await _mark_conflict_as_v271_did(restartable["db"], "keep.txt")
    await restartable["restart"]()
    await asyncio.sleep(1.0)

    (restartable["local"] / "keep.txt").write_text("edited live")

    await _until(lambda: _read(restartable["remote"] / "keep.txt") == "edited live",
                 "a live edit on a stale-marked file was not uploaded")
    assert _copies(restartable["local"]) == []


async def test_on_an_ask_user_pair_a_stale_mark_is_recorded_not_hidden(restartable, monkeypatch):
    """Held with no record, the file would stay out of sync with nothing to answer."""
    await _mark_conflict_as_v271_did(restartable["db"], "keep.txt")
    from cloud_drive_sync.sync import engine as engine_module

    real_init = engine_module.SyncEngine.__init__

    def ask_user_init(self, config, *a, **k):
        config.sync.conflict_strategy = "ask_user"
        real_init(self, config, *a, **k)

    monkeypatch.setattr(engine_module.SyncEngine, "__init__", ask_user_init)
    await restartable["restart"]()

    recorded = [c.path for c in await restartable["db"].get_unresolved_conflicts()]
    assert recorded == ["keep.txt"]
