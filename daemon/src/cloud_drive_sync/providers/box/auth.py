"""Box AuthProvider implementation."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from cloud_drive_sync.auth.pending import new_state
from cloud_drive_sync.providers.base import (
    AuthProvider,
    AuthUrlReady,
    CloudClient,
    extract_auth_code,
)
from cloud_drive_sync.util.logging import get_logger

log = get_logger("providers.box.auth")

_CONFIG_DIR = Path.home() / ".config" / "cloud-drive-sync"
_BOX_CREDENTIALS_DIR = _CONFIG_DIR / "box"


class BoxAuth(AuthProvider):
    """Handles Box OAuth2 authentication using box-sdk-gen."""

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret

    def _get_client_config(self) -> tuple[str, str]:
        """Get client ID and secret from instance, env, or config file."""
        import os

        client_id = self._client_id or os.environ.get("BOX_CLIENT_ID")
        client_secret = self._client_secret or os.environ.get("BOX_CLIENT_SECRET")

        if not client_id or not client_secret:
            config_path = _CONFIG_DIR / "box_client_config.json"
            if config_path.exists():
                config = json.loads(config_path.read_text())
                client_id = client_id or config.get("client_id")
                client_secret = client_secret or config.get("client_secret")

        if not client_id or not client_secret:
            raise ValueError(
                "Box client_id and client_secret are required. "
                "Set BOX_CLIENT_ID and BOX_CLIENT_SECRET environment variables, "
                f"or create {_CONFIG_DIR / 'box_client_config.json'} with "
                '{"client_id": "...", "client_secret": "..."}.'
            )
        return client_id, client_secret

    def run_auth_flow(self, headless: bool = False, extra: dict | None = None) -> Any:
        from box_sdk_gen import BoxOAuth, GetAuthorizeUrlOptions, OAuthConfig

        client_id, client_secret = self._get_client_config()

        oauth = BoxOAuth(OAuthConfig(client_id=client_id, client_secret=client_secret))
        # A random state per sign-in, checked when the code comes back (#104).
        # Box uses no PKCE here, so the state is what ties the code to this
        # sign-in. Without the option, the URL carried no state at all.
        state = new_state()
        auth_url = oauth.get_authorize_url(options=GetAuthorizeUrlOptions(state=state))

        if headless:
            print(f"Visit this URL to authorize:\n{auth_url}")
        else:
            import webbrowser
            webbrowser.open(auth_url)
            print(f"Opened browser for authorization. URL: {auth_url}")

        # No TTY — HTTP API context; hand the flow to the caller.
        if not sys.stdin.isatty():
            log.info("No TTY detected, returning auth URL for two-step flow")
            raise AuthUrlReady(auth_url, flow=(oauth, client_id, client_secret), state=state)

        auth_code = extract_auth_code(
            input("Paste the redirect URL or the code: "), expected_state=state
        )
        return self._finish(oauth, auth_code, client_id, client_secret)

    @classmethod
    def exchange_code(cls, code: str, flow: Any, state: str | None = None) -> Any:
        """Finish a two-step sign-in: exchange the pasted code on its own flow.

        ``flow`` and ``state`` come from the daemon's pending sign-in (#104).
        Parsing fails before Box is called, so a refused redirect or a paste with
        no code leaves the flow usable.
        """
        auth_code = extract_auth_code(code, expected_state=state)
        oauth, client_id, client_secret = flow
        return cls._finish(oauth, auth_code, client_id, client_secret)

    @staticmethod
    def _finish(oauth: Any, auth_code: str, client_id: str, client_secret: str) -> dict:
        token = oauth.get_tokens_authorization_code_grant(auth_code)
        log.info("Box OAuth2 authorization successful")
        return {
            "access_token": token.access_token,
            "refresh_token": token.refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
        }

    def save_credentials(self, creds: Any, account_id: str) -> None:
        _BOX_CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
        creds_path = _BOX_CREDENTIALS_DIR / f"{account_id}.json"
        # Encrypted and owner-only, with the salt beside the credentials rather than
        # in the shared data directory — these live under the config directory, a
        # separate volume in a container, so a shared salt could be restored apart
        # from the ciphertext it is the only key for.
        from cloud_drive_sync.auth.credentials import write_encrypted_json

        write_encrypted_json(creds_path, creds, creds_path.with_suffix(".salt"))
        log.info("Saved Box credentials for account %s", account_id)

    def load_credentials(self, account_id: str) -> Any | None:
        creds_path = _BOX_CREDENTIALS_DIR / f"{account_id}.json"
        # Also upgrades a pre-encryption plaintext file on read, since
        # save_credentials only runs when an account is added.
        from cloud_drive_sync.auth.credentials import read_encrypted_json

        return read_encrypted_json(
            creds_path,
            creds_path.with_suffix(".salt"),
            label=f"Box credentials for {account_id}",
        )

    def delete_credentials(self, account_id: str) -> None:
        creds_path = _BOX_CREDENTIALS_DIR / f"{account_id}.json"
        creds_path.unlink(missing_ok=True)
        creds_path.with_suffix(".salt").unlink(missing_ok=True)

    async def create_client(self, creds: Any) -> CloudClient:
        from box_sdk_gen import BoxClient as SdkBoxClient
        from box_sdk_gen import BoxOAuth, OAuthConfig
        from box_sdk_gen.schemas import AccessToken

        oauth = BoxOAuth(
            OAuthConfig(
                client_id=creds["client_id"],
                client_secret=creds["client_secret"],
            )
        )
        token = AccessToken(
            access_token=creds["access_token"],
            refresh_token=creds.get("refresh_token"),
        )
        sdk_client = SdkBoxClient(auth=oauth).with_extra_headers({})
        # Authenticate with existing tokens
        oauth._token_storage.store(token)

        from cloud_drive_sync.providers.box.client import BoxClient

        return BoxClient(sdk_client)

    async def get_account_email(self, client: CloudClient) -> str:
        about = await client.get_about()
        return about.get("user", {}).get("emailAddress", "unknown")
