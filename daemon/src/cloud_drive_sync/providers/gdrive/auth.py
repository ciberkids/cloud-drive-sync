"""Google Drive AuthProvider implementation."""

from __future__ import annotations

from typing import Any

from cloud_drive_sync.auth.pending import new_state
from cloud_drive_sync.providers.base import (
    AuthProvider,
    AuthUrlReady,
    CloudClient,
    extract_auth_code,
)
from cloud_drive_sync.util.logging import get_logger

log = get_logger("providers.gdrive.auth")


class GoogleDriveAuth(AuthProvider):
    """Handles Google Drive OAuth2 authentication."""

    def run_auth_flow(self, headless: bool = False, extra: dict | None = None) -> Any:
        from cloud_drive_sync.auth.oauth import run_oauth_flow

        if headless:
            return self._run_console_flow()
        return run_oauth_flow()

    def _run_console_flow(self) -> Any:
        """Run OAuth flow in headless/console mode.

        Uses a manual code-entry flow: prints the authorization URL,
        the user visits it on any device, authorizes, and pastes back
        the code. This works in Docker, SSH, and any environment where
        a local HTTP redirect server would be unreachable.
        """
        import sys

        from cloud_drive_sync.auth.oauth import _create_oauth_flow

        log.info("Starting OAuth2 headless flow...")
        flow = _create_oauth_flow()

        # Always use http://localhost redirect — Google redirects to
        # http://localhost?code=... which the user copies back.
        # Works regardless of reverse proxy, Docker port mapping, or domain.
        flow.redirect_uri = "http://localhost"

        # A random state per sign-in, checked when the code comes back (#104).
        # The flow sends no PKCE challenge, so the state is what ties the code
        # to this sign-in.
        state = new_state()
        auth_uri, _ = flow.authorization_url(
            prompt="consent",
            access_type="offline",
            state=state,
        )

        # If stdin is not a TTY (e.g., HTTP API, Docker without -it), hand the
        # flow to the caller, which holds it until the code comes back.
        if not sys.stdin.isatty():
            log.info("No TTY detected, returning auth URL for two-step flow")
            raise AuthUrlReady(auth_uri, flow=flow, state=state)

        print(f"\nVisit this URL to authorize:\n\n  {auth_uri}\n")
        print("Sign in, click 'Allow'.")
        print("Your browser will redirect to a localhost URL that won't load.")
        print("Copy the FULL URL from your browser's address bar and paste it here.\n")
        sys.stdout.flush()
        response = input("Paste the redirect URL (or just the code): ").strip()

        # Accept either the full redirect URL or just the code
        code = extract_auth_code(response, expected_state=state)
        flow.fetch_token(code=code)
        log.info("OAuth2 headless authorization successful")
        return flow.credentials

    @staticmethod
    def exchange_code(code: str, flow: Any, state: str | None = None) -> Any:
        """Finish a two-step sign-in: exchange the pasted code on its own flow.

        ``flow`` and ``state`` come from the daemon's pending sign-in, not from a
        class-level slot (#104). Parsing fails before the provider is called, so
        a refused redirect or a paste with no code leaves the flow usable.
        """
        code = extract_auth_code(code, expected_state=state)
        flow.fetch_token(code=code)
        log.info("OAuth2 code exchange successful")
        return flow.credentials

    def save_credentials(self, creds: Any, account_id: str) -> None:
        from cloud_drive_sync.auth.credentials import save_account_credentials

        save_account_credentials(creds, account_id)

    def load_credentials(self, account_id: str) -> Any | None:
        from cloud_drive_sync.auth.credentials import load_account_credentials

        return load_account_credentials(account_id)

    def delete_credentials(self, account_id: str) -> None:
        from cloud_drive_sync.util.paths import account_credentials_path

        account_credentials_path(account_id).unlink(missing_ok=True)

    async def create_client(self, creds: Any) -> CloudClient:
        from cloud_drive_sync.providers.gdrive.client import GoogleDriveClient

        return GoogleDriveClient(creds)

    async def get_account_email(self, client: CloudClient) -> str:
        about = await client.get_about()
        return about.get("user", {}).get("emailAddress", "unknown")
