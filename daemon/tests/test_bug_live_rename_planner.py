"""Planner guards that a live local rename depends on.

Before these, a rename made while the daemon ran never reached the planner, so
three gaps around MOVE were unreachable in practice. Once renames are planned
they are not.
"""

from __future__ import annotations

from cloud_drive_sync.db.models import FileState, SyncEntry
from cloud_drive_sync.local.scanner import LocalFileInfo
from cloud_drive_sync.sync.planner import (
    ActionType,
    SyncAction,
    apply_strategy_overrides,
    detect_moves,
    filter_actions_by_mode,
    plan_continuous_sync,
)


def _entry(path: str, md5: str | None, remote_id: str = "r") -> SyncEntry:
    return SyncEntry(path=path, local_md5=md5, remote_md5=md5, remote_id=remote_id, state=FileState.SYNCED)


def _move(is_directory: bool = False) -> SyncAction:
    return SyncAction(
        ActionType.MOVE, "old", dest_path="new", stored_entry=_entry("old", None), is_directory=is_directory
    )


def test_download_only_does_not_push_a_local_rename():
    assert filter_actions_by_mode([_move()], "download_only") == []


def test_upload_only_and_two_way_keep_a_local_rename():
    assert [a.action for a in filter_actions_by_mode([_move()], "upload_only")] == [ActionType.MOVE]
    assert [a.action for a in filter_actions_by_mode([_move()], "two_way")] == [ActionType.MOVE]


def test_remote_wins_never_turns_a_folder_rename_into_a_local_delete():
    """Undoing a file rename is DELETE_LOCAL(dest) + DOWNLOAD(src). For a folder that
    is rmtree of the renamed folder plus a download of a folder id, which cannot work."""
    actions = apply_strategy_overrides([_move(is_directory=True)], "remote_wins")
    assert not any(a.action == ActionType.DELETE_LOCAL for a in actions), actions
    assert not any(a.action == ActionType.DOWNLOAD for a in actions), actions


def test_remote_wins_still_undoes_a_file_rename():
    actions = apply_strategy_overrides([_move()], "remote_wins")
    assert [a.action for a in actions] == [ActionType.DELETE_LOCAL, ActionType.DOWNLOAD]


def test_renaming_over_a_tracked_file_is_not_collapsed_into_a_move():
    """`mv b.txt a.txt` where a.txt is tracked: b's remote copy must go and a's be
    updated. As a MOVE, b would be renamed to a beside the existing a, orphaning it."""
    stored = {"a.txt": _entry("a.txt", "old-a", "id-a"), "b.txt": _entry("b.txt", "bbb", "id-b")}
    changes = [
        {"path": "b.txt", "source": "local", "deleted": True, "md5": None, "mtime": 0},
        {"path": "a.txt", "source": "local", "deleted": False, "md5": "bbb", "mtime": 1},
    ]
    actions = plan_continuous_sync(changes, stored)
    kinds = sorted(a.action.value for a in actions)
    assert "move" not in kinds, actions
    assert kinds == ["delete_remote", "upload"], actions


def test_a_rename_to_a_new_name_still_collapses_into_a_move():
    actions = detect_moves([
        SyncAction(ActionType.DELETE_REMOTE, "b.txt", stored_entry=_entry("b.txt", "bbb")),
        SyncAction(ActionType.UPLOAD, "c.txt", local_info=LocalFileInfo(md5="bbb", mtime=1, size=3)),
    ])
    assert [(a.action, a.path, a.dest_path) for a in actions] == [(ActionType.MOVE, "b.txt", "c.txt")]
