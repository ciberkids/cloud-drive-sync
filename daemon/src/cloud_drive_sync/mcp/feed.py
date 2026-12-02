"""Recent-sync feed: what the MCP server tells an assistant has just arrived.

Deliberately free of any ``mcp`` SDK import, like :mod:`~cloud_drive_sync.mcp.catalog`,
so everything that decides *what* is announced is testable where the optional extra is
not installed. ``mcp/server.py`` holds the transport wiring.

An MCP change notification carries only a URI, never the change itself. So the feed has
two halves, and a client needs both:

* **push** -- ``subscribe()`` listeners are called once per completed sync pass that
  moved files, which the server turns into a ``resources/updated`` notification;
* **read** -- ``since()`` returns the batches behind it, which is also the whole
  interface for a client that ignores notifications and just polls.

One batch per sync pass, not one event per file: a first sync can move thousands of
files, and a notification per file would bury the consumer. Each batch caps its sample
and says how many more there were.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from cloud_drive_sync.util.logging import get_logger

log = get_logger("mcp.feed")

#: The URI an assistant subscribes to. One resource, deliberately: per-pair URIs would
#: make "tell me when anything arrives" need a subscription per pair.
RECENT_FILES_URI = "cloud-drive-sync://synced/recent"

#: Batches kept for ``since()``. A client that was away longer than this misses the
#: oldest and is told so via ``dropped``, rather than being handed a silent gap.
MAX_BATCHES = 100

#: Paths kept per bucket per batch; the rest are counted, not listed.
MAX_PATHS_PER_BUCKET = 20

#: Buckets announced. Deletions and conflicts are real events but not "a new file was
#: synced", and ``get_activity_log`` already covers them.
BUCKETS = ("uploaded", "downloaded")


@dataclass(frozen=True)
class SyncBatch:
    """The files one sync pass moved on one pair."""

    seq: int
    at: float
    pair_id: str
    uploaded: int
    downloaded: int
    files: dict[str, list[str]] = field(default_factory=dict)
    # Counted but not listed, per bucket.
    more: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": self.at,
            "pair_id": self.pair_id,
            "uploaded": self.uploaded,
            "downloaded": self.downloaded,
            "files": self.files,
            "more": self.more,
        }


class SyncFeed:
    """Bus subscriber that turns ``sync_complete`` events into :class:`SyncBatch`es."""

    def __init__(self, max_batches: int = MAX_BATCHES) -> None:
        self._batches: deque[SyncBatch] = deque(maxlen=max_batches)
        self._seq = 0
        # seq restarts at 1 with the daemon; a poller compares epochs to notice.
        self._epoch = int(time.time())
        self._listeners: list[Callable[[SyncBatch], None]] = []

    # ── Bus subscriber ──────────────────────────────────────────────

    async def __call__(self, event: str, params: dict) -> None:
        """Never raises: a feed that broke a sync pass would be worse than no feed."""
        if event != "sync_complete":
            return
        try:
            self._record(params)
        except Exception:
            log.exception("Recording a sync batch failed")

    def _record(self, params: dict) -> None:
        files = params.get("files") or {}
        counts = {b: int(params.get(b) or 0) for b in BUCKETS}
        if not any(counts.values()):
            return  # only deletions, errors or folders: nothing arrived

        listed: dict[str, list[str]] = {}
        more: dict[str, int] = {}
        for bucket in BUCKETS:
            paths = [str(p) for p in (files.get(bucket) or [])]
            kept = paths[:MAX_PATHS_PER_BUCKET]
            if kept:
                listed[bucket] = kept
            # Relative to the true count, not the engine's own sample: the engine
            # already truncates, so len(paths) understates a large pass.
            if counts[bucket] > len(kept):
                more[bucket] = counts[bucket] - len(kept)

        self._seq += 1
        batch = SyncBatch(
            seq=self._seq,
            at=time.time(),
            pair_id=str(params.get("pair_id", "")),
            uploaded=counts["uploaded"],
            downloaded=counts["downloaded"],
            files=listed,
            more=more,
        )
        self._batches.append(batch)
        for listener in list(self._listeners):
            try:
                listener(batch)
            except Exception:
                log.exception("Sync feed listener failed")

    # ── Consumers ───────────────────────────────────────────────────

    def subscribe(self, listener: Callable[[SyncBatch], None]) -> Callable[[], None]:
        """Call ``listener(batch)`` for each new batch. Returns an unsubscribe."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    @property
    def latest_seq(self) -> int:
        return self._seq

    def since(self, seq: int = 0, limit: int = 20, pair_id: str | None = None) -> dict[str, Any]:
        """Batches newer than ``seq``, oldest first, at most ``limit``.

        ``dropped`` is true when batches the caller never saw have already aged out of
        the buffer, so a poller can tell "nothing happened" from "you missed some".
        """
        held = list(self._batches)
        oldest = held[0].seq if held else self._seq + 1
        dropped = seq + 1 < oldest and self._seq > seq
        batches = [
            b for b in held if b.seq > seq and (pair_id is None or b.pair_id == pair_id)
        ][: max(1, limit)]
        return {
            "epoch": self._epoch,
            "latest_seq": self._seq,
            "dropped": dropped,
            "batches": [b.to_dict() for b in batches],
        }
