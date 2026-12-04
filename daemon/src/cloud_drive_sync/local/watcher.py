"""Filesystem watcher using watchdog with debounced event queueing."""

from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from watchdog.events import (
    DirCreatedEvent,
    DirDeletedEvent,
    DirMovedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer

from cloud_drive_sync.util.logging import get_logger

log = get_logger("local.watcher")

# How long a watchdog emitter may hold events before handing them over.
#
# From watchdog 7 the Windows emitter (ReadDirectoryChangesW) waits for the first
# buffer, then keeps collecting for this long before it hands the batch over. At
# watchdog's default of 1.0 s, every local change on Windows reached the debounce
# loop a full second late, on top of ``debounce_delay``. inotify and FSEvents hand
# events over as soon as they are read, so they are unaffected. The timeout is
# kept at the default there: on the polling fallback it is the rescan interval,
# and a short one would rescan the whole tree several times a second.
#
# Do not go near zero: the window is also what keeps the two halves of a
# case-only rename in one batch.
_WINDOWS_EMITTER_TIMEOUT = 0.1


class ChangeType(Enum):
    CREATED = "created"
    MODIFIED = "modified"
    DELETED = "deleted"
    MOVED = "moved"


@dataclass
class LocalChange:
    """A debounced local filesystem change."""

    change_type: ChangeType
    path: str
    is_directory: bool = False
    dest_path: str | None = None  # For moves


def is_excluded(rel: str, ignore_hidden: bool, ignore_patterns: list[str]) -> bool:
    """Whether a POSIX relative path is outside the sync, by the pair's filters."""
    if ignore_hidden and any(part.startswith(".") for part in rel.split("/")):
        return True
    if ignore_patterns:
        from cloud_drive_sync.local.scanner import _is_ignored

        if _is_ignored(rel, ignore_patterns):
            return True
    return False


@dataclass
class _PendingEvent:
    change: LocalChange
    timestamp: float = field(default_factory=time.monotonic)


class _EventHandler(FileSystemEventHandler):
    """Watchdog handler that feeds events into an asyncio queue."""

    def __init__(self, root: Path, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue, ignore_hidden: bool = False, ignore_patterns: list[str] | None = None) -> None:
        super().__init__()
        self._root = root
        self._loop = loop
        self._queue = queue
        self._ignore_hidden = ignore_hidden
        self._ignore_patterns = ignore_patterns or []
        self._recent_folder_moves: list[tuple[str, str, float]] = []

    # How long a folder move suppresses the per-child move events watchdog
    # synthesizes for it. They are queued right after the folder's own event.
    _SUBTREE_MOVE_WINDOW = 5.0

    def _rel(self, path: str) -> str:
        # POSIX separators on every platform: the database keys and the scanner
        # use as_posix(), so a native "dir\\file" on Windows never matched one.
        try:
            return Path(path).relative_to(self._root).as_posix()
        except ValueError:
            return Path(path).as_posix()

    def _ignored(self, rel: str) -> bool:
        return is_excluded(rel, self._ignore_hidden, self._ignore_patterns)

    def _enqueue(self, change: LocalChange) -> None:
        if self._ignored(change.path):
            return
        self._put(change)

    def _put(self, change: LocalChange) -> None:
        self._loop.call_soon_threadsafe(self._queue.put_nowait, change)

    def on_created(self, event: FileCreatedEvent | DirCreatedEvent) -> None:
        self._enqueue(
            LocalChange(ChangeType.CREATED, self._rel(event.src_path), event.is_directory)
        )

    def on_modified(self, event: FileModifiedEvent) -> None:
        if event.is_directory:
            return
        self._enqueue(LocalChange(ChangeType.MODIFIED, self._rel(event.src_path)))

    def on_attrib(self, event: FileSystemEvent) -> None:
        # watchdog 7 moved metadata-only changes (chmod, touch) out of
        # on_modified(). Up to 6 they were modifications, so keep them that way:
        # on Windows the split is a timestamp heuristic that can file a real write
        # here, and a dropped event is never rescanned. A modification whose
        # content did not change costs one hash in the engine and plans nothing.
        # watchdog < 7 never calls this method.
        self.on_modified(event)

    def on_deleted(self, event: FileDeletedEvent | DirDeletedEvent) -> None:
        self._enqueue(
            LocalChange(ChangeType.DELETED, self._rel(event.src_path), event.is_directory)
        )

    def _inside_a_moved_folder(self, src: str, dest: str) -> bool:
        """True when this move is one watchdog synthesized for a folder already moved.

        The engine moves a folder with one remote call and rewrites the stored
        paths beneath it, so the per-child events would only duplicate that.
        """
        now = time.monotonic()
        self._recent_folder_moves = [
            m for m in self._recent_folder_moves if now - m[2] < self._SUBTREE_MOVE_WINDOW
        ]
        for old, new, _ in self._recent_folder_moves:
            if src.startswith(old + "/") and dest == new + src[len(old):]:
                return True
        return False

    def on_moved(self, event: FileMovedEvent | DirMovedEvent) -> None:
        src, dest = self._rel(event.src_path), self._rel(event.dest_path)
        if self._inside_a_moved_folder(src, dest):
            return
        src_ignored, dest_ignored = self._ignored(src), self._ignored(dest)

        if event.is_directory and not src_ignored and not dest_ignored:
            self._recent_folder_moves.append((src, dest, time.monotonic()))
            self._put(LocalChange(ChangeType.MOVED, src, True, dest))
            return

        # A file move, or a folder moved across the ignore boundary, is two
        # independent facts: the old path is gone and the new one exists. Each
        # side is filtered on its own. Filtering the pair on its source dropped
        # the common atomic save, where an editor writes a hidden temp file and
        # renames it over the real one, so the edit never synced.
        if not src_ignored:
            self._put(LocalChange(ChangeType.DELETED, src, event.is_directory))
        if not dest_ignored:
            self._put(LocalChange(ChangeType.CREATED, dest, event.is_directory))


class DirectoryWatcher:
    """Watches a directory tree and produces debounced change events."""

    def __init__(self, root: Path, debounce_delay: float = 1.0, ignore_hidden: bool = False, ignore_patterns: list[str] | None = None) -> None:
        self._root = root
        self._debounce_delay = debounce_delay
        self._ignore_hidden = ignore_hidden
        self._ignore_patterns = ignore_patterns or []
        self._observer: Observer | None = None
        self._raw_queue: asyncio.Queue[LocalChange] = asyncio.Queue()
        self._output_queue: asyncio.Queue[LocalChange] = asyncio.Queue()
        self._debounce_task: asyncio.Task | None = None

    def is_excluded(self, rel: str) -> bool:
        """Whether this watcher's filters exclude a POSIX relative path."""
        return is_excluded(rel, self._ignore_hidden, self._ignore_patterns)

    @property
    def changes(self) -> asyncio.Queue[LocalChange]:
        """Queue of debounced changes to consume."""
        return self._output_queue

    async def start(self) -> None:
        """Start watching the directory. A second call while running is a no-op.

        Without that, resuming a pair whose loops had already started (after a
        refused startup sync, #68) started a second observer, and every event
        arrived twice.
        """
        if self._observer is not None and self._observer.is_alive():
            return
        loop = asyncio.get_running_loop()
        handler = _EventHandler(self._root, loop, self._raw_queue, self._ignore_hidden, self._ignore_patterns)
        self._observer = (
            Observer(timeout=_WINDOWS_EMITTER_TIMEOUT) if sys.platform == "win32" else Observer()
        )
        self._observer.schedule(handler, str(self._root), recursive=True)
        self._observer.start()
        self._debounce_task = asyncio.create_task(self._debounce_loop())
        log.info("Watching %s (debounce=%.1fs)", self._root, self._debounce_delay)

    async def stop(self) -> None:
        """Stop the watcher and debounce loop."""
        if self._debounce_task:
            self._debounce_task.cancel()
            try:
                await self._debounce_task
            except asyncio.CancelledError:
                pass
        if self._observer:
            self._observer.stop()
            self._observer.join(timeout=5)
        log.info("Watcher stopped for %s", self._root)

    async def _debounce_loop(self) -> None:
        """Debounce raw events: coalesce rapid changes to the same path."""
        pending: dict[str, _PendingEvent] = {}

        while True:
            # Drain everything available right now
            try:
                change = await asyncio.wait_for(self._raw_queue.get(), timeout=0.2)
                # A folder move keeps its own slot: a later event at its old
                # path must not overwrite it, or the move is lost.
                key = (
                    f"{change.path}\0{change.dest_path}"
                    if change.change_type == ChangeType.MOVED
                    else change.path
                )
                pending[key] = _PendingEvent(change)
            except TimeoutError:
                pass

            # Flush events older than debounce_delay
            now = time.monotonic()
            flushed: list[str] = []
            for key, pe in pending.items():
                if now - pe.timestamp >= self._debounce_delay:
                    await self._output_queue.put(pe.change)
                    flushed.append(key)

            for key in flushed:
                del pending[key]
