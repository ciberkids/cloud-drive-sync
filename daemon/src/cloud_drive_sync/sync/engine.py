"""Core sync orchestrator: wires watcher + poller + planner + executor."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cloud_drive_sync.config import Config, SyncPair
from cloud_drive_sync.db.database import Database
from cloud_drive_sync.db.models import (
    ChangeToken,
    ConflictRecord,
    FileState,
    SyncEntry,
    SyncLogEntry,
)
from cloud_drive_sync.drive.changes import ChangePoller, RemoteChange
from cloud_drive_sync.drive.client import DriveClient
from cloud_drive_sync.drive.operations import FileOperations
from cloud_drive_sync.events import EventBus
from cloud_drive_sync.local.hasher import md5_hash
from cloud_drive_sync.local.scanner import DEFAULT_IGNORE_PATTERNS, load_ignore_file, scan_directory
from cloud_drive_sync.local.watcher import ChangeType, DirectoryWatcher, LocalChange
from cloud_drive_sync.providers.base import CloudChangePoller, CloudClient, CloudFileOps
from cloud_drive_sync.sync import failsafe
from cloud_drive_sync.sync.conflict import ConflictResolver
from cloud_drive_sync.sync.executor import SyncExecutor
from cloud_drive_sync.sync.planner import (
    ActionType,
    SyncAction,
    apply_strategy_overrides,
    apply_sync_rules,
    filter_actions_by_mode,
    plan_continuous_sync,
    plan_initial_sync,
)
from cloud_drive_sync.util.logging import get_logger
from cloud_drive_sync.util.throttle import BandwidthThrottle

log = get_logger("sync.engine")

# How often to prune the activity log and release free database pages. Far
# longer than poll_interval: this is upkeep, not part of the sync cycle.
MAINTENANCE_INTERVAL_SECONDS = 6 * 60 * 60

# A continuous loop that keeps failing fails every poll interval -- every 30s by
# default. Reporting each one would fill the activity log and, for anything consuming
# these events, flood a webhook receiver with the same message forever. So an
# unchanged failure is re-reported at most this often. The *first* occurrence and any
# change of message always report immediately, because that is the informative part.
FAILURE_REPORT_INTERVAL_SECONDS = 300.0


#: Cap on how many paths a summary carries. The payload/notification is a summary,
#: not a manifest: an initial sync of a large library produces tens of thousands of
#: paths, and every consumer downstream has to hold them.
_SUMMARY_SAMPLE_LIMIT = 200


def summarise_actions(
    executed: list[SyncAction],
    failed: list[SyncAction],
    *,
    conflict_source: list[SyncAction] | None = None,
) -> dict:
    """Reduce a batch of actions to the counts and samples a consumer needs.

    Extracted because three places now report a completed pass -- the initial sync and
    both continuous loops -- and three hand-rolled copies of this counting would drift
    apart. ``failed`` actions are excluded from the counts: they did not happen.
    """
    counts = {"uploaded": 0, "downloaded": 0, "mkdirs": 0, "deleted": 0}
    files: dict[str, list[str]] = {
        "uploaded": [], "downloaded": [], "deleted": [], "conflicted": [],
    }
    failed_paths = {a.path for a in failed}

    def sample(bucket: str, path: str) -> None:
        if len(files[bucket]) < _SUMMARY_SAMPLE_LIMIT:
            files[bucket].append(path)

    for a in executed:
        if a.path in failed_paths:
            continue
        if a.action == ActionType.UPLOAD:
            counts["uploaded"] += 1
            sample("uploaded", a.path)
        elif a.action == ActionType.DOWNLOAD:
            counts["downloaded"] += 1
            sample("downloaded", a.path)
        elif a.action == ActionType.MKDIR:
            counts["mkdirs"] += 1
        elif a.action in (ActionType.DELETE_LOCAL, ActionType.DELETE_REMOTE):
            counts["deleted"] += 1
            sample("deleted", a.path)

    for a in conflict_source if conflict_source is not None else executed:
        if a.action == ActionType.CONFLICT:
            sample("conflicted", a.path)

    return {**counts, "errors": len(failed), "files": files}


class _ExactPresence:
    """Whether a relative path exists under ``root`` with exactly that name.

    ``Path.exists()`` ignores case on macOS and Windows, so after a case-only
    rename (``seed.txt`` -> ``Seed.txt``) the old name would still "exist" and
    the rename could not be told apart from an edit. Directory listings are
    cached for one batch.

    Returns ``None`` when the answer is unknown (the folder could not be
    listed for a reason other than being gone): absence plans a remote
    deletion, so an error must never be read as absence.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._listings: dict[Path, set[str] | None] = {}

    def __call__(self, rel: str) -> bool | None:
        path = self._root / rel
        parent = path.parent
        if parent not in self._listings:
            try:
                self._listings[parent] = set(os.listdir(parent))
            except (FileNotFoundError, NotADirectoryError):
                self._listings[parent] = set()  # the folder itself is gone
            except OSError as exc:
                log.warning("Cannot list %s (%s); leaving its changes for later", parent, exc)
                self._listings[parent] = None
        names = self._listings[parent]
        if names is None:
            return None
        if path.name in names:
            return True
        if not path.name.isascii():
            # macOS may report a name decomposed (NFD) that the listing holds
            # composed (NFC), or the reverse. Compare normalised forms; this can
            # only turn an absence into a presence, never cause a deletion.
            wanted = unicodedata.normalize("NFC", path.name)
            return any(unicodedata.normalize("NFC", n) == wanted for n in names if not n.isascii())
        return False


def _chain_moves(moves: list[LocalChange]) -> list[LocalChange]:
    """Compose consecutive renames of one folder: A to B, then B to C, is A to C.

    Applied one at a time, the first move found its destination already gone and
    was skipped, and the second found no stored entry for B, so C was uploaded as
    a new folder and the remote kept the old one (#73). A rename back to the
    start cancels out.
    """
    chained: list[LocalChange] = []
    for mv in moves:
        prev = next((c for c in chained if c.dest_path == mv.path), None)
        if prev is not None:
            prev.dest_path = mv.dest_path
        else:
            chained.append(LocalChange(mv.change_type, mv.path, mv.is_directory, mv.dest_path))
    return [c for c in chained if c.path != c.dest_path]


def _remote_mtime(remote_info: dict | None) -> float:
    """The remote modification time as a timestamp, or 0 when it is unknown.

    newest_wins compares it with the local mtime. It used to be passed as 0
    always, so the local copy won every time.
    """
    value = (remote_info or {}).get("modifiedTime")
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


@dataclass
class PairStatus:
    """Runtime status for a single sync pair."""

    pair: SyncPair
    pair_id: str
    active: bool = True
    paused: bool = False
    last_sync: datetime | None = None
    active_transfers: int = 0
    errors: list[str] = field(default_factory=list)
    watcher: DirectoryWatcher | None = None
    executor: SyncExecutor | None = None
    poller: ChangePoller | None = None
    client: Any = None
    # The key the pair's client reports its content hash under. Not MD5 for
    # Dropbox (content_hash), OneDrive (quickXorHash) or Box (sha1).
    hash_field: str = "md5Checksum"
    # Local changes seen while paused, replayed on resume. Keyed like the
    # watcher's debounce, so a path changed many times is replayed once.
    deferred: dict[str, LocalChange] = field(default_factory=dict)
    change_token: str | None = None
    remote_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Set by a resume until the remote side has caught up. Local changes stay
    # deferred meanwhile, so none is replayed over a remote edit it predates.
    catching_up: bool = False
    continuous_started: bool = False
    # Set when the startup sync was refused (delete fail-safe or an emergency
    # stop): the next resume re-plans everything instead of catching up (#68).
    needs_full_sync: bool = False
    # Remote changes in a batch the gate refused, kept for the next remote pass.
    # A change token cannot be rewound on every provider, so the changes are kept.
    deferred_remote: dict[str, RemoteChange] = field(default_factory=dict)
    # Local changes seen while the daemon was writing the path itself. They are
    # checked again once the write ends: one may be a user's edit (#77).
    held_skips: dict[str, LocalChange] = field(default_factory=dict)
    # A folder move whose destination was already gone when its batch ran: the
    # folder was renamed again, and that rename comes in a later batch (#73).
    carried_moves: list[LocalChange] = field(default_factory=list)

    def pause(self) -> None:
        self.paused = True

    def defer(self, change: LocalChange) -> None:
        key = (
            f"{change.path}\0{change.dest_path}"
            if change.change_type == ChangeType.MOVED
            else change.path
        )
        self.deferred.pop(key, None)  # re-insert at the end: replay in order
        self.deferred[key] = change


class SyncEngine:
    """Orchestrates bidirectional sync across all configured pairs."""

    def __init__(
        self,
        config: Config,
        db: Database,
        drive_client: DriveClient | CloudClient | None = None,
        *,
        clients: dict[str, DriveClient | CloudClient] | None = None,
        file_ops: FileOperations | CloudFileOps | None = None,
        change_poller: ChangePoller | CloudChangePoller | None = None,
    ) -> None:
        self._config = config
        self._db = db
        self._client = drive_client
        self._clients = clients or {}
        # Only store explicitly injected ops/poller (used in tests or single-provider mode).
        # Per-pair ops are always built in _start_pair from the provider registry so that
        # non-GDrive pairs use their own ops class rather than the GDrive FileOperations.
        self._ops = file_ops
        self._poller = change_poller
        self._conflict_resolver = ConflictResolver(config.sync.conflict_strategy)
        self._pairs: dict[str, PairStatus] = {}
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._background: set[asyncio.Task] = set()
        # One bus, many consumers. `_notify_callback` stays as the name the rest of
        # this class (and the executors it hands the reference to) already uses, but it
        # now points at the bus's emit -- stable for the process lifetime, and it
        # isolates subscriber exceptions so an observer cannot break a sync pass (#59).
        self._bus = EventBus()
        self._notify_callback = self._bus.emit
        # Pairs whose next pass may delete freely because a user approved a
        # refused batch. One-shot: consumed by the next _deletions_allowed check,
        # otherwise approving would loop — the next pass re-plans the same
        # deletions and the guard blocks them again.
        self._delete_overrides: set[str] = set()
        # Repeat-failure suppression for the continuous loops. See
        # FAILURE_REPORT_INTERVAL_SECONDS.
        self._last_failure_report: dict[tuple[str, str], float] = {}
        self._suppressed_failures: dict[tuple[str, str], int] = {}

    @property
    def pairs(self) -> dict[str, PairStatus]:
        return self._pairs

    @property
    def conflict_resolver(self) -> ConflictResolver:
        return self._conflict_resolver

    @property
    def bus(self) -> EventBus:
        """The event bus. Subscribe to observe daemon events."""
        return self._bus

    def set_notify_callback(self, callback) -> None:
        """Register a notification consumer.

        Kept for the three ``daemon.py`` call sites that wire the IPC server, and
        because "set" reads correctly when there is only one consumer. It is a
        subscribe: calling it twice with different callables leaves both registered
        rather than the second silently displacing the first, which is what the old
        single slot did.
        """
        self._bus.subscribe(callback)

    async def start(self) -> None:
        """Initialize and start sync for all enabled pairs."""
        log.info("Starting sync engine")

        # Clean up stale pairs from DB
        active_pair_ids = {f"pair_{i}" for i in range(len(self._config.sync.pairs))}
        await self._db.cleanup_stale_pairs(active_pair_ids)

        # Clean up stale partial transfer records (older than 7 days)
        await self._db.cleanup_stale_partial_transfers()

        for i, pair in enumerate(self._config.sync.pairs):
            if not pair.enabled:
                continue
            pair_id = f"pair_{i}"
            await self._start_pair(pair, pair_id)

        # Re-apply any stop that was in force when the daemon last shut down.
        await self.restore_stop_state()

        # One database-wide loop, not one per pair.
        task_maint = asyncio.create_task(self._maintenance_loop())
        self._tasks.append(task_maint)

    async def stop(self) -> None:
        """Gracefully stop all sync operations."""
        log.info("Stopping sync engine")
        self._stop_event.set()

        for ps in self._pairs.values():
            if ps.watcher:
                await ps.watcher.stop()

        pending = [*self._tasks, *self._background]
        for task in pending:
            task.cancel()

        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._background.clear()
        log.info("Sync engine stopped")

    async def _start_pair(self, pair: SyncPair, pair_id: str) -> None:
        local_root = Path(pair.local_path)
        if not local_root.is_dir():
            try:
                local_root.mkdir(parents=True, exist_ok=True)
                log.info("Created local sync directory %s for %s", local_root, pair_id)
            except Exception as exc:
                log.error("Cannot create local sync directory %s for %s: %s", local_root, pair_id, exc)
                return

        # Resolve the client for this pair.  Use pair.provider to distinguish
        # accounts that share the same email across providers (e.g. gdrive + nextcloud
        # both registered under the same address — #12).
        provider_name = pair.provider or "gdrive"
        account = next(
            (a for a in self._config.accounts
             if a.email == pair.account_id and a.provider == provider_name),
            None,
        ) or next((a for a in self._config.accounts if a.email == pair.account_id), None)
        if pair.account_id:
            client = (
                self._clients.get(f"{provider_name}:{pair.account_id}")
                or self._clients.get(pair.account_id)
            )
        else:
            client = self._client
        if client is None:
            log.error("No client for account %s, skipping pair %s", pair.account_id, pair_id)
            return

        # Per-pair operations and poller — use injected ones if available (e.g. in tests),
        # otherwise instantiate from the provider registry so non-GDrive providers
        # use their own ops/poller instead of the GDrive-specific classes.
        if not self._ops or not self._poller:
            if provider_name == "gdrive":
                upload_throttle = BandwidthThrottle(self._config.sync.max_upload_kbps)
                download_throttle = BandwidthThrottle(self._config.sync.max_download_kbps)
                _provider_ops = FileOperations(client, upload_throttle=upload_throttle, download_throttle=download_throttle)
                _provider_poller = ChangePoller(client)
            else:
                from cloud_drive_sync.providers.registry import get as _get_provider
                try:
                    _entry = _get_provider(provider_name)
                except KeyError:
                    log.error("Unknown provider %s for pair %s, skipping", provider_name, pair_id)
                    return
                _provider_ops = _entry.ops_cls(client)
                # Nextcloud's factory accepts the per-pair force_polling escape
                # hatch (#56); other providers take the client alone.
                try:
                    _provider_poller = _entry.poller_cls(
                        client, force_polling=getattr(pair, "force_polling", False)
                    )
                except TypeError:
                    _provider_poller = _entry.poller_cls(client)
            ops = self._ops or _provider_ops
            poller = self._poller or _provider_poller
        else:
            ops = self._ops
            poller = self._poller

        per_account = account.max_concurrent_transfers if account else 0
        max_concurrent = per_account if per_account > 0 else self._config.sync.max_concurrent_transfers

        executor = SyncExecutor(
            ops,
            self._db,
            local_root,
            pair_id,
            remote_folder_id=pair.remote_folder_id,
            max_concurrent=max_concurrent,
            drive_client=client,
            notify_callback=self._notify_callback,
        )

        # Merge ignore patterns
        ignore_file_patterns = load_ignore_file(local_root)
        merged_patterns = DEFAULT_IGNORE_PATTERNS + list(pair.ignore_patterns) + ignore_file_patterns

        watcher = DirectoryWatcher(
            local_root, debounce_delay=self._config.sync.debounce_delay,
            ignore_hidden=pair.ignore_hidden,
            ignore_patterns=merged_patterns,
        )

        ps = PairStatus(
            pair=pair,
            pair_id=pair_id,
            watcher=watcher,
            executor=executor,
            poller=poller,
            client=client,
            hash_field=getattr(client, "hash_field", None) or "md5Checksum",
        )
        self._pairs[pair_id] = ps

        # Run initial sync
        task_init = asyncio.create_task(self._initial_sync(ps))
        self._tasks.append(task_init)

    async def _initial_sync(self, ps: PairStatus, is_manual: bool = False) -> None:
        """Perform initial full sync for a pair, then start continuous sync."""
        pair_id = ps.pair_id
        local_root = Path(ps.pair.local_path)
        log.info("Starting initial sync for %s (%s)", pair_id, local_root)

        # Clear previous errors for this pair
        ps.errors.clear()

        # Log sync start
        trigger = "Manual sync requested" if is_manual else "Automatic sync started"
        await self._db.add_log_entry(SyncLogEntry(
            action="sync", path="", pair_id=pair_id,
            status="in_progress", detail=f"{trigger} — scanning local and remote files",
        ))

        try:
            # Scan local
            ignore_file_patterns = load_ignore_file(local_root)
            merged_patterns = DEFAULT_IGNORE_PATTERNS + list(ps.pair.ignore_patterns) + ignore_file_patterns
            local_files = await scan_directory(local_root, ignore_patterns=merged_patterns, ignore_hidden=ps.pair.ignore_hidden)

            # Scan remote — use the pair's client (provider-namespaced key,
            # fall back to bare email for backward compat).
            if ps.pair.account_id:
                pair_provider = ps.pair.provider or "gdrive"
                pair_client = (
                    self._clients.get(f"{pair_provider}:{ps.pair.account_id}")
                    or self._clients.get(ps.pair.account_id)
                )
            else:
                pair_client = self._client
            try:
                remote_files = await pair_client.list_all_recursive(ps.pair.remote_folder_id)
            except FileNotFoundError:
                if hasattr(pair_client, "ensure_root_folder"):
                    log.info(
                        "Remote root folder %r not found — creating it",
                        ps.pair.remote_folder_id,
                    )
                    await pair_client.ensure_root_folder(ps.pair.remote_folder_id)
                    remote_files = await pair_client.list_all_recursive(ps.pair.remote_folder_id)
                else:
                    raise

            # Load stored state — needed for locally-deleted file detection and
            # upload_only orphan reconcile (avoids a second DB round-trip below).
            stored_entries = {e.path: e for e in await self._db.get_all_entries(pair_id)}
            await self._settle_stale_conflict_marks(ps, stored_entries)

            # Plan — pass provider-specific settings
            native_mimes = None
            folder_mime = None
            convert_native = self._config.sync.convert_google_docs
            if hasattr(pair_client, 'native_doc_mimes'):
                native_mimes = pair_client.native_doc_mimes
            if hasattr(pair_client, 'folder_mime_type'):
                folder_mime = pair_client.folder_mime_type
            same_content = await self._same_content(
                ps, local_root, local_files, remote_files, stored_entries,
                algorithm=getattr(pair_client, "hash_algorithm", None) or "md5",
                folder_mime=folder_mime,
            )
            actions = plan_initial_sync(
                local_files,
                remote_files,
                native_doc_mimes=native_mimes,
                folder_mime=folder_mime,
                convert_native_docs=convert_native and getattr(pair_client, 'supports_export', False),
                stored_entries=stored_entries,
                hash_field=ps.hash_field,
                same_content=same_content,
                hold_conflicts=(ps.pair.conflict_strategy or self._config.sync.conflict_strategy) == "ask_user",
                incomplete_remote=set(getattr(pair_client, "last_listing_incomplete", None) or ()),
            )

            # Apply advanced sync rules
            actions = apply_sync_rules(actions, ps.pair.sync_rules)

            # Apply mirror strategy overrides (local_wins / remote_wins) before
            # the mode filter so CONFLICT, DOWNLOAD, UPLOAD etc. are already
            # redirected to their authoritative equivalents.
            effective_strategy = ps.pair.conflict_strategy or self._config.sync.conflict_strategy
            actions = apply_strategy_overrides(actions, effective_strategy)

            # Apply sync-mode filter BEFORE conflict resolution so that directional
            # modes (upload_only/download_only) convert CONFLICT→UPLOAD/DOWNLOAD
            # deterministically, preventing the ConflictResolver from creating
            # _conflict_TIMESTAMP copies that would cascade on subsequent scans.
            actions = filter_actions_by_mode(actions, ps.pair.sync_mode)

            # Handle conflicts using per-pair strategy (falls back to global).
            # After mode filtering, CONFLICT actions only remain in two_way mode.
            # ask_user conflicts go to the executor to be recorded for a person to
            # decide. resolve() returned None for them, and they were dropped.
            resolved_actions, held = await self._resolve_conflicts(ps, actions, defer_ask_user=True)
            refused = False
            try:
                # For upload_only pairs, reconcile remote orphans: files that exist on
                # remote but no longer locally.  plan_initial_sync with stored_entries may
                # already have generated DELETE_REMOTE for some of these; the reconcile
                # block picks up any that slipped through (e.g. when stored_entries was
                # empty on the first ever run).  Only delete files we *previously* synced
                # (DB entry exists) — brand-new remote-only files are left untouched so a
                # first-time setup with existing remote content is safe.
                if ps.pair.sync_mode == "upload_only":
                    remote_paths = {rf.get("relativePath", rf.get("name", "")) for rf in remote_files}
                    remote_paths.discard("")
                    local_paths = set(local_files.keys())
                    orphan_paths = remote_paths - local_paths
                    already_deleting = {
                        a.path for a in resolved_actions if a.action == ActionType.DELETE_REMOTE
                    }
                    orphan_actions: list[SyncAction] = []
                    for opath in orphan_paths:
                        if opath in already_deleting:
                            continue
                        entry = stored_entries.get(opath)
                        if entry and entry.remote_id:
                            orphan_actions.append(SyncAction(
                                ActionType.DELETE_REMOTE,
                                opath,
                                stored_entry=entry,
                                reason="upload_only: locally deleted, removing from remote",
                            ))
                    if orphan_actions:
                        log.info(
                            "upload_only reconcile: %d orphaned remote files to remove for %s",
                            len(orphan_actions), pair_id,
                        )
                        resolved_actions = resolved_actions + orphan_actions

                # Execute
                summary = summarise_actions([], [], conflict_source=actions)
                if ps.executor:
                    if not await self._may_execute(ps, resolved_actions):
                        # Refused (#68). This returned here, before the change
                        # token and the loops below, so the pair never synced again
                        # until a restart, and approving the block did nothing. Now
                        # the loops start, paused, and the next resume re-plans.
                        refused = True
                        ps.needs_full_sync = True
                    else:
                        failed = await ps.executor.execute_all(resolved_actions)
                        if failed:
                            ps.errors.extend(f"Failed: {a.path}" for a in failed)
                        summary = summarise_actions(
                            resolved_actions, failed, conflict_source=actions
                        )
            finally:
                for path in held:
                    ps.executor.release(path)  # type: ignore[union-attr]
            if refused:
                log.warning("Initial sync for %s held; it runs again on resume", pair_id)
            else:
                uploaded = summary["uploaded"]
                downloaded = summary["downloaded"]
                mkdirs = summary["mkdirs"]
                deleted = summary["deleted"]
                errors = summary["errors"]
                uploaded_files = summary["files"]["uploaded"]
                downloaded_files = summary["files"]["downloaded"]
                deleted_files = summary["files"]["deleted"]
                conflicted_files = summary["files"]["conflicted"]

                # Prune DB entries for paths that no longer exist on local or remote.
                # Without this, files_synced accumulates across wipe+resync cycles (#39).
                known_paths: set[str] = set(local_files.keys()) | {
                    rf.get("relativePath", rf.get("name", "")) for rf in remote_files
                }
                known_paths.discard("")
                await self._db.prune_stale_entries(pair_id, known_paths)

                ps.last_sync = datetime.now(UTC)
                log.info("Initial sync complete for %s", pair_id)

                # Log sync result
                total = uploaded + downloaded
                if errors > 0:
                    parts = []
                    if total > 0:
                        parts.append(f"{total} file{'s' if total != 1 else ''} transferred")
                    parts.append(f"{errors} error{'s' if errors != 1 else ''}")
                    detail = f"Sync finished with {', '.join(parts)}"
                    await self._db.add_log_entry(SyncLogEntry(
                        action="sync", path="", pair_id=pair_id,
                        status="error", detail=detail,
                    ))
                elif total == 0 and mkdirs == 0:
                    await self._db.add_log_entry(SyncLogEntry(
                        action="sync", path="", pair_id=pair_id,
                        status="success", detail="Everything is up to date — nothing to sync",
                    ))
                else:
                    parts = []
                    if uploaded > 0:
                        parts.append(f"{uploaded} uploaded")
                    if downloaded > 0:
                        parts.append(f"{downloaded} downloaded")
                    if mkdirs > 0:
                        parts.append(f"{mkdirs} director{'ies' if mkdirs != 1 else 'y'} created")
                    await self._db.add_log_entry(SyncLogEntry(
                        action="sync", path="", pair_id=pair_id,
                        status="success", detail=f"Sync complete: {', '.join(parts)}",
                    ))

                # Notify UI.
                #
                # Suppressed like the delete_blocked/activity_stopped/activity_resumed
                # sites (#59). This one used to be bare, and what follows it is
                # load-bearing: the change-token upsert and _start_continuous below. A
                # consumer that raised took both out, leaving the pair with no watcher
                # and no poller until the daemon was restarted -- reported to the user as
                # "Sync failed" with the consumer's exception attached.
                if self._notify_callback:
                    with contextlib.suppress(Exception):
                        await self._notify_callback("sync_complete", {
                            "pair_id": pair_id,
                            "uploaded": uploaded,
                            "downloaded": downloaded,
                            "mkdirs": mkdirs,
                            "deleted": deleted,
                            "errors": errors,
                            "files": {
                                "uploaded": uploaded_files,
                                "downloaded": downloaded_files,
                                "deleted": deleted_files,
                                "conflicted": conflicted_files,
                            },
                        })
                        await self._notify_callback("status_changed", {
                            "pair_id": pair_id,
                            "status": "idle",
                        })

            # Get change token for future polling
            poller = ps.poller or self._poller
            token = await poller.get_start_page_token()
            await self._db.upsert_change_token(
                ChangeToken(pair_id=pair_id, token=token)
            )

            # Start continuous sync loops
            if not self._stop_event.is_set():
                await self._start_continuous(ps)

        except Exception as exc:
            log.exception("Initial sync failed for %s", pair_id)
            ps.errors.append("Initial sync failed")
            await self._db.add_log_entry(SyncLogEntry(
                action="sync", path="", pair_id=pair_id,
                status="error", detail=f"Sync failed: {exc}",
            ))

    async def _settle_stale_conflict_marks(self, ps: PairStatus, stored_entries: dict[str, SyncEntry]) -> None:
        """Deal with CONFLICT marks that no conflict record explains.

        Up to v2.7.1, every live edit on Dropbox, OneDrive and Box only set the
        CONFLICT state (#89), and no conflict was ever recorded (#75). On a pair
        that does not ask, such a mark means nothing: it is cleared, and the
        stored hashes decide. On an ask_user pair it is recorded, so it shows in
        the Conflicts list instead of holding the file out of sync unseen.
        """
        recorded = {c.path for c in await self._db.get_unresolved_conflicts(ps.pair_id)}
        strategy = ps.pair.conflict_strategy or self._config.sync.conflict_strategy
        for entry in stored_entries.values():
            if entry.state != FileState.CONFLICT or entry.path in recorded:
                continue
            if strategy == "ask_user":
                await self._db.add_conflict(ConflictRecord(
                    path=entry.path,
                    pair_id=ps.pair_id,
                    local_md5=entry.local_md5 or "",
                    remote_md5=entry.remote_md5 or "",
                ))
            else:
                entry.state = FileState.SYNCED
                await self._db.upsert_sync_entry(entry)
                log.info("Cleared a stale conflict mark on %s", entry.path)

    async def _same_content(
        self,
        ps: PairStatus,
        local_root: Path,
        local_files: dict,
        remote_files: list[dict],
        stored_entries: dict[str, SyncEntry],
        *,
        algorithm: str,
        folder_mime: str | None,
    ) -> dict[str, bool]:
        """Compare file contents where the stored base cannot decide (#76).

        Only for files on both sides with no usable base, or with both sides
        changed. MD5 providers compare the scanner's MD5; the others hash the
        local file with the provider's algorithm, since an MD5 never equals a
        content_hash, quickXorHash or sha1.
        """
        from cloud_drive_sync.local.hasher import compute_hash, hashes_match
        from cloud_drive_sync.sync.planner import _is_folder, _is_hidden, needs_content_check

        remote_by_path = {rf.get("relativePath", rf.get("name", "")): rf for rf in remote_files}
        result: dict[str, bool] = {}
        for path, local in local_files.items():
            remote = remote_by_path.get(path)
            if remote is None or local.is_dir or _is_hidden(path):
                continue
            if _is_folder(remote.get("mimeType", ""), folder_mime):
                continue
            remote_hash = remote.get(ps.hash_field)
            if not remote_hash or not needs_content_check(local, remote_hash, stored_entries.get(path)):
                continue
            if algorithm == "md5":
                result[path] = hashes_match("md5", local.md5, remote_hash)
                continue
            try:
                local_hash = await compute_hash(local_root / path, algorithm)
            except (OSError, ValueError):
                continue  # unknown: the planner falls back to a conflict
            result[path] = hashes_match(algorithm, local_hash, remote_hash)
        return result

    async def _start_continuous(self, ps: PairStatus) -> None:
        """Start the watcher and poller loops for continuous sync, once per pair.

        ``_initial_sync`` ends here, and ``force_sync`` re-runs ``_initial_sync``.
        Without the guard every manual sync started another observer, another
        local loop and another remote poller (#67).
        """
        if ps.continuous_started:
            return
        ps.continuous_started = True
        if ps.watcher:
            await ps.watcher.start()

        # Local watcher loop
        task_local = asyncio.create_task(self._local_change_loop(ps))
        self._tasks.append(task_local)

        # Remote poller loop
        task_remote = asyncio.create_task(self._remote_poll_loop(ps))
        self._tasks.append(task_remote)

    async def _report_pass(self, ps: PairStatus, summary: dict, duration: float) -> None:
        """Announce a completed continuous-sync pass (#60).

        Before this, only ``_initial_sync`` reported completion, so any consumer saw
        one event per pair per daemon start and silence afterwards.
        """
        if not any(
            summary[k] for k in ("uploaded", "downloaded", "mkdirs", "deleted", "errors")
        ):
            return  # nothing happened; do not manufacture an event
        with contextlib.suppress(Exception):
            await self._notify_callback("sync_complete", {
                "pair_id": ps.pair_id,
                "duration_seconds": round(duration, 3),
                **summary,
            })

    async def _report_failure(self, ps: PairStatus, phase: str, exc: BaseException) -> None:
        """Record and announce a failed continuous-sync pass (#60).

        Both loops previously only called ``log.exception``: no activity-log row and no
        notification, so a pair failing every cycle was invisible outside the daemon
        log. The row is what the user sees in the UI.
        """
        detail = f"{phase} failed: {exc}"

        # Suppress an unchanged, repeating failure. Keyed on the pair and the message,
        # so a *different* failure is never hidden behind an ongoing one.
        key = (ps.pair_id, detail)
        now = time.monotonic()
        last = self._last_failure_report.get(key)
        if last is not None and now - last < FAILURE_REPORT_INTERVAL_SECONDS:
            self._suppressed_failures[key] = self._suppressed_failures.get(key, 0) + 1
            return
        repeats = self._suppressed_failures.pop(key, 0)
        self._last_failure_report[key] = now
        if repeats:
            detail = f"{detail} (repeated {repeats + 1} times)"

        with contextlib.suppress(Exception):
            await self._db.add_log_entry(SyncLogEntry(
                action="sync", path="", pair_id=ps.pair_id,
                status="error", detail=detail,
            ))
        with contextlib.suppress(Exception):
            await self._notify_callback("sync_failed", {
                "pair_id": ps.pair_id,
                "phase": phase,
                "error": str(exc),
            })

    async def _local_change_loop(self, ps: PairStatus) -> None:
        """Process local filesystem changes with batching for concurrency."""
        if not ps.watcher:
            return

        local_root = Path(ps.pair.local_path)

        while not self._stop_event.is_set():
            # Wait for the first change
            first_change: LocalChange | None
            try:
                first_change = await asyncio.wait_for(ps.watcher.changes.get(), timeout=1.0)
            except TimeoutError:
                first_change = None

            if ps.paused or ps.catching_up:
                # Kept, not dropped: a pause is not a promise to forget. Dropping
                # them lost the edit for good, and on resume the remote version
                # was downloaded over it (#66). Replayed once the pair resumes,
                # which happens only after the remote side has caught up.
                if first_change is not None:
                    ps.defer(first_change)
                continue

            released = self._take_released(ps)
            if first_change is None and not ps.deferred and not released:
                continue

            changes: list[LocalChange] = list(released)
            if first_change is not None:
                # Collect additional pending changes (batch window)
                changes.append(first_change)
                await asyncio.sleep(0.2)  # let more changes accumulate
                while True:
                    try:
                        changes.append(ps.watcher.changes.get_nowait())
                    except asyncio.QueueEmpty:
                        break
            if ps.deferred:
                changes = [*ps.deferred.values(), *changes]
                ps.deferred.clear()

            started = time.monotonic()
            try:
                stored_entries = {
                    e.path: e for e in await self._db.get_all_entries(ps.pair_id)
                }

                changes, moved_any = await self._apply_local_folder_moves(
                    ps, changes, stored_entries, local_root
                )
                if moved_any:
                    stored_entries = {
                        e.path: e for e in await self._db.get_all_entries(ps.pair_id)
                    }
                changes = self._expand_new_folders(ps, changes, local_root)
                if not changes:
                    continue

                present = _ExactPresence(local_root)
                all_change_dicts = []
                for change in changes:
                    if ps.executor and ps.executor.is_held(change.path):
                        # The daemon is changing this path itself (a download, a
                        # keep_both rename); what the watcher saw is its own work,
                        # or the user's edit at the same moment. Checked again once
                        # the write ends; the content decides which it was.
                        log.debug("Deferring local change to %s: the daemon is writing it", change.path)
                        ps.held_skips[change.path] = change
                        continue
                    exists = present(change.path)
                    if exists is None:
                        continue
                    change_data: dict = {
                        "path": change.path,
                        "source": "local",
                        # Decided by the disk, never by the event type. macOS
                        # FSEvents reports a file replaced by a rename (an atomic
                        # save) as deleted although it exists, and trusting that
                        # trashed the remote copy of a file the user had just
                        # saved. Conversely a path gone by the time the batch
                        # runs is a deletion, whatever event last named it.
                        "deleted": not exists,
                        "md5": None,
                        "mtime": 0,
                        "is_directory": change.is_directory,
                    }

                    if not change_data["deleted"]:
                        file_path = local_root / change.path
                        if file_path.exists() and file_path.is_file():
                            change_data["md5"] = await md5_hash(file_path)
                            change_data["mtime"] = file_path.stat().st_mtime
                        elif file_path.exists() and file_path.is_dir():
                            change_data["mtime"] = file_path.stat().st_mtime

                    all_change_dicts.append(change_data)

                # Deduplicate by path (keep last change for each path)
                seen: dict[str, dict] = {}
                for cd in all_change_dicts:
                    seen[cd["path"]] = cd
                all_change_dicts = list(seen.values())

                effective_strategy = ps.pair.conflict_strategy or self._config.sync.conflict_strategy
                actions = plan_continuous_sync(
                    all_change_dicts,
                    stored_entries,
                    hold_conflicts=effective_strategy == "ask_user",
                    comparable_hashes=ps.hash_field == "md5Checksum",
                )
                actions = apply_sync_rules(actions, ps.pair.sync_rules)
                actions = apply_strategy_overrides(actions, effective_strategy)
                actions = filter_actions_by_mode(actions, ps.pair.sync_mode)
                if ps.executor:
                    if not await self._may_execute(ps, actions):
                        # Kept for the resume that an approval or a lifted stop
                        # makes; dropped, the changes were never planned again (#68).
                        for change in changes:
                            ps.defer(change)
                        continue
                    actions, held = await self._resolve_conflicts(ps, actions, defer_ask_user=True)
                    try:
                        failed = await ps.executor.execute_all(actions)
                    finally:
                        for p in held:
                            ps.executor.release(p)
                    ps.last_sync = datetime.now(UTC)
                    await self._report_pass(
                        ps,
                        summarise_actions(actions, failed),
                        time.monotonic() - started,
                    )

            except Exception as exc:
                log.exception("Error processing local changes batch (%d changes)", len(changes))
                await self._report_failure(ps, "Local sync", exc)

    async def _pair_folder_replacements(
        self,
        ps: PairStatus,
        changes: list[LocalChange],
        stored_entries: dict[str, SyncEntry],
        local_root: Path,
    ) -> list[LocalChange]:
        """Turn a vanished tracked folder plus a new folder with its files into a move.

        On macOS and Windows, watchdog reports two renames within about a second
        (A to B, then B to C) as a deletion and a creation, or as a move to a B
        that no longer exists plus a new C. With nothing to chain, C was uploaded
        again (#73). Here the two are paired by content, as detect_moves pairs
        files: the new folder must hold exactly the files stored under the old
        one, same relative names and same MD5s, and only one candidate may match.
        """
        def is_stored_folder(path: str) -> bool:
            # Not the event's is_directory: on Windows a deleted path cannot be
            # inspected, so watchdog reports a deleted folder as a file.
            return path in stored_entries and any(p.startswith(path + "/") for p in stored_entries)

        def new_folder_of(path: str) -> str | None:
            """The topmost untracked folder that holds ``path``, if any."""
            parts = path.split("/")
            for i in range(1, len(parts) + 1):
                top = "/".join(parts[:i])
                if top not in stored_entries:
                    return top if (local_root / top).is_dir() else None
            return None

        # The new folder may arrive only as events for the files in it, or as a
        # move from a name that was never tracked. Windows CI reported A -> B -> C
        # as: deleted A, created B, moved B -> C.
        created_dirs: dict[str, LocalChange | None] = {}
        for c in changes:
            if c.change_type == ChangeType.CREATED:
                path = c.path
            elif c.change_type == ChangeType.MOVED and c.dest_path and c.path not in stored_entries:
                path = c.dest_path
            else:
                continue
            top = new_folder_of(path)
            if top is not None and (top == path or top not in created_dirs):
                created_dirs[top] = c if top == path else created_dirs.get(top)
        created = [LocalChange(ChangeType.CREATED, top, True) for top in created_dirs]
        if not created:
            return changes
        gone: list[tuple[str, LocalChange]] = []
        for c in [*changes, *ps.carried_moves]:
            if c.change_type == ChangeType.DELETED:
                src = c.path
            elif c.change_type == ChangeType.MOVED and c.dest_path and not (local_root / c.dest_path).exists():
                src = c.path
            else:
                continue
            if is_stored_folder(src) and not (local_root / src).exists():
                gone.append((src, c))
        if not gone:
            return changes

        def stored_files(src: str) -> set[tuple[str, str]]:
            prefix = src + "/"
            return {
                (p[len(prefix):], e.local_md5)
                for p, e in stored_entries.items()
                if p.startswith(prefix) and e.local_md5
            }

        async def disk_files(dest: str, expect: int) -> set[tuple[str, str]] | None:
            root = local_root / dest
            found: set[tuple[str, str]] = set()
            for dirpath, _dirs, files in os.walk(root):
                for name in files:
                    full = Path(dirpath) / name
                    rel = full.relative_to(root).as_posix()
                    if ps.watcher is not None and ps.watcher.is_excluded(f"{dest}/{rel}"):
                        continue
                    if len(found) >= expect:
                        return None  # more files than the old folder had
                    try:
                        found.add((rel, await md5_hash(full)))
                    except OSError:
                        return None
            return found

        replaced: list[LocalChange] = []
        consumed: set[int] = set()
        for src, change in gone:
            want = stored_files(src)
            if not want:
                continue  # an empty folder carries nothing to match on
            matches = [c for c in created if id(c) not in consumed and await disk_files(c.path, len(want)) == want]
            if len(matches) != 1:
                continue
            dest = matches[0]
            consumed.add(id(change))
            if created_dirs.get(dest.path) is not None:
                consumed.add(id(created_dirs[dest.path]))
            created = [c for c in created if c is not dest]
            if change in ps.carried_moves:
                ps.carried_moves.remove(change)
            replaced.append(LocalChange(ChangeType.MOVED, src, True, dest.path))
            log.info("Folder %s reappeared as %s with the same files: moving it", src, dest.path)
        if not replaced:
            return changes
        return [c for c in changes if id(c) not in consumed] + replaced

    @staticmethod
    def _take_released(ps: PairStatus) -> list[LocalChange]:
        """Changes skipped during one of the daemon's own writes that has ended."""
        if not ps.held_skips or ps.executor is None:
            return []
        done = [p for p in ps.held_skips if not ps.executor.is_held(p)]
        return [ps.held_skips.pop(p) for p in done]

    async def _apply_local_folder_moves(
        self,
        ps: PairStatus,
        changes: list[LocalChange],
        stored_entries: dict[str, SyncEntry],
        local_root: Path,
    ) -> tuple[list[LocalChange], bool]:
        """Move renamed folders on the remote, one awaited call each, before the rest.

        A folder move is one remote call that carries everything inside it, and
        the stored paths beneath it are rewritten in the database. Run alongside
        the rest of a batch, a delete of the old folder could race the moves of
        its children, and trashing a folder on Drive trashes what it still holds.
        So this runs first and alone, and nothing under the old path is planned
        again in this pass, whatever happened to the move.

        Returns the changes left to plan, and whether any stored path changed.
        """
        changes = await self._pair_folder_replacements(ps, changes, stored_entries, local_root)
        moves = [c for c in changes if c.change_type == ChangeType.MOVED and c.dest_path]
        carried, ps.carried_moves = ps.carried_moves, []
        if not moves and not carried:
            return changes, False

        rest = [c for c in changes if c not in moves]
        moves = _chain_moves(carried + moves)
        settled: list[str] = []
        moved_any = False

        for mv in moves:
            src, dest = mv.path, mv.dest_path or ""
            stored = stored_entries.get(src)
            if stored is None:
                # Never synced under its old name: the folder is new as far as
                # the remote knows. Its contents are found by the folder scan.
                rest.append(LocalChange(ChangeType.CREATED, dest, True))
                continue

            settled.append(src)
            dest_taken = any(p == dest or p.startswith(dest + "/") for p in stored_entries)
            if stored.remote_id and not dest_taken and not (local_root / dest).exists() and mv not in carried:
                # Renamed again before this batch ran. The next rename arrives in
                # a later batch; keep this one to chain with it, once.
                ps.carried_moves.append(mv)
                continue
            if not stored.remote_id or not (local_root / dest).is_dir() or dest_taken:
                log.warning(
                    "Not moving folder %s -> %s on the remote (remote id: %s, "
                    "destination is a folder: %s, destination tracked: %s); "
                    "the next full sync reconciles it",
                    src, dest, bool(stored.remote_id), (local_root / dest).is_dir(), dest_taken,
                )
                continue

            actions = [SyncAction(
                ActionType.MOVE, src, dest_path=dest, stored_entry=stored,
                is_directory=True, reason="local folder rename",
            )]
            # Sync rules are not applied: like MKDIR, a folder carries no size,
            # date or name pattern of its own that a rule could judge.
            strategy = ps.pair.conflict_strategy or self._config.sync.conflict_strategy
            actions = apply_strategy_overrides(actions, strategy)
            actions = filter_actions_by_mode(actions, ps.pair.sync_mode)
            if not actions or not ps.executor:
                log.info("Folder rename %s -> %s not pushed (%s, %s)",
                         src, dest, strategy, ps.pair.sync_mode)
                continue
            if not await self._may_execute(ps, actions):
                ps.defer(mv)  # replayed once the stop is lifted (#68)
                continue

            started = time.monotonic()
            failed = await ps.executor.execute_all(actions)
            moved_any = moved_any or not failed
            await self._report_pass(
                ps, summarise_actions(actions, failed), time.monotonic() - started
            )

        def _under_settled(path: str) -> bool:
            return any(path == old or path.startswith(old + "/") for old in settled)

        return [c for c in rest if not _under_settled(c.path)], moved_any

    def _expand_new_folders(
        self, ps: PairStatus, changes: list[LocalChange], local_root: Path
    ) -> list[LocalChange]:
        """Add what a newly appeared folder already holds.

        A folder moved in from outside the sync root, or one whose old name was
        never synced, arrives as one event: its files produce none of their own.
        Duplicates of events the watcher did send are dropped by the planner's
        per-path dedupe.
        """
        found: list[LocalChange] = []
        for c in changes:
            if c.change_type != ChangeType.CREATED or not c.is_directory:
                continue
            base = local_root / c.path
            if not base.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                rel_dir = Path(dirpath).relative_to(local_root).as_posix()
                kept = []
                for d in dirnames:
                    rel = f"{rel_dir}/{d}"
                    if ps.watcher is not None and ps.watcher.is_excluded(rel):
                        continue
                    kept.append(d)
                    found.append(LocalChange(ChangeType.CREATED, rel, True))
                dirnames[:] = kept
                for f in filenames:
                    rel = f"{rel_dir}/{f}"
                    if ps.watcher is not None and ps.watcher.is_excluded(rel):
                        continue
                    found.append(LocalChange(ChangeType.CREATED, rel, False))
        return changes + found

    async def _may_execute(self, ps: PairStatus, actions: list[SyncAction]) -> bool:
        """Both gates that stand between a plan and the executor.

        Kept separate from ``_deletions_allowed`` because they are different
        concerns with different consequences: an emergency stop is a deliberate
        user action that should leave no error trail, while a refused deletion
        batch is an alarm that must be recorded and confirmed.
        """
        if self.is_stopped(ps):
            log.debug("Skipping %s: activity is stopped", ps.pair_id)
            return False
        return await self._deletions_allowed(ps, actions)

    async def _deletions_allowed(self, ps: PairStatus, actions: list[SyncAction]) -> bool:
        """Gate a planned batch through the delete fail-safe (#53).

        Returns True when the batch may proceed. On a breach, nothing runs: the
        pair is paused and the refusal is persisted for a human to confirm or
        reject. Deliberately fails closed — a daemon with nobody attached must
        wait rather than assume consent, because waiting costs a delay and
        guessing costs the data.
        """
        limit = failsafe.effective_limits(
            self._config.sync.max_deletions_per_sync,
            ps.pair.max_deletions_per_sync,
        )
        if limit <= 0:
            return True

        # Only pay for the tracked count when there are deletions to weigh.
        if not failsafe.only_deletions(actions):
            return True

        # After the checks above, so an approval is used up by a batch that has
        # deletions in it: the first unrelated pass, a single upload say, used to
        # take it, and the approved deletions were blocked again (#68).
        if ps.pair_id in self._delete_overrides:
            self._delete_overrides.discard(ps.pair_id)
            log.warning(
                "Delete fail-safe bypassed for %s this pass — a user approved the "
                "refused deletions",
                ps.pair_id,
            )
            return True

        window = (
            ps.pair.deletion_window_seconds
            if ps.pair.deletion_window_seconds is not None
            else self._config.sync.deletion_window_seconds
        )

        tracked = 0
        try:
            counts = await self._db.count_by_state(ps.pair_id)
            tracked = sum(counts.values())
        except Exception:
            log.debug("Could not read tracked count for %s; ratio check skipped", ps.pair_id)

        # Deletions already performed inside the window count toward the limit, so
        # a drip of just-under-limit passes cannot empty the library unnoticed.
        recent: dict[str, int] = {}
        if window > 0:
            try:
                recent = await self._db.count_recent_deletions(ps.pair_id, window)
            except Exception:
                log.debug("Could not read the recent-deletion window for %s", ps.pair_id)

        verdict = failsafe.check(
            actions,
            max_deletions=limit,
            tracked_files=tracked,
            recent_deletions=recent,
            window_seconds=window,
        )
        if not verdict.blocked:
            return True

        ps.pause()
        for breach in verdict.breaches:
            log.error(
                "Delete fail-safe blocked %s: %s. Sync is paused for this pair until "
                "you confirm or reject the deletions.",
                ps.pair_id,
                breach.describe(),
            )
            try:
                await self._db.record_pending_deletions(
                    ps.pair_id,
                    breach.direction.value,
                    breach.count,
                    breach.tracked,
                    breach.limit,
                    breach.sample,
                )
            except Exception:
                log.exception("Could not persist the pending deletion decision")
            await self._db.add_log_entry(
                SyncLogEntry(
                    timestamp=datetime.now(UTC),
                    action="delete_blocked",
                    path=f"{breach.count} files",
                    pair_id=ps.pair_id,
                    status="error",
                    detail=breach.describe(),
                    reason="delete fail-safe",
                )
            )

        if self._notify_callback:
            with contextlib.suppress(Exception):
                await self._notify_callback(
                    "delete_blocked",
                    {
                        "pair_id": ps.pair_id,
                        "message": verdict.describe(),
                        # The structured breach, not just the prose. A receiver can
                        # act on `ratio` -- 4213 of 5001 tracked files is a wiped
                        # source, 4213 of 4,000,000 is a folder cleanup -- and can act
                        # on nothing at all if given only a sentence.
                        "breaches": [
                            {
                                "direction": str(b.direction),
                                "count": b.count,
                                "limit": b.limit,
                                "tracked": b.tracked,
                                "ratio": round(b.ratio, 4),
                                "recent": b.recent,
                                "total_in_window": b.total_in_window,
                                "window_seconds": b.window_seconds,
                                "sample": list(b.sample),
                                "sample_truncated": len(b.sample) >= failsafe.SAMPLE_SIZE,
                            }
                            for b in verdict.breaches
                        ],
                        "pair_paused": True,
                        "resolution_required": True,
                    },
                )
        return False

    async def _maintenance_loop(self) -> None:
        """Prune old activity rows and hand free database pages back periodically.

        Runs on its own long cadence rather than in the poll loop: the poll
        interval defaults to 30 seconds, and issuing pragmas that often for the
        rest of the process lifetime buys nothing.
        """
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=MAINTENANCE_INTERVAL_SECONDS
                )
                return  # stop requested
            except TimeoutError:
                pass
            try:
                await self._db.maintain()
            except Exception:
                log.exception("Database maintenance failed")

    async def _remote_poll_loop(self, ps: PairStatus) -> None:
        """Poll for remote changes at the configured interval."""
        ct = await self._db.get_change_token(ps.pair_id)
        if not ct:
            return

        ps.change_token = ct.token
        interval = self._config.sync.poll_interval

        while not self._stop_event.is_set():
            if ps.paused:
                await asyncio.sleep(1)
                continue

            await self._poll_remote_once(ps)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except TimeoutError:
                pass

    async def _poll_remote_once(self, ps: PairStatus) -> bool:
        """One remote pass: poll, plan, execute. Serialised per pair.

        Shared by the poll loop and the catch-up a resume runs before it lets the
        local changes deferred during a pause through. Returns whether the pass
        completed; a failure has been logged and reported.
        """
        if ps.change_token is None:
            return True  # nothing to catch up with: the loops have not started
        poller = ps.poller or self._poller
        async with ps.remote_lock:
            started = time.monotonic()
            try:
                changes, new_token = await poller.poll_changes(ps.change_token)
                ps.change_token = new_token
                await self._db.upsert_change_token(
                    ChangeToken(pair_id=ps.pair_id, token=new_token)
                )
                if changes or ps.deferred_remote:
                    summary = await self._process_remote_changes(ps, changes)
                    ps.last_sync = datetime.now(UTC)
                    if summary is not None:
                        await self._report_pass(ps, summary, time.monotonic() - started)
            except Exception as exc:
                log.exception("Error polling remote changes for %s", ps.pair_id)
                await self._report_failure(ps, "Remote poll", exc)
                return False
        return True

    async def _process_remote_changes(
        self, ps: PairStatus, changes: list[RemoteChange]
    ) -> dict | None:
        """Convert remote changes to sync actions and execute them.

        Returns a summary of what happened, or ``None`` when nothing was attempted --
        so the caller can report a completed pass (#60).
        """
        if ps.deferred_remote:
            # A refused batch, kept (#68). A newer change for the same file wins.
            fresh = {rc.file_id for rc in changes}
            changes = [rc for fid, rc in ps.deferred_remote.items() if fid not in fresh] + list(changes)
            ps.deferred_remote.clear()

        stored_entries = {e.path: e for e in await self._db.get_all_entries(ps.pair_id)}

        # Build path mapping from remote_id -> stored path
        id_to_path: dict[str, str] = {}
        # Only track folder IDs (not file IDs) for parent matching.
        # A folder entry has local_md5=None (files always have an md5).
        tracked_folder_ids: set[str] = {ps.pair.remote_folder_id}
        for entry in stored_entries.values():
            if entry.remote_id:
                id_to_path[entry.remote_id] = entry.path
                if entry.local_md5 is None:
                    tracked_folder_ids.add(entry.remote_id)

        change_dicts: list[dict] = []
        for rc in changes:
            is_tracked = rc.file_id in id_to_path

            # For untracked files, check if their parent is a known folder
            # in our sync tree (not just any tracked entry).
            parent_path: str | None = None
            is_in_monitored_folder = False
            if not is_tracked and rc.parents:
                for pid in rc.parents:
                    if pid == ps.pair.remote_folder_id:
                        # Direct child of the sync root
                        parent_path = ""
                        is_in_monitored_folder = True
                        break
                    if pid in tracked_folder_ids and pid in id_to_path:
                        # Child of a tracked subfolder
                        parent_path = id_to_path[pid]
                        is_in_monitored_folder = True
                        break

            if not is_tracked and not is_in_monitored_folder:
                log.debug(
                    "Skipping change for unrelated file: %s (id=%s, parents=%s)",
                    rc.file_name, rc.file_id, rc.parents,
                )
                continue

            # Resolve the correct relative path within the sync tree.
            if is_tracked:
                path = id_to_path[rc.file_id]
            elif parent_path is not None and rc.file_name:
                # Build full relative path from parent's known path
                path = f"{parent_path}/{rc.file_name}" if parent_path else rc.file_name
            else:
                log.warning(
                    "Cannot resolve path for remote change: %s (id=%s)",
                    rc.file_name, rc.file_id,
                )
                continue

            change_dicts.append(
                {
                    "path": path,
                    "source": "remote",
                    "deleted": rc.removed or rc.trashed,
                    "md5": rc.md5,
                    "mtime": 0,
                    "mimeType": rc.mime_type or "",
                    "remote_id": rc.file_id,
                    "remote_info": {
                        "id": rc.file_id,
                        "name": rc.file_name,
                        "md5Checksum": rc.md5,
                        # The executor stores the remote hash from this key. With
                        # md5Checksum alone, a Dropbox download recorded none.
                        ps.hash_field: rc.md5,
                        "mimeType": rc.mime_type,
                        "modifiedTime": rc.modified_time,
                    },
                }
            )

        await self._note_unsynced_local_edits(ps, change_dicts, stored_entries)

        effective_strategy = ps.pair.conflict_strategy or self._config.sync.conflict_strategy
        actions = plan_continuous_sync(
            change_dicts,
            stored_entries,
            hold_conflicts=effective_strategy == "ask_user",
            comparable_hashes=ps.hash_field == "md5Checksum",
        )
        actions = apply_sync_rules(actions, ps.pair.sync_rules)
        actions = apply_strategy_overrides(actions, effective_strategy)
        actions = filter_actions_by_mode(actions, ps.pair.sync_mode)
        if ps.executor:
            if not await self._may_execute(ps, actions):
                # The change token has already moved past these changes, so
                # dropping them lost them until a restart (#68).
                for rc in changes:
                    ps.deferred_remote[rc.file_id] = rc
                return None
            actions, held = await self._resolve_conflicts(ps, actions, defer_ask_user=True)
            try:
                failed = await ps.executor.execute_all(actions)
            finally:
                for p in held:
                    ps.executor.release(p)
            self._requeue_kept(ps, actions)
            return summarise_actions(actions, failed)
        return None

    def _requeue_kept(self, ps: PairStatus, actions: list[SyncAction]) -> None:
        """Feed back the files a folder deletion kept, so they are uploaded again.

        They are queued like watcher events: a paused pair keeps them for resume.
        Their stored entries went with the folder, so each one plans as new.
        """
        if ps.watcher is None:
            return  # no live loop; the next start's full scan uploads them
        for action in actions:
            for rel in action.kept:
                if not ps.watcher.is_excluded(rel):
                    ps.watcher.changes.put_nowait(LocalChange(ChangeType.CREATED, rel))

    async def _note_unsynced_local_edits(
        self, ps: PairStatus, change_dicts: list[dict], stored_entries: dict[str, SyncEntry]
    ) -> None:
        """Record the local hash where it differs from the stored base (#66).

        The continuous planner otherwise decides a remote change from stored hashes
        alone, so a local edit the engine never saw (made while paused, in a batch
        the delete fail-safe refused, or lost by the watcher) looked unchanged, and
        the remote version was downloaded over it, or the file deleted. Only paths
        the planner would act on are hashed.
        """
        local_root = Path(ps.pair.local_path)
        present = _ExactPresence(local_root)
        for cd in change_dicts:
            stored = stored_entries.get(cd["path"])
            if stored is None or stored.local_md5 is None:
                continue  # untracked, or a folder
            if not cd["deleted"] and (not cd["md5"] or cd["md5"] == stored.remote_md5):
                continue  # the planner makes this a no-op anyway
            if ps.executor and ps.executor.is_held(cd["path"]):
                continue
            if not present(cd["path"]):
                continue
            file_path = local_root / cd["path"]
            if not file_path.is_file():
                continue
            try:
                md5 = await md5_hash(file_path)
                st = file_path.stat()
            except OSError:
                continue
            if md5 != stored.local_md5:
                cd["local_md5"] = md5
                cd["local_mtime"] = st.st_mtime
                cd["local_size"] = st.st_size

    async def _resolve_conflicts(
        self, ps: PairStatus, actions: list[SyncAction], *, defer_ask_user: bool = False
    ) -> tuple[list[SyncAction], list[str]]:
        """Turn each CONFLICT into the pair's strategy decision.

        Returns the resolved actions and the paths held for the caller to release
        once they have executed: keep_both copies the local file aside inside
        ``resolve()``, before the executor downloads the remote version over the
        original name, and the watcher must not read that as a user change.

        With ``defer_ask_user``, an ask_user conflict is passed through for the
        executor to mark, as the continuous path always did.
        """
        strategy = ps.pair.conflict_strategy or self._config.sync.conflict_strategy
        if strategy == "ask_user" and defer_ask_user:
            return actions, []
        local_root = Path(ps.pair.local_path)
        resolver = ConflictResolver(strategy)
        # Forward any pending user resolutions from the global resolver
        resolver._pending_resolutions = self._conflict_resolver._pending_resolutions
        resolved: list[SyncAction] = []
        held: list[str] = []
        try:
            for action in actions:
                if action.action != ActionType.CONFLICT:
                    resolved.append(action)
                    continue
                if ps.executor:
                    ps.executor.hold(action.path)
                    held.append(action.path)
                result = await resolver.resolve(
                    path=action.path,
                    local_path=local_root / action.path,
                    local_mtime=action.local_info.mtime if action.local_info else 0,
                    remote_mtime=_remote_mtime(action.remote_info),
                    conflict=ConflictRecord(
                        path=action.path,
                        pair_id=ps.pair_id,
                        local_md5=action.local_info.md5 if action.local_info else "",
                        remote_md5=action.remote_info.get("md5Checksum", "")
                        if action.remote_info
                        else "",
                    ),
                    notify_callback=self._notify_callback,
                )
                if not result:
                    continue
                # The resolver knows the path and the decision, not the remote
                # file. Without these a keep_both DOWNLOAD failed with "No remote
                # ID" right after the local copy had been renamed away, leaving
                # the original name empty.
                result.remote_info = result.remote_info or action.remote_info
                result.stored_entry = result.stored_entry or action.stored_entry
                result.local_info = result.local_info or action.local_info
                resolved.append(result)
                # Log the auto-resolution so it appears in the Activity tab (#41).
                # ask_user strategy leaves result=None (pending) — those are
                # logged by _mark_conflict in the executor instead.
                if strategy != "ask_user":
                    kept = "local" if result.action == ActionType.UPLOAD else "remote"
                    await self._db.add_log_entry(SyncLogEntry(
                        action="conflict",
                        path=action.path,
                        pair_id=ps.pair_id,
                        status="success",
                        detail=f"Auto-resolved ({strategy}): kept {kept} copy",
                    ))
        except BaseException:
            for p in held:
                if ps.executor:
                    ps.executor.release(p)
            raise
        return resolved, held

    # ── Public control methods ──────────────────────────────────────

    # ── Emergency stop (#54) ────────────────────────────────────────

    def _pairs_for_account(self, account_id: str | None) -> list[PairStatus]:
        """Pairs in scope for a stop. ``None`` means every pair."""
        if account_id is None:
            return list(self._pairs.values())
        return [ps for ps in self._pairs.values() if ps.pair.account_id == account_id]

    def is_stopped(self, ps: PairStatus) -> bool:
        """Whether this pair is halted by a global or per-account stop."""
        if self._config.sync.stopped:
            return True
        account = next(
            (a for a in self._config.accounts if a.email == ps.pair.account_id), None
        )
        return bool(account and account.stopped)

    async def emergency_stop(self, account_id: str | None = None) -> dict:
        """Halt activity now, for one account or everything.

        Cancels in-flight work rather than draining it. Provider SDK calls already
        inside ``asyncio.to_thread`` cannot be cancelled, so at most one transfer
        per worker keeps writing until it returns and its result is discarded —
        everything queued behind it stops immediately.

        The flag is persisted, so a restart does not resume what a user halted.
        """
        scope = self._pairs_for_account(account_id)
        if account_id is None:
            self._config.sync.stopped = True
        else:
            for account in self._config.accounts:
                if account.email == account_id:
                    account.stopped = True

        cancelled = 0
        for ps in scope:
            ps.pause()
            if ps.executor:
                cancelled += ps.executor.stop()
            if ps.watcher:
                with contextlib.suppress(Exception):
                    await ps.watcher.stop()

        try:
            self._config.save()
        except Exception:
            log.exception("Could not persist the emergency stop — it will not survive a restart")

        log.warning(
            "EMERGENCY STOP (%s): %d pair(s) halted, %d in-flight operation(s) cancelled",
            account_id or "all accounts",
            len(scope),
            cancelled,
        )
        if self._notify_callback:
            with contextlib.suppress(Exception):
                await self._notify_callback(
                    "activity_stopped",
                    {"account_id": account_id, "pairs": len(scope), "cancelled": cancelled},
                )
        return {
            "scope": account_id or "all",
            "pairs_stopped": len(scope),
            "operations_cancelled": cancelled,
        }

    async def emergency_resume(self, account_id: str | None = None) -> dict:
        """Undo :meth:`emergency_stop` for one account or everything.

        A per-account resume cannot override a global stop; the global one has to
        be lifted too, otherwise the button would appear to work and nothing would
        move.
        """
        if account_id is None:
            self._config.sync.stopped = False
            for account in self._config.accounts:
                account.stopped = False
        else:
            for account in self._config.accounts:
                if account.email == account_id:
                    account.stopped = False

        resumed = 0
        for ps in self._pairs_for_account(account_id):
            if self.is_stopped(ps):
                continue  # still held by a wider stop
            if ps.executor:
                ps.executor.resume()
            if ps.watcher:
                with contextlib.suppress(Exception):
                    await ps.watcher.start()
            self._resume(ps)
            resumed += 1

        try:
            self._config.save()
        except Exception:
            log.exception("Could not persist the resume")

        log.warning("Activity resumed (%s): %d pair(s)", account_id or "all accounts", resumed)
        if self._notify_callback:
            with contextlib.suppress(Exception):
                await self._notify_callback(
                    "activity_resumed", {"account_id": account_id, "pairs": resumed}
                )
        return {"scope": account_id or "all", "pairs_resumed": resumed}

    def stop_state(self) -> dict:
        """Current stop state, globally and per account."""
        return {
            "stopped": self._config.sync.stopped,
            "accounts": {a.email: a.stopped for a in self._config.accounts},
        }

    async def restore_stop_state(self) -> None:
        """Re-apply persisted stops at startup.

        Without this the flag would survive the restart but the daemon would sync
        anyway, which is the failure the persistence exists to prevent.
        """
        for ps in self._pairs.values():
            if self.is_stopped(ps):
                ps.pause()
                if ps.executor:
                    ps.executor.stop()
                log.warning(
                    "%s starts halted — activity was stopped before the last shutdown",
                    ps.pair_id,
                )

    async def resolve_conflict(self, conflict_id: int, resolution: str) -> dict:
        """Carry out a person's decision on a recorded conflict (#75).

        keep_local uploads the local copy over the remote file; keep_remote
        downloads the remote copy; keep_both copies the local file aside as a
        conflict copy, then downloads. The action goes through the same gate as
        every other, and the records for the path are marked resolved only once
        it succeeded.
        """
        from cloud_drive_sync.local.scanner import LocalFileInfo
        from cloud_drive_sync.sync.conflict import resolve_keep_both

        if resolution not in ("keep_local", "keep_remote", "keep_both"):
            raise ValueError(f"unknown resolution {resolution!r}")
        unresolved = await self._db.get_unresolved_conflicts()
        record = next((c for c in unresolved if c.id == conflict_id), None)
        if record is None:
            return {"status": "not_found", "conflict_id": conflict_id}
        ps = self._pairs.get(record.pair_id)
        if ps is None or ps.executor is None:
            return {"status": "not_found", "conflict_id": conflict_id, "detail": "the pair is not running"}

        entry = await self._db.get_sync_entry(record.path, record.pair_id)
        local_path = Path(ps.pair.local_path) / record.path
        remote_info = None
        if entry and entry.remote_id and ps.client is not None and hasattr(ps.client, "get_file"):
            try:
                remote_info = await ps.client.get_file(entry.remote_id)
            except Exception:
                log.debug("Could not read remote metadata for %s", record.path, exc_info=True)

        if record.kind == "deleted_remotely":
            # The remote copy is gone. keep_both keeps the only copy there is.
            if not local_path.is_file():
                return {"status": "failed", "conflict_id": conflict_id, "detail": "the local copy no longer exists"}
            st = local_path.stat()
            local_md5 = await md5_hash(local_path)
            if resolution == "keep_remote":
                if entry is None or entry.local_md5 != local_md5:
                    return {
                        "status": "failed",
                        "conflict_id": conflict_id,
                        "detail": "the local file changed since the question was asked; it was not deleted",
                    }
                action = SyncAction(
                    ActionType.DELETE_LOCAL,
                    record.path,
                    stored_entry=entry,
                    reason="deleted on the remote; the user chose to delete it here too",
                )
            else:
                # A new remote file: the stored id names the deleted one.
                action = SyncAction(
                    ActionType.UPLOAD,
                    record.path,
                    local_info=LocalFileInfo(md5=local_md5, mtime=st.st_mtime, size=st.st_size),
                    reason="deleted on the remote; the user chose to keep it",
                )
        elif resolution == "keep_local":
            if not local_path.is_file():
                return {"status": "failed", "conflict_id": conflict_id, "detail": "the local copy no longer exists"}
            st = local_path.stat()
            action = SyncAction(
                ActionType.UPLOAD,
                record.path,
                local_info=LocalFileInfo(md5=await md5_hash(local_path), mtime=st.st_mtime, size=st.st_size),
                remote_info=remote_info,
                stored_entry=entry,
                reason="conflict resolved: keep local",
            )
        else:
            if not entry or not entry.remote_id:
                return {"status": "failed", "conflict_id": conflict_id, "detail": "no remote copy is known"}
            action = SyncAction(
                ActionType.DOWNLOAD,
                record.path,
                remote_info=remote_info,
                stored_entry=entry,
                reason=f"conflict resolved: {resolution.replace('_', ' ')}",
            )

        if not await self._may_execute(ps, [action]):
            return {"status": "blocked", "conflict_id": conflict_id}
        held = record.path if resolution == "keep_both" and record.kind == "content" else None
        try:
            if held:
                ps.executor.hold(held)
                if local_path.is_file():
                    resolve_keep_both(local_path)
            failed = await ps.executor.execute_all([action])
        finally:
            if held:
                ps.executor.release(held)
        if failed:
            return {"status": "failed", "conflict_id": conflict_id, "detail": "the transfer failed; see the activity log"}

        for c in unresolved:
            if c.path == record.path and c.pair_id == record.pair_id:
                await self._db.resolve_conflict(c.id, resolution)
        await self._db.add_log_entry(SyncLogEntry(
            action="conflict",
            path=record.path,
            pair_id=record.pair_id,
            status="success",
            detail=f"Resolved by the user: {resolution.replace('_', ' ')}",
        ))
        return {"status": "resolved", "conflict_id": conflict_id, "resolution": resolution}

    async def approve_pending_deletions(self, pair_id: str) -> bool:
        """Let the next pass for ``pair_id`` delete without the fail-safe.

        The approval is consumed by that one pass, not stored as configuration —
        a user approving today's mass delete has not agreed to every future one.
        """
        if pair_id not in self._pairs:
            return False
        self._delete_overrides.add(pair_id)
        await self.resume_pair(pair_id)
        return True

    async def pause_pair(self, pair_id: str) -> bool:
        ps = self._pairs.get(pair_id)
        if not ps:
            return False
        ps.pause()
        log.info("Paused %s", pair_id)
        return True

    async def resume_pair(self, pair_id: str) -> bool:
        ps = self._pairs.get(pair_id)
        if not ps:
            return False
        self._resume(ps)
        log.info("Resumed %s", pair_id)
        return True

    async def pause_all(self) -> int:
        """Pause every registered pair, returning how many. Mirrors force_sync_all."""
        for ps in self._pairs.values():
            ps.pause()
        log.info("Paused all %d pair(s)", len(self._pairs))
        return len(self._pairs)

    async def resume_all(self) -> int:
        for ps in self._pairs.values():
            self._resume(ps)
        log.info("Resumed all %d pair(s)", len(self._pairs))
        return len(self._pairs)

    def _resume(self, ps: PairStatus) -> None:
        """Unpause ``ps``; deferred local changes wait for the remote catch-up.

        The order is the fix for #66. The local changes deferred during the pause
        are planned against stored hashes only, so replaying one before the
        remote catch-up would upload it over a remote edit made meanwhile. The
        remote pass goes first and sees the local edit on disk, which makes the
        file a conflict instead of a download. Then the deferred changes replay
        against the updated state.

        A pause that comes during the catch-up, a user's or the delete fail-safe's
        on the catch-up's own batch, sets ``paused`` again and is kept.
        """
        if not ps.paused:
            return
        if self.is_stopped(ps):
            # An emergency stop holds the pair; emergency_resume lifts it.
            log.info("%s stays halted: activity is stopped", ps.pair_id)
            return
        ps.catching_up = True
        ps.paused = False
        task = asyncio.create_task(self._catch_up(ps))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _catch_up(self, ps: PairStatus) -> None:
        """Poll until one remote pass succeeds, then release the deferred changes.

        A failed poll (the network is down at resume) is retried rather than
        taken as caught up: replaying the local changes without knowing the
        remote state is the overwrite this ordering prevents. Meanwhile local
        changes keep being deferred, which costs nothing while offline.
        """
        retry = min(5.0, float(self._config.sync.poll_interval))
        try:
            while not self._stop_event.is_set():
                if ps.paused:
                    return  # paused again; the next resume catches up
                if ps.needs_full_sync:
                    # The startup sync was refused, so nothing it planned ran.
                    # Re-plan from scratch: the approval, or the lifted stop, applies
                    # to what is missing now, not to a stale batch.
                    ps.needs_full_sync = False
                    await self._initial_sync(ps)
                    return
                if await self._poll_remote_once(ps):
                    return
                await asyncio.sleep(retry)
        finally:
            ps.catching_up = False

    async def force_sync(self, pair_id: str) -> bool:
        ps = self._pairs.get(pair_id)
        if not ps:
            return False
        asyncio.create_task(self._initial_sync(ps, is_manual=True))
        return True

    async def force_sync_all(self) -> None:
        for ps in self._pairs.values():
            asyncio.create_task(self._initial_sync(ps, is_manual=True))

    def get_status(self) -> dict:
        """Get a summary of all pairs' status."""
        result = {}
        for pid, ps in self._pairs.items():
            result[pid] = {
                "local_path": ps.pair.local_path,
                "remote_folder_id": ps.pair.remote_folder_id,
                "active": ps.active,
                "paused": ps.paused,
                "last_sync": ps.last_sync.isoformat() if ps.last_sync else None,
                "active_transfers": ps.executor.active_count if ps.executor else 0,
                "errors": ps.errors[-5:],
                "change_detection": self._change_mechanism(ps),
            }
        return result

    @staticmethod
    def _change_mechanism(ps: PairStatus) -> str:
        """How this pair learns about remote changes.

        Worth surfacing because the difference is large and invisible otherwise:
        push costs nothing per poll, while the ETag walk costs one PROPFIND per
        directory every interval (#56).
        """
        poller = ps.poller
        describe = getattr(poller, "describe_mechanism", None)
        if callable(describe):
            return describe()
        return "polling"

    def get_active_transfers(self) -> list[dict]:
        """Get live transfer info across all pairs."""
        transfers = []
        for pid, ps in self._pairs.items():
            if ps.executor:
                for path, info in ps.executor._active_transfers.items():
                    transfers.append({
                        "pair_id": pid,
                        "path": path,
                        **info,
                    })
        return transfers
