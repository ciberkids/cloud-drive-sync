"""Abstract base classes for cloud storage providers."""

from __future__ import annotations

import secrets
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit


class AuthUrlReady(Exception):
    """The first step of a two-step sign-in is done: the user must open ``url``.

    Raised when the daemon has no terminal to ask for the code. It carries what
    the second step needs, so the daemon can hold it per sign-in instead of in
    one class-level slot per provider (#104):

    - ``flow``: whatever the provider needs to finish (an OAuth flow object).
    - ``state``: the OAuth ``state`` written into ``url``, or None when the
      provider sends no redirect back (Dropbox shows the code on its own page).
    """

    def __init__(self, url: str, *, flow: Any = None, state: str | None = None) -> None:
        self.url = url
        self.flow = flow
        self.state = state
        super().__init__(url)


def _same_state(expected: str, presented: str) -> bool:
    # As bytes: compare_digest raises on a non-ASCII str, and the presented value
    # comes from whatever the user pasted.
    return secrets.compare_digest(expected.encode("utf-8"), presented.encode("utf-8"))


def extract_auth_code(pasted: str, expected_state: str | None = None) -> str:
    """Return the OAuth authorization code from what the user pasted.

    The web UI and the CLI ask for the address the browser lands on after sign-in
    (``http://localhost/?code=...``), and some providers show a bare code on their
    own page instead, so both have to work for every provider that takes a pasted
    code (#81). Dropbox and Box used to send the whole URL to the SDK as the code.

    The URL is parsed, not pattern-matched: ``parse_qs`` decodes the value, and a
    Google code contains ``/``, which arrives as ``%2F``. Anything that is not an
    ``http(s)`` URL with a host is taken as the code itself.

    Raises ``ValueError`` when the paste is empty, when the redirect carries an
    ``error`` (the user refused, or the provider rejected the request), or when a
    URL has no ``code`` — sending such a URL to the provider as the code only
    produces an opaque ``invalid_grant``.

    With ``expected_state``, a URL whose ``state`` is a different value is refused
    too: it is the redirect of another sign-in, an old one or someone else's
    (#104). A bare code carries no state, so it is not checked.
    """
    text = (pasted or "").strip()
    if not text:
        raise ValueError("No authorization code was given.")

    parts = urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return text

    params = parse_qs(parts.query)
    if expected_state is not None and "state" in params:
        if not _same_state(expected_state, params["state"][0]):
            raise ValueError(
                "The pasted URL belongs to a different sign-in. Paste the address "
                "from the sign-in that you started last, or start again."
            )
    if "error" in params:
        detail = (params.get("error_description") or params["error"])[0]
        raise ValueError(f"The provider did not grant access: {detail}")

    code = (params.get("code") or [""])[0].strip()
    if not code:
        raise ValueError(
            "The pasted URL has no 'code' parameter. Paste the full address that the "
            "browser shows after you allow access, or paste only the code."
        )
    return code


class CloudClient(ABC):
    """Abstract interface for cloud storage API operations."""

    # ── Provider capability properties ──────────────────────────────

    @property
    @abstractmethod
    def supports_trash(self) -> bool:
        """Whether the provider supports a trash/recycle bin."""

    @property
    @abstractmethod
    def supports_export(self) -> bool:
        """Whether the provider supports exporting native docs (e.g. Google Docs)."""

    @property
    @abstractmethod
    def hash_field(self) -> str:
        """The metadata field name containing the file hash.

        Examples: "md5Checksum", "content_hash", "sha1Hash", "quickXorHash"
        """

    @property
    @abstractmethod
    def hash_algorithm(self) -> str:
        """The hash algorithm identifier.

        Examples: "md5", "sha1", "content_hash", "quickxor"
        """

    @property
    @abstractmethod
    def folder_mime_type(self) -> str | None:
        """The MIME type that indicates a folder, or None for path-based providers."""

    @property
    @abstractmethod
    def native_doc_mimes(self) -> frozenset[str]:
        """Set of MIME types that are native docs (can't be downloaded as binary)."""

    # ── Core file operations ────────────────────────────────────────

    @abstractmethod
    async def list_files(
        self,
        folder_id: str = "root",
        page_token: str | None = None,
        page_size: int = 100,
        query: str | None = None,
    ) -> dict[str, Any]:
        """List files in a folder.

        Returns a dict with 'files' list and optional 'nextPageToken'.
        """

    @abstractmethod
    async def get_file(self, file_id: str) -> dict[str, Any]:
        """Get metadata for a single file."""

    @abstractmethod
    async def create_file(
        self,
        name: str,
        parent_id: str,
        content_path: str | None = None,
        mime_type: str | None = None,
        is_folder: bool = False,
    ) -> dict[str, Any]:
        """Create a file or folder."""

    @abstractmethod
    async def update_file(
        self,
        file_id: str,
        content_path: str | None = None,
        mime_type: str | None = None,
        new_name: str | None = None,
    ) -> dict[str, Any]:
        """Update a file's content and/or metadata."""

    @abstractmethod
    async def delete_file(self, file_id: str) -> None:
        """Permanently delete a file."""

    @abstractmethod
    async def trash_file(self, file_id: str) -> dict[str, Any]:
        """Move a file to trash."""

    @abstractmethod
    async def list_all_recursive(
        self, folder_id: str = "root", prefix: str = ""
    ) -> list[dict[str, Any]]:
        """Recursively list all files and folders, adding a 'relativePath' field."""

    @abstractmethod
    async def get_about(self) -> dict[str, Any]:
        """Get storage quota and user info."""

    @abstractmethod
    async def find_child_folder(self, parent_id: str, name: str) -> str | None:
        """Find a child folder by name within a parent.

        Returns the folder ID if found, None otherwise.
        """

    @abstractmethod
    async def move_file(
        self,
        file_id: str,
        new_parent_id: str,
        new_name: str | None = None,
    ) -> dict[str, Any]:
        """Move a file to a new parent folder and optionally rename it."""

    # ── Optional methods with default implementations ───────────────

    async def move_folder(
        self,
        folder_id: str,
        new_parent_id: str,
        new_name: str | None = None,
    ) -> dict[str, Any]:
        """Move a folder to a new parent folder and optionally rename it.

        Most providers move a folder and a file with the same call, so this
        default is ``move_file``. Override it where the API keeps folders apart:
        Box has separate ids and endpoints for files and folders (#71).
        """
        return await self.move_file(
            file_id=folder_id, new_parent_id=new_parent_id, new_name=new_name
        )

    async def export_file(self, file_id: str, mime_type: str) -> bytes:
        """Export a native doc to a specific format. Only for providers with supports_export."""
        raise NotImplementedError(f"{type(self).__name__} does not support export")

    async def list_shared_drives(self) -> list[dict[str, Any]]:
        """List shared/team drives. Not all providers support this."""
        return []

    async def list_all_files(self, folder_id: str = "root") -> list[dict[str, Any]]:
        """List all files in a folder, handling pagination."""
        all_files: list[dict[str, Any]] = []
        page_token = None
        while True:
            result = await self.list_files(folder_id=folder_id, page_token=page_token)
            all_files.extend(result.get("files", []))
            page_token = result.get("nextPageToken")
            if not page_token:
                break
        return all_files


class CloudFileOps(ABC):
    """Abstract interface for high-level file transfer operations."""

    @abstractmethod
    async def upload_file(
        self,
        local_path: Path,
        remote_parent: str,
        remote_name: str | None = None,
        existing_id: str | None = None,
        progress_callback: Any = None,
        resume_uri: str | None = None,
    ) -> dict[str, Any]:
        """Upload a local file to the cloud.

        Returns metadata dict including at minimum 'id' and the hash field.
        Transfer stats should be included as '_transfer_speed', '_transfer_size',
        '_transfer_elapsed' keys.

        If *resume_uri* is provided, attempt to resume an interrupted resumable
        upload from where it left off.
        """

    @abstractmethod
    async def download_file(
        self,
        remote_id: str,
        local_path: Path,
        progress_callback: Any = None,
        resume_from: int = 0,
        temp_path: str | None = None,
    ) -> tuple[Path, float, int, float]:
        """Download a file from the cloud.

        Returns (local_path, avg_speed, size, elapsed).

        If *resume_from* > 0, continue downloading from that byte offset,
        appending to the file at *temp_path*.
        """

    @abstractmethod
    async def delete_remote(self, remote_id: str, trash: bool = True) -> None:
        """Delete or trash a remote file."""


class CloudChangePoller(ABC):
    """Abstract interface for remote change detection."""

    @abstractmethod
    async def get_start_page_token(self) -> str:
        """Get the initial token for change polling."""

    @abstractmethod
    async def poll_changes(self, page_token: str) -> tuple[list, str]:
        """Poll for changes since the given token.

        Returns (list_of_changes, new_token). Changes should be RemoteChange-compatible.
        """

    async def poll_loop(
        self, page_token: str, interval: float, callback, stop_event
    ) -> str:
        """Continuously poll at the given interval. Default implementation."""
        import asyncio

        current_token = page_token
        while not stop_event.is_set():
            try:
                changes, current_token = await self.poll_changes(current_token)
                if changes:
                    await callback(changes, current_token)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Error during change polling")

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                pass

        return current_token


class AuthProvider(ABC):
    """Abstract interface for provider authentication."""

    @abstractmethod
    def run_auth_flow(self, headless: bool = False, extra: dict | None = None) -> Any:
        """Run the authentication flow. Returns provider-specific credentials.

        *extra* carries pre-supplied credentials for non-OAuth providers so the
        daemon can complete auth without a TTY.  OAuth providers may ignore it.
        """

    @abstractmethod
    def save_credentials(self, creds: Any, account_id: str) -> None:
        """Save credentials for a specific account."""

    @abstractmethod
    def load_credentials(self, account_id: str) -> Any | None:
        """Load credentials for a specific account."""

    def delete_credentials(self, account_id: str) -> None:
        """Delete the stored credentials for an account.

        Each provider knows where it put them, which is the point: removing an
        account used to delete a hardcoded Google Drive credential path regardless
        of which provider was being removed. So taking away a Dropbox account wiped
        the Google credentials for the same address — breaking an account the user
        had not touched — while leaving the Dropbox ones on disk.

        The default is a no-op that says so, rather than silence: a provider without
        an implementation leaves live credentials behind after the account is gone,
        and that should be visible in the log rather than assumed.
        """
        from cloud_drive_sync.util.logging import get_logger

        get_logger("providers.base").warning(
            "%s does not implement delete_credentials; credentials for %s may remain "
            "on disk after the account was removed",
            type(self).__name__,
            account_id,
        )

    @abstractmethod
    async def create_client(self, creds: Any) -> CloudClient:
        """Create a CloudClient from credentials."""

    @abstractmethod
    async def get_account_email(self, client: CloudClient) -> str:
        """Get the account email/identifier from a connected client."""
