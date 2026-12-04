"""Live sync with a provider whose hash is not MD5 (Dropbox, OneDrive, Box).

The stored entry holds the local file's MD5 in ``local_md5`` and the provider's
own hash (content_hash, quickXorHash, sha1) in ``remote_md5``. The live planner
read "the base already diverged" from ``local_md5 != remote_md5``, which for
these providers is always true. So every live edit planned a CONFLICT: a local
edit was only marked and never uploaded, and a remote edit left a conflict copy
behind. The live remote path also stored the provider's hash under
``md5Checksum``, so a download recorded no remote hash at all.

The fake below gives the mock a Dropbox-style hash that differs from the MD5,
everywhere the real clients report one.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from cloud_drive_sync.config import Config, SyncConfig, SyncPair
from cloud_drive_sync.db.database import Database
from cloud_drive_sync.db.models import FileState, SyncEntry
from cloud_drive_sync.drive.mock_client import MockChangePoller, MockDriveClient, MockFileOperations
from cloud_drive_sync.sync.engine import SyncEngine
from cloud_drive_sync.sync.planner import ActionType, plan_continuous_sync
from tests.live_harness import QUIET, _read, _until

pytestmark = pytest.mark.integration


def _ch(md5: str | None) -> str | None:
    return f"ch-{md5}" if md5 else None


def _with_hash(meta: dict) -> dict:
    return {**meta, "content_hash": _ch(meta.get("md5Checksum"))}


class ContentHashClient(MockDriveClient):
    hash_field = "content_hash"
    hash_algorithm = "content_hash"

    async def list_all_recursive(self, *args, **kwargs):
        return [_with_hash(m) for m in await super().list_all_recursive(*args, **kwargs)]

    async def get_file(self, file_id):
        return _with_hash(await super().get_file(file_id))

    async def create_file(self, *args, **kwargs):
        return _with_hash(await super().create_file(*args, **kwargs))

    async def update_file(self, *args, **kwargs):
        return _with_hash(await super().update_file(*args, **kwargs))

    async def move_file(self, *args, **kwargs):
        return _with_hash(await super().move_file(*args, **kwargs))


class ContentHashPoller(MockChangePoller):
    async def poll_changes(self, page_token):
        changes, token = await super().poll_changes(page_token)
        for c in changes:
            c.md5 = _ch(c.md5)
        return changes, token


@pytest.fixture
async def dropbox_like(tmp_path: Path):
    local, remote = tmp_path / "local", tmp_path / "remote"
    local.mkdir()
    remote.mkdir()
    (local / "doc.txt").write_text("v1")

    config = Config()
    config.sync = SyncConfig(
        poll_interval=1,
        conflict_strategy="keep_both",
        debounce_delay=0.2,
        pairs=[SyncPair(local_path=str(local), remote_folder_id="root", enabled=True)],
    )
    db = Database(tmp_path / "state.db")
    await db.open()
    client = ContentHashClient(remote)
    ops = MockFileOperations(client)
    uploads: list[str] = []
    real_upload = ops.upload_file

    async def counting_upload(local_path, *args, **kwargs):
        uploads.append(Path(local_path).name)
        return await real_upload(local_path, *args, **kwargs)

    ops.upload_file = counting_upload  # type: ignore[method-assign]
    engine = SyncEngine(config, db, client, file_ops=ops, change_poller=ContentHashPoller(client))
    await engine.start()
    try:
        await _until(lambda: _read(remote / "doc.txt") == "v1", "the initial upload never happened")
        await asyncio.sleep(1.0)
        entry = await db.get_sync_entry("doc.txt", "pair_0")
        assert entry and entry.remote_md5 and entry.remote_md5.startswith("ch-"), entry
        uploads.clear()
        yield local, remote, uploads, db
    finally:
        await engine.stop()
        await db.close()


def _conflict_copies(local: Path) -> list[str]:
    return [p.name for p in local.iterdir() if "_conflict_" in p.name]


async def test_a_local_edit_is_uploaded(dropbox_like):
    local, remote, uploads, _ = dropbox_like

    (local / "doc.txt").write_text("v2 local")

    await _until(lambda: _read(remote / "doc.txt") == "v2 local", "the local edit was never uploaded")
    assert _conflict_copies(local) == []


async def test_a_remote_edit_is_downloaded_without_a_conflict_copy(dropbox_like):
    local, remote, _, _ = dropbox_like

    (remote / "doc.txt").write_text("v2 remote")

    await _until(lambda: _read(local / "doc.txt") == "v2 remote", "the remote edit was never downloaded")
    await asyncio.sleep(QUIET)
    assert _conflict_copies(local) == [], "a one-sided remote edit was handled as a conflict"


async def test_a_download_records_the_provider_hash_so_the_next_edit_uploads(dropbox_like):
    local, remote, _, db = dropbox_like

    (remote / "doc.txt").write_text("v2 remote")
    await _until(lambda: _read(local / "doc.txt") == "v2 remote", "the remote edit was never downloaded")
    await asyncio.sleep(1.5)
    entry = await db.get_sync_entry("doc.txt", "pair_0")
    assert entry.remote_md5 and entry.remote_md5.startswith("ch-"), f"no provider hash stored: {entry.remote_md5!r}"

    (local / "doc.txt").write_text("v3 local")
    await _until(lambda: _read(remote / "doc.txt") == "v3 local", "the edit after a download was never uploaded")


# ── Planner ──────────────────────────────────────────────────────────


def _stored(**kw) -> dict[str, SyncEntry]:
    base = {"path": "a.txt", "local_md5": "md5-v1", "remote_md5": "ch-v1", "remote_id": "id:1",
            "state": FileState.SYNCED, "pair_id": "p"}
    return {"a.txt": SyncEntry(**{**base, **kw})}


LOCAL_EDIT = {"path": "a.txt", "source": "local", "deleted": False, "md5": "md5-v2", "mtime": 1}
REMOTE_EDIT = {"path": "a.txt", "source": "remote", "deleted": False, "md5": "ch-v2", "mtime": 0,
               "remote_id": "id:1", "remote_info": {"id": "id:1", "content_hash": "ch-v2"}}


def test_planner_uploads_a_local_edit_when_hashes_are_not_comparable():
    [a] = plan_continuous_sync([LOCAL_EDIT], _stored(), comparable_hashes=False)
    assert a.action == ActionType.UPLOAD


def test_planner_downloads_a_remote_edit_when_hashes_are_not_comparable():
    [a] = plan_continuous_sync([REMOTE_EDIT], _stored(), comparable_hashes=False)
    assert a.action == ActionType.DOWNLOAD


def test_planner_still_finds_a_real_conflict_when_hashes_are_not_comparable():
    both = {**REMOTE_EDIT, "local_md5": "md5-v2"}
    [a] = plan_continuous_sync([both], _stored(), comparable_hashes=False)
    assert a.action == ActionType.CONFLICT


def test_a_stale_conflict_mark_is_not_divergence():
    """Up to v2.7.1 this bug set the mark on every live edit. Taken as divergence,
    the first edit after an upgrade became a conflict; ask_user pairs are held
    before this point instead."""
    [a] = plan_continuous_sync([LOCAL_EDIT], _stored(state=FileState.CONFLICT), comparable_hashes=False)
    assert a.action == ActionType.UPLOAD


def test_an_ask_user_pair_still_holds_a_marked_entry():
    [a] = plan_continuous_sync([LOCAL_EDIT], _stored(state=FileState.CONFLICT), comparable_hashes=False,
                               hold_conflicts=True)
    assert a.action == ActionType.NOOP


def test_md5_providers_keep_the_base_mismatch_check():
    """Drive and Nextcloud store one hash type, so a mismatched base is real."""
    stored = _stored(local_md5="m1", remote_md5="m-other")
    [a] = plan_continuous_sync([{**LOCAL_EDIT, "md5": "m2"}], stored)
    assert a.action == ActionType.CONFLICT


def test_an_entry_without_a_remote_hash_still_uploads_a_local_edit():
    """Entries the old live download path wrote have remote_md5 = None."""
    [a] = plan_continuous_sync([LOCAL_EDIT], _stored(remote_md5=None), comparable_hashes=False)
    assert a.action == ActionType.UPLOAD


def test_an_exported_native_doc_without_a_remote_hash_is_still_left_alone():
    """A Google Doc has no md5; its local export must not be uploaded over it."""
    stored = _stored(remote_md5=None, remote_native_mime="application/vnd.google-apps.document")
    [a] = plan_continuous_sync([LOCAL_EDIT], stored)
    assert a.action == ActionType.NOOP
