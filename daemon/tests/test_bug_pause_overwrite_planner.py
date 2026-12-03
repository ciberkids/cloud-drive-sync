"""Planner and conflict-strategy side of #66.

A remote change used to be planned from stored hashes alone. When the engine had
missed a local edit (made while paused, refused by the delete fail-safe, lost by
the watcher), the stored base still said "local unchanged", so the remote version
was downloaded over the edit, or the file deleted. The engine now hashes the file
and passes ``local_md5`` when it differs from the base; these tests pin what the
planner and each strategy then do with it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cloud_drive_sync.config import Config, SyncPair
from cloud_drive_sync.db.database import Database
from cloud_drive_sync.db.models import SyncEntry
from cloud_drive_sync.sync.engine import PairStatus, SyncEngine, _remote_mtime
from cloud_drive_sync.sync.planner import (
    ActionType,
    apply_strategy_overrides,
    filter_actions_by_mode,
    plan_continuous_sync,
)

BASE = "aaa"


def _stored() -> dict[str, SyncEntry]:
    return {"a.txt": SyncEntry(path="a.txt", local_md5=BASE, remote_md5=BASE, remote_id="rid", pair_id="pair_0")}


def _remote_edit(local_md5: str | None = None) -> dict:
    change = {
        "path": "a.txt",
        "source": "remote",
        "deleted": False,
        "md5": "remote-new",
        "mtime": 0,
        "remote_id": "rid",
        "remote_info": {"id": "rid", "name": "a.txt", "md5Checksum": "remote-new", "modifiedTime": None},
    }
    if local_md5 is not None:
        change.update(local_md5=local_md5, local_mtime=1000.0, local_size=5)
    return change


def _remote_deletion(local_md5: str | None = None) -> dict:
    change = {"path": "a.txt", "source": "remote", "deleted": True, "md5": None, "mtime": 0, "remote_id": "rid"}
    if local_md5 is not None:
        change.update(local_md5=local_md5, local_mtime=1000.0, local_size=5)
    return change


def test_a_remote_edit_over_an_unsynced_local_edit_is_a_conflict():
    [action] = plan_continuous_sync([_remote_edit("local-new")], _stored())

    assert action.action == ActionType.CONFLICT
    # Everything a strategy needs to act on it, unlike the old bare CONFLICT.
    assert action.remote_info and action.remote_info["id"] == "rid"
    assert action.local_info and action.local_info.md5 == "local-new"
    assert action.stored_entry is not None


def test_a_remote_edit_with_the_local_copy_unchanged_still_downloads():
    [action] = plan_continuous_sync([_remote_edit()], _stored())
    assert action.action == ActionType.DOWNLOAD


def test_a_remote_deletion_of_an_unsynced_local_edit_reuploads_it():
    [action] = plan_continuous_sync([_remote_deletion("local-new")], _stored())

    assert action.action == ActionType.UPLOAD
    # A new remote file: the old id is in the remote trash.
    assert action.stored_entry is None


def test_a_remote_deletion_with_the_local_copy_unchanged_still_deletes_locally():
    [action] = plan_continuous_sync([_remote_deletion()], _stored())
    assert action.action == ActionType.DELETE_LOCAL


def test_local_wins_keeps_the_local_edit():
    actions = apply_strategy_overrides(plan_continuous_sync([_remote_edit("local-new")], _stored()), "local_wins")
    assert [a.action for a in actions] == [ActionType.UPLOAD]


def test_remote_wins_takes_the_remote_version_as_configured():
    """The user chose the remote as the source of truth; that is not a loss."""
    actions = apply_strategy_overrides(plan_continuous_sync([_remote_edit("local-new")], _stored()), "remote_wins")
    assert [a.action for a in actions] == [ActionType.DOWNLOAD]


def test_download_only_never_deletes_an_unsynced_local_edit():
    """The re-upload is dropped in download_only, so nothing at all happens."""
    actions = filter_actions_by_mode(plan_continuous_sync([_remote_deletion("local-new")], _stored()), "download_only")
    assert ActionType.DELETE_LOCAL not in [a.action for a in actions]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 0.0),
        ("", 0.0),
        ("not a date", 0.0),
        ("2026-12-03T10:00:00Z", datetime(2026, 12, 3, 10, tzinfo=UTC).timestamp()),
        ("2026-12-03T10:00:00+00:00", datetime(2026, 12, 3, 10, tzinfo=UTC).timestamp()),
    ],
)
def test_remote_mtime_is_parsed_or_unknown(value, expected):
    assert _remote_mtime({"modifiedTime": value}) == expected


@pytest.fixture
async def engine(tmp_path):
    db = Database(tmp_path / "state.db")
    await db.open()
    local = tmp_path / "local"
    local.mkdir()
    (local / "a.txt").write_text("local")
    pair = SyncPair(local_path=str(local), conflict_strategy="newest_wins")
    cfg = Config()
    cfg.sync.pairs = [pair]
    eng = SyncEngine(cfg, db)
    yield eng, PairStatus(pair=pair, pair_id="pair_0")
    await db.close()


async def test_newest_wins_takes_a_newer_remote_version(engine):
    """remote_mtime used to be passed as 0, so the local copy won every time."""
    eng, ps = engine
    change = _remote_edit("local-new")
    change["remote_info"]["modifiedTime"] = datetime.now(UTC).isoformat()  # newer than mtime 1000
    actions = plan_continuous_sync([change], _stored())

    resolved, held = await eng._resolve_conflicts(ps, actions)

    assert [a.action for a in resolved] == [ActionType.DOWNLOAD]
    assert held == []  # no executor on this pair, so nothing to hold


async def test_newest_wins_keeps_a_newer_local_version(engine):
    eng, ps = engine
    change = _remote_edit("local-new")
    change["local_mtime"] = datetime.now(UTC).timestamp()
    change["remote_info"]["modifiedTime"] = "2020-01-01T00:00:00Z"
    actions = plan_continuous_sync([change], _stored())

    resolved, _ = await eng._resolve_conflicts(ps, actions)

    assert [a.action for a in resolved] == [ActionType.UPLOAD]


async def test_ask_user_in_the_live_path_is_left_for_the_executor_to_mark(engine):
    eng, ps = engine
    ps.pair.conflict_strategy = "ask_user"
    actions = plan_continuous_sync([_remote_edit("local-new")], _stored())

    resolved, _ = await eng._resolve_conflicts(ps, actions, defer_ask_user=True)

    assert [a.action for a in resolved] == [ActionType.CONFLICT]


def test_download_only_takes_the_remote_edit():
    actions = filter_actions_by_mode(plan_continuous_sync([_remote_edit("local-new")], _stored()), "download_only")
    assert [a.action for a in actions] == [ActionType.DOWNLOAD]


def test_remote_wins_deletes_locally_what_the_remote_deleted():
    actions = apply_strategy_overrides(plan_continuous_sync([_remote_deletion("local-new")], _stored()), "remote_wins")
    assert [a.action for a in actions] == [ActionType.DELETE_LOCAL]
