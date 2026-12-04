"""Shared helpers for the live-path tests: an engine whose watcher is running.

The fixtures that build one (``dirs``, ``running``) are in conftest.py, so any
test file can request them without importing a fixture by name.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from cloud_drive_sync.db.database import Database
from cloud_drive_sync.drive.mock_client import MockDriveClient, MockFileOperations
from cloud_drive_sync.sync.engine import SyncEngine

DEADLINE = 15.0  # generous: Windows runners are slow, and the watcher, debounce and poll add up
QUIET = 3.0  # how long "nothing more happens" has to hold


@dataclass
class Live:
    local: Path
    remote: Path
    client: MockDriveClient
    db: Database
    engine: SyncEngine | None = None
    ops: MockFileOperations | None = None
    uploads: list[str] = field(default_factory=list)
    remote_deletes: list[str] = field(default_factory=list)

    def live_files(self) -> dict[str, dict]:
        """Non-trashed mock entries by name (the mock is flat: names are unique here)."""
        return {m["name"]: m for m in self.client._files.values() if not m.get("trashed")}

    def id_of(self, name: str) -> str | None:
        meta = self.live_files().get(name)
        return meta["id"] if meta else None

    async def stored(self) -> dict[str, str | None]:
        return {e.path: e.remote_id for e in await self.db.get_all_entries("pair_0")}


async def _until(condition: Callable[[], bool], message: str, deadline: float = DEADLINE) -> None:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if condition():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(message)


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def _conflict_copies(local: Path, stem: str) -> dict[str, str | None]:
    return {p.name: _read(p) for p in local.iterdir() if p.name.startswith(f"{stem}_conflict_")}
