"""Execute planned sync actions with concurrency control."""

from __future__ import annotations

import asyncio
import contextlib
import os
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from cloud_drive_sync.db.database import Database
from cloud_drive_sync.db.models import (
    ConflictRecord,
    FileState,
    PartialTransfer,
    SyncEntry,
    SyncLogEntry,
)
from cloud_drive_sync.drive.operations import FileOperations, _format_size, _format_speed
from cloud_drive_sync.local.hasher import md5_hash
from cloud_drive_sync.sync.planner import ActionType, SyncAction
from cloud_drive_sync.util.logging import get_logger

log = get_logger("sync.executor")


class SyncExecutor:
    """Executes sync actions with bounded concurrency and error handling."""

    def __init__(
        self,
        ops: FileOperations,
        db: Database,
        local_root: Path,
        pair_id: str,
        remote_folder_id: str = "root",
        max_concurrent: int = 4,
        drive_client=None,
        notify_callback=None,
    ) -> None:
        self._ops = ops
        self._db = db
        self._local_root = local_root
        self._pair_id = pair_id
        self._remote_folder_id = remote_folder_id
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._active_count = 0
        self._drive_client = drive_client
        self._notify_callback = notify_callback
        # Cache of remote folder paths -> Drive folder IDs
        self._folder_cache: dict[str, str] = {}
        # Serialize folder creation to prevent duplicate folders from races
        self._mkdir_lock = asyncio.Lock()
        # Live transfer tracking: path -> {bytes, total, speed, direction}
        self._active_transfers: dict[str, dict] = {}
        # In-flight action tasks, so an emergency stop can cancel them (#54).
        self._inflight: set[asyncio.Task] = set()
        self._stopped = False
        # Local paths the daemon itself is changing (downloads, local deletes,
        # keep_both renames). The local change loop leaves them alone: while a
        # download replaces a file, its path can be absent but tracked, which
        # reads exactly like a user deletion and would trash the remote copy
        # being downloaded. Counted, because two actions can hold one path.
        self._held: dict[str, int] = {}

    # A path stays held this long after the daemon's own change ends: watcher
    # events are debounced, so the event for that change can arrive after it.
    def hold(self, path: str) -> None:
        """Mark a local path as being changed by the daemon itself."""
        self._held[path] = self._held.get(path, 0) + 1

    def release(self, path: str) -> None:
        count = self._held.get(path, 0) - 1
        if count > 0:
            self._held[path] = count
        else:
            self._held.pop(path, None)

    def is_held(self, path: str) -> bool:
        """Whether the daemon is writing this path right now.

        Only while the write runs. A 5 s grace after it used to apply too, and
        a user's edit inside it was ignored until the next start (#77). It is not
        needed: the stored entry is updated before the path is released, and a
        deletion is decided from the disk, so a late event about the daemon's own
        write plans nothing. The engine re-checks events skipped during a write.
        """
        return path in self._held

    @property
    def active_count(self) -> int:
        return self._active_count

    async def execute_all(self, actions: list[SyncAction]) -> list[SyncAction]:
        """Execute a batch of sync actions concurrently.

        Returns list of failed actions.
        """
        # Filter out noops
        real_actions = [a for a in actions if a.action != ActionType.NOOP]
        if not real_actions:
            return []

        if self._stopped:
            # Backstop only — the engine gates before calling. Returns an empty
            # failure list because nothing was attempted: reporting these as
            # failures would fill ps.errors, and the UI, with hundreds of false
            # errors from one deliberate stop.
            log.warning(
                "Refusing %d actions for %s: activity is stopped",
                len(real_actions),
                self._pair_id,
            )
            return []

        log.info("Executing %d sync actions", len(real_actions))
        # Folder deletions run after the rest of the batch. Run alongside it, a
        # folder delete removed the children whose own deletes then failed with
        # "not found" (Box, and the providers that address by path), and a local
        # folder's safe delete raced the child deletes inside it.
        later_ids = {
            id(a) for a in real_actions
            if a.is_directory and a.action in (ActionType.DELETE_REMOTE, ActionType.DELETE_LOCAL)
        }
        phases = [
            [a for a in real_actions if id(a) not in later_ids],
            [a for a in real_actions if id(a) in later_ids],
        ]
        ordered: list[SyncAction] = []
        results: list = []
        for phase in phases:
            if not phase:
                continue
            ordered += phase
            if self._stopped:
                # Stopped during the first phase: the rest is not started.
                results += [asyncio.CancelledError() for _ in phase]
                continue
            # Real Tasks rather than bare coroutines, so cancel_all() has something
            # to cancel. gather() on coroutines wraps them itself and gives no handle.
            tasks = [asyncio.create_task(self._execute_one(action)) for action in phase]
            self._inflight.update(tasks)
            try:
                results += await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                self._inflight.difference_update(tasks)

        failed: list[SyncAction] = []
        for action, result in zip(ordered, results):
            if isinstance(result, asyncio.CancelledError):
                # Emergency stop, not a failure. Left unlogged as an error so the
                # activity log does not fill with noise from one stop press.
                failed.append(action)
                continue
            if isinstance(result, Exception):
                log.error("Action %s on %s failed: %s", action.action.value, action.path, result)
                failed.append(action)
                await self._log_action(action, "error", str(result))
            else:
                detail = ""
                if action.action.value == "move" and action.dest_path:
                    dest = action.dest_path.replace("\\", "/")
                    src_name = action.path.split("/")[-1]
                    dst_name = dest.split("/")[-1]
                    if src_name != dst_name:
                        detail = f"Renamed → {dst_name}"
                    else:
                        detail = f"Moved → {dest}"
                await self._log_action(action, "ok", detail)

        log.info(
            "Execution complete: %d succeeded, %d failed",
            len(real_actions) - len(failed),
            len(failed),
        )
        return failed

    def stop(self) -> int:
        """Cancel everything in flight and refuse new work. Returns tasks cancelled.

        Cancellation reaches every awaitable immediately. Provider SDK calls that
        are already inside ``asyncio.to_thread`` cannot be cancelled — a thread has
        no such mechanism — so those keep running until they return, and their
        results are discarded. The byte flow for one in-progress transfer per
        worker may therefore continue briefly; everything queued behind it stops
        at once.
        """
        self._stopped = True
        cancelled = 0
        for task in list(self._inflight):
            if not task.done():
                task.cancel()
                cancelled += 1
        self._active_transfers.clear()
        return cancelled

    def resume(self) -> None:
        """Allow work again after :meth:`stop`."""
        self._stopped = False

    @property
    def stopped(self) -> bool:
        return self._stopped

    async def _execute_one(self, action: SyncAction) -> None:
        """Execute a single action under the semaphore."""
        writes_locally = action.action in (ActionType.DOWNLOAD, ActionType.DELETE_LOCAL)
        if writes_locally:
            self.hold(action.path)
        try:
            await self._execute_one_held(action)
        finally:
            if writes_locally:
                self.release(action.path)

    async def _execute_one_held(self, action: SyncAction) -> None:
        async with self._semaphore:
            self._active_count += 1
            # Register transfer immediately so the UI can see it
            direction = action.action.value  # upload, download, mkdir, delete_local, delete_remote
            size = 0
            if action.action == ActionType.UPLOAD and action.local_info:
                size = action.local_info.size
            elif action.action == ActionType.DOWNLOAD and action.remote_info:
                size = int(action.remote_info.get("size", 0) or 0)
            self._active_transfers[action.path] = {
                "bytes": 0,
                "total": size,
                "speed": 0,
                "speed_formatted": "",
                "direction": direction,
            }
            try:
                match action.action:
                    case ActionType.UPLOAD:
                        await self._do_upload(action)
                    case ActionType.DOWNLOAD:
                        await self._do_download(action)
                    case ActionType.MKDIR:
                        await self._do_mkdir(action)
                    case ActionType.DELETE_LOCAL:
                        await self._do_delete_local(action)
                    case ActionType.DELETE_REMOTE:
                        await self._do_delete_remote(action)
                    case ActionType.MOVE:
                        await self._do_move(action)
                    case ActionType.CONFLICT:
                        await self._mark_conflict(action)
                    case _:
                        log.warning("Unhandled action type: %s", action.action)
            finally:
                self._active_count -= 1
                self._active_transfers.pop(action.path, None)

    async def _ensure_remote_dirs(self, rel_path: str) -> str:
        """Create any intermediate remote folders for a nested path.

        Returns the folder ID of the immediate parent folder.
        Uses client.find_child_folder() for provider-agnostic folder lookup.
        """
        parts = PurePosixPath(rel_path).parts[:-1]  # directory components only
        if not parts:
            return self._remote_folder_id

        if not self._drive_client:
            log.warning("No cloud client, cannot create remote directories for %s", rel_path)
            return self._remote_folder_id

        async with self._mkdir_lock:
            current_parent = self._remote_folder_id
            accumulated = ""
            for part in parts:
                accumulated = f"{accumulated}/{part}" if accumulated else part
                if accumulated in self._folder_cache:
                    current_parent = self._folder_cache[accumulated]
                    continue

                # Use provider-agnostic folder lookup
                folder_id = await self._drive_client.find_child_folder(current_parent, part)

                if folder_id is None:
                    # Create the folder
                    created = await self._drive_client.create_file(
                        name=part, parent_id=current_parent, is_folder=True
                    )
                    folder_id = created["id"]
                    log.debug("Created remote folder %s -> %s", accumulated, folder_id)

                self._folder_cache[accumulated] = folder_id
                current_parent = folder_id

        return current_parent

    async def _do_mkdir(self, action: SyncAction) -> None:
        """Create directory locally and/or remotely and record it as synced."""
        local_path = self._sanitize_path(action.path)
        local_path.mkdir(parents=True, exist_ok=True)

        remote_id = None
        if action.remote_info:
            remote_id = action.remote_info.get("id")
        elif self._drive_client:
            # Local-only directory — create it on the remote side too.
            # _ensure_remote_dirs expects a file path and creates its parent dirs,
            # so we append a dummy child to create the directory itself.
            dummy_child = action.path.replace(os.sep, "/") + "/_"
            remote_id = await self._ensure_remote_dirs(dummy_child)
            # remote_id is now the ID of the directory we wanted to create

        now = datetime.now(UTC)
        entry = SyncEntry(
            path=action.path,
            pair_id=self._pair_id,
            local_md5=None,
            remote_md5=None,
            remote_id=remote_id,
            state=FileState.SYNCED,
            local_mtime=local_path.stat().st_mtime if local_path.exists() else 0,
            remote_mtime=0,
            last_synced=now,
        )
        await self._db.upsert_sync_entry(entry)
        log.debug("Created local directory %s", action.path)

    def _progress_callback(self, path: str, direction: str, bytes_done: int, total: int, speed: float):
        """Called from upload/download threads to report progress."""
        existing_total = self._active_transfers.get(path, {}).get("total", 0)
        self._active_transfers[path] = {
            "bytes": bytes_done,
            "total": total if total > 0 else existing_total,
            "speed": speed,
            "speed_formatted": _format_speed(speed) if speed > 0 else "",
            "direction": direction,
        }
        if self._notify_callback:
            import asyncio
            try:
                loop = asyncio.get_event_loop()
                loop.call_soon_threadsafe(
                    lambda: asyncio.ensure_future(self._notify_callback("transfer_progress", {
                        "pair_id": self._pair_id,
                        "path": path,
                        "direction": direction,
                        "bytes": bytes_done,
                        "total": total,
                        "speed": speed,
                        "speed_formatted": _format_speed(speed),
                    }))
                )
            except RuntimeError:
                pass

    async def _do_upload(self, action: SyncAction) -> None:
        local_path = self._sanitize_path(action.path)
        if not local_path.exists():
            raise FileNotFoundError(f"Local file missing: {local_path}")

        existing_id = action.stored_entry.remote_id if action.stored_entry else None

        # Check if this is a re-upload of a converted native doc
        remote_native_mime = None
        if action.stored_entry and hasattr(action.stored_entry, 'remote_native_mime'):
            remote_native_mime = action.stored_entry.remote_native_mime

        # Always ensure intermediate directories exist before uploading.
        # Even for updates (existing_id set), the remote parent may have been
        # deleted since the DB entry was recorded (e.g. after a Nextcloud wipe
        # or service restart) — skipping _ensure_remote_dirs would cause a 404.
        parent_id = await self._ensure_remote_dirs(
            action.path.replace(os.sep, "/")
        )

        # Check for a partial transfer record to resume
        partial = await self._db.get_partial_transfer(action.path, self._pair_id)
        resume_uri = partial.upload_uri if partial and partial.direction == "upload" else None

        def on_progress(bytes_sent, total, speed):
            self._progress_callback(action.path, "upload", bytes_sent, total, speed)

        try:
            result = await self._ops.upload_file(
                local_path=local_path,
                remote_parent=parent_id,
                remote_name=action.path.replace(os.sep, "/").split("/")[-1],
                existing_id=existing_id,
                progress_callback=on_progress,
                resume_uri=resume_uri,
            )
        except Exception:
            # Save partial transfer state for future resume
            file_size = local_path.stat().st_size
            pt = PartialTransfer(
                path=action.path,
                pair_id=self._pair_id,
                direction="upload",
                remote_id=existing_id,
                upload_uri=resume_uri,
                bytes_transferred=0,
                total_size=file_size,
            )
            await self._db.upsert_partial_transfer(pt)
            raise

        # Upload succeeded — remove any partial transfer record
        if partial:
            await self._db.delete_partial_transfer(action.path, self._pair_id)

        # Extract transfer stats from result
        transfer_speed = result.pop("_transfer_speed", 0)
        transfer_size = result.pop("_transfer_size", 0)
        result.pop("_transfer_elapsed", None)

        # Store speed detail for the log entry
        action._transfer_detail = f"{_format_size(transfer_size)} at {_format_speed(transfer_speed)}"

        # Get the hash from the provider's hash field
        hash_field = "md5Checksum"
        if hasattr(self._drive_client, 'hash_field'):
            hash_field = self._drive_client.hash_field

        now = datetime.now(UTC)
        stat = local_path.stat()
        entry = SyncEntry(
            path=action.path,
            pair_id=self._pair_id,
            local_md5=action.local_info.md5 if action.local_info else None,
            remote_md5=result.get(hash_field),
            remote_id=result["id"],
            state=FileState.SYNCED,
            local_mtime=stat.st_mtime,
            remote_mtime=stat.st_mtime,
            last_synced=now,
            remote_native_mime=remote_native_mime,
        )
        await self._db.upsert_sync_entry(entry)
        log.debug("Uploaded %s -> %s", action.path, result["id"])

    def _sanitize_path(self, rel_path: str) -> Path:
        """Resolve a relative path and ensure it stays within the sync root.

        Prevents path traversal attacks (e.g. '../../../etc/passwd').
        """
        resolved = (self._local_root / rel_path).resolve()
        if not resolved.is_relative_to(self._local_root.resolve()):
            raise ValueError(
                f"Path traversal detected: '{rel_path}' escapes sync root"
            )
        return resolved

    async def _do_download(self, action: SyncAction) -> None:
        remote_id = None
        if action.remote_info:
            remote_id = action.remote_info.get("id")
        elif action.stored_entry:
            remote_id = action.stored_entry.remote_id

        if not remote_id:
            raise ValueError(f"No remote ID for download: {action.path}")

        # Check if this is a native doc export
        remote_mime = None
        if action.remote_info:
            remote_mime = action.remote_info.get("mimeType") or ""

        local_path = self._sanitize_path(action.path)
        remote_native_mime = None

        if (
            remote_mime
            and self._drive_client
            and hasattr(self._drive_client, 'supports_export')
            and self._drive_client.supports_export
        ):
            from cloud_drive_sync.providers.gdrive.conversion import get_export_info
            export_info = get_export_info(remote_mime)
            if not export_info and remote_mime.startswith("application/vnd.google-apps."):
                log.warning(
                    "Skipping non-exportable Google native type %r: %s",
                    remote_mime, action.path,
                )
                return
            if export_info:
                export_mime, ext = export_info
                # Download via export
                data = await self._drive_client.export_file(remote_id, export_mime)
                export_path = local_path.with_suffix(ext)
                export_path.parent.mkdir(parents=True, exist_ok=True)
                export_path.write_bytes(data)
                remote_native_mime = remote_mime

                from cloud_drive_sync.local.hasher import md5_hash
                md5 = await md5_hash(export_path)
                stat = export_path.stat()

                action._transfer_detail = f"{_format_size(len(data))} (exported)"
                now = datetime.now(UTC)
                entry = SyncEntry(
                    path=action.path,
                    pair_id=self._pair_id,
                    local_md5=md5,
                    remote_md5=None,  # Native docs don't have md5
                    remote_id=remote_id,
                    state=FileState.SYNCED,
                    local_mtime=stat.st_mtime,
                    remote_mtime=stat.st_mtime,
                    last_synced=now,
                    remote_native_mime=remote_native_mime,
                )
                await self._db.upsert_sync_entry(entry)
                log.debug("Exported %s <- %s (as %s)", action.path, remote_id, ext)
                return

        def on_progress(bytes_received, total, speed):
            self._progress_callback(action.path, "download", bytes_received, total, speed)

        # Check for a partial transfer record to resume
        partial = await self._db.get_partial_transfer(action.path, self._pair_id)
        resume_from = 0
        resume_temp_path = None
        if partial and partial.direction == "download":
            resume_from = partial.bytes_transferred
            resume_temp_path = partial.temp_path

        try:
            _, avg_speed, size, _ = await self._ops.download_file(
                remote_id, local_path, progress_callback=on_progress,
                resume_from=resume_from, temp_path=resume_temp_path,
            )
        except Exception:
            # Save partial transfer state for future resume
            pt = PartialTransfer(
                path=action.path,
                pair_id=self._pair_id,
                direction="download",
                remote_id=remote_id,
                bytes_transferred=0,
                total_size=0,
                temp_path=resume_temp_path,
            )
            await self._db.upsert_partial_transfer(pt)
            raise

        # Download succeeded — remove any partial transfer record
        if partial:
            await self._db.delete_partial_transfer(action.path, self._pair_id)

        action._transfer_detail = f"{_format_size(size)} at {_format_speed(avg_speed)}"

        from cloud_drive_sync.local.hasher import md5_hash

        md5 = await md5_hash(local_path)
        stat = local_path.stat()

        # Get the hash from the provider's hash field
        hash_field = "md5Checksum"
        if hasattr(self._drive_client, 'hash_field'):
            hash_field = self._drive_client.hash_field

        # The file was read back after it was written, so an edit made in between
        # would be recorded as the synced version, and the edit itself never
        # uploaded. Where the remote hash is an MD5 it says what was downloaded:
        # the base is that, and the edit shows as a local change.
        downloaded_md5 = (action.remote_info or {}).get("md5Checksum") if hash_field == "md5Checksum" else None
        if downloaded_md5 and md5 != downloaded_md5:
            log.info("%s changed while it was downloaded; keeping the edit as a local change", action.path)
            md5 = downloaded_md5

        now = datetime.now(UTC)
        entry = SyncEntry(
            path=action.path,
            pair_id=self._pair_id,
            local_md5=md5,
            remote_md5=action.remote_info.get(hash_field) if action.remote_info else md5,
            remote_id=remote_id,
            state=FileState.SYNCED,
            local_mtime=stat.st_mtime,
            remote_mtime=stat.st_mtime,
            last_synced=now,
        )
        await self._db.upsert_sync_entry(entry)
        log.debug("Downloaded %s <- %s", action.path, remote_id)

    async def _do_move(self, action: SyncAction) -> None:
        """Execute a MOVE action: rename/move a file on the remote side."""
        if not action.stored_entry or not action.stored_entry.remote_id:
            raise ValueError(f"No remote ID for move: {action.path}")
        if not action.dest_path:
            raise ValueError(f"No dest_path for move: {action.path}")
        if not self._drive_client:
            raise ValueError("No cloud client available for move operation")

        remote_id = action.stored_entry.remote_id
        dest_path = action.dest_path.replace(os.sep, "/")
        new_name = dest_path.split("/")[-1]

        # Ensure destination parent directories exist
        new_parent_id = await self._ensure_remote_dirs(dest_path)

        if action.is_directory:
            # A folder has its own call: on Box a folder id is not a file id
            # (#71). The default in CloudClient is move_file.
            result = await self._drive_client.move_folder(
                folder_id=remote_id,
                new_parent_id=new_parent_id,
                new_name=new_name,
            )
        else:
            result = await self._drive_client.move_file(
                file_id=remote_id,
                new_parent_id=new_parent_id,
                new_name=new_name,
            )

        if action.is_directory:
            # The cached ids are keyed by path; both names now point elsewhere.
            self._forget_folders(action.path)
            self._forget_folders(action.dest_path)
            # One remote call moved the folder with everything in it, and the
            # children kept their remote ids: only their stored paths change.
            moved = await self._db.move_sync_subtree(
                action.path,
                action.dest_path,
                self._pair_id,
                old_remote_id=remote_id,
                new_remote_id=result.get("id"),
            )
            log.debug(
                "Moved folder %s -> %s (remote %s, %d entries)",
                action.path, action.dest_path, remote_id, moved,
            )
            return

        # Delete old DB entry
        await self._db.delete_sync_entry(action.path, self._pair_id)

        # Get hash field
        hash_field = "md5Checksum"
        if hasattr(self._drive_client, 'hash_field'):
            hash_field = self._drive_client.hash_field

        # Insert new DB entry for the destination path
        local_path = self._sanitize_path(action.dest_path)
        now = datetime.now(UTC)
        stat = local_path.stat() if local_path.exists() else None
        entry = SyncEntry(
            path=action.dest_path,
            pair_id=self._pair_id,
            local_md5=action.local_info.md5 if action.local_info else None,
            remote_md5=result.get(hash_field),
            remote_id=result["id"],
            state=FileState.SYNCED,
            local_mtime=stat.st_mtime if stat else 0,
            remote_mtime=stat.st_mtime if stat else 0,
            last_synced=now,
        )
        await self._db.upsert_sync_entry(entry)
        log.debug("Moved %s -> %s (remote %s)", action.path, action.dest_path, remote_id)

    async def _do_delete_local(self, action: SyncAction) -> None:
        local_path = self._sanitize_path(action.path)
        if local_path.exists():
            if local_path.is_dir():
                action.kept = await self._delete_synced_tree(action.path, local_path)
            else:
                local_path.unlink()
            log.debug("Deleted local %s", action.path)
        await self._db.delete_sync_entry(action.path, self._pair_id)
        # Also clean up any child entries if this was a directory
        await self._db.delete_sync_entries_by_prefix(action.path, self._pair_id)
        self._forget_folders(action.path)

    async def _delete_synced_tree(self, rel: str, root: Path) -> list[str]:
        """Delete a folder the remote deleted, but only the copies it had.

        This was one rmtree. An edit not yet synced, or a file never uploaded at
        all, went with it (#66). A file is deleted only when its content matches
        the stored synced version. Everything else stays, together with the
        folders that hold it, and is returned for the engine to upload again.
        """
        prefix = rel.rstrip("/") + "/"
        stored = {
            e.path: e
            for e in await self._db.get_all_entries(self._pair_id)
            if e.path.startswith(prefix)
        }
        kept: list[str] = []
        for dirpath, _dirnames, filenames in os.walk(root, topdown=False):
            for name in filenames:
                full = Path(dirpath) / name
                rel_file = full.relative_to(self._local_root).as_posix()
                entry = stored.get(rel_file)
                try:
                    synced = bool(entry and entry.local_md5) and await md5_hash(full) == entry.local_md5
                except OSError:
                    synced = False
                if synced:
                    full.unlink()
                else:
                    kept.append(rel_file)
            with contextlib.suppress(OSError):
                Path(dirpath).rmdir()  # only succeeds once it is empty
        if kept:
            log.warning(
                "Remote deleted %s; kept %d local file(s) in it that were not synced: %s",
                rel, len(kept), ", ".join(kept[:5]),
            )
        return kept

    def _forget_folders(self, rel: str) -> None:
        """Drop cached remote folder ids at or under ``rel``."""
        prefix = rel.rstrip("/") + "/"
        for key in [k for k in self._folder_cache if k == rel or k.startswith(prefix)]:
            del self._folder_cache[key]

    async def _do_delete_remote(self, action: SyncAction) -> None:
        remote_id = action.stored_entry.remote_id if action.stored_entry else None
        if not remote_id:
            # Stale DB entry with no remote_id (e.g. from a broken migration).
            # Nothing to delete on the remote side — clean up the local record.
            log.warning(
                "DELETE_REMOTE for %s has no remote_id — cleaning stale DB entry",
                action.path,
            )
            if action.stored_entry:
                await self._db.delete_sync_entry(action.path, self._pair_id)
            return
        if action.is_directory and hasattr(self._ops, "delete_remote_folder"):
            # Box keeps folders apart from files (#97); the other providers
            # delete a folder with the same call as a file.
            await self._ops.delete_remote_folder(remote_id)
        else:
            await self._ops.delete_remote(remote_id, trash=True)
        await self._db.delete_sync_entry(action.path, self._pair_id)
        # Also clean up any child entries if this was a directory
        await self._db.delete_sync_entries_by_prefix(action.path, self._pair_id)
        log.debug("Deleted remote %s (%s)", action.path, remote_id)

    async def _mark_conflict(self, action: SyncAction) -> None:
        hash_field = getattr(self._drive_client, "hash_field", None) or "md5Checksum"
        remote_hash = (action.remote_info or {}).get(hash_field) or ""
        local_md5 = action.local_info.md5 if action.local_info else ""
        entry = action.stored_entry
        if entry is None:
            # No base yet (a file on both sides at the first sync). Without an
            # entry the next local edit would plan as a brand-new upload, next to
            # the remote file, instead of waiting for the decision.
            entry = SyncEntry(
                path=action.path,
                pair_id=self._pair_id,
                local_md5=local_md5 or None,
                remote_md5=remote_hash or None,
                remote_id=(action.remote_info or {}).get("id"),
            )
        entry.state = FileState.CONFLICT
        await self._db.upsert_sync_entry(entry)

        # Recorded for a person to decide (#75). Nothing recorded conflicts before,
        # so the Conflicts page, `conflicts` and get_conflicts were always empty,
        # and an ask_user conflict could never be resolved.
        unresolved = await self._db.get_unresolved_conflicts(self._pair_id)
        if not any(c.path == action.path for c in unresolved):
            record = ConflictRecord(
                path=action.path,
                pair_id=self._pair_id,
                local_md5=local_md5 or (entry.local_md5 or ""),
                remote_md5=remote_hash or (entry.remote_md5 or ""),
                kind=action.conflict_kind,
            )
            record.id = await self._db.add_conflict(record)
            if self._notify_callback:
                try:
                    await self._notify_callback("conflict_detected", {
                        "id": record.id,
                        "kind": record.kind,
                        "path": record.path,
                        "pair_id": record.pair_id,
                        "local_md5": record.local_md5,
                        "remote_md5": record.remote_md5,
                    })
                except Exception:
                    log.debug("conflict_detected notification failed", exc_info=True)
        log.warning("Conflict flagged: %s", action.path)
        await self._log_action(action, "error", "Both sides modified — conflict pending resolution")

    async def _log_action(self, action: SyncAction, status: str, detail: str) -> None:
        # Include transfer speed info if available
        if not detail and hasattr(action, "_transfer_detail"):
            detail = action._transfer_detail
        entry = SyncLogEntry(
            action=action.action.value,
            path=action.path,
            pair_id=self._pair_id,
            status=status,
            detail=detail,
            reason=action.reason or "",
        )
        await self._db.add_log_entry(entry)
