"""OneDrive AuthProvider: Microsoft sign-in with the device code flow, through MSAL.

The saved credentials hold the account and MSAL's token cache, inside the
encrypted credentials file, so a restart gets a token silently (#102). The
previous version kept only the first access token and rebuilt an
azure-identity ``DeviceCodeCredential`` with no cache, so every restart needed a
new device code, which went only to the daemon's stdout.

MSAL is used directly, not through azure-identity. azure-identity can keep its
cache only in a separate file (``TokenCachePersistenceOptions``), or in memory
through a private ``_cache`` argument, and it gives no handle to stop a
device-code wait. MSAL's public API has all three: ``SerializableTokenCache``,
``initiate_device_flow`` and ``acquire_token_by_device_flow``, which stops when
the flow's ``expires_at`` is set to 0. The saved account uses the format of
azure-identity's ``AuthenticationRecord.serialize()``.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from cloud_drive_sync.providers.base import AuthProvider, CloudClient
from cloud_drive_sync.util.logging import get_logger

log = get_logger("providers.onedrive.auth")

#: Microsoft Graph scopes for OneDrive access. The sign-in and every later token
#: request use the same list: a token cached for these scopes does not answer a
#: request for ``https://graph.microsoft.com/.default`` (measured), so mixing
#: them sent every request to the network. ``offline_access`` is not listed:
#: MSAL adds it, and refuses it when it is given (``ValueError``, measured).
SCOPES = ["Files.ReadWrite.All", "User.Read"]

#: ``common`` accepts work, school and personal Microsoft accounts. azure-identity
#: defaults to ``organizations``, which refuses personal accounts.
DEFAULT_TENANT = "common"
AUTHORITY_HOST = "login.microsoftonline.com"

#: There is no shared app registration: every user registers their own and gives
#: its client ID (#81). Empty on purpose.
DEFAULT_CLIENT_ID = ""

#: Read by the daemon when the request gives no client ID. The CLI reads it too,
#: from the shell, and sends it as ``client_id``.
CLIENT_ID_ENV = "CDS_ONEDRIVE_CLIENT_ID"

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# Credentials directory
CREDS_DIR = Path.home() / ".config" / "cloud-drive-sync" / "accounts"


class OneDriveSignInRequired(RuntimeError):
    """The saved sign-in cannot give a token: the user must sign in again."""


def _require_msal():
    try:
        import msal
    except ImportError:
        raise ImportError(
            "msal is required for OneDrive support. "
            "Install it with: pip install 'cloud-drive-sync[onedrive]'"
        ) from None
    return msal


def resolve_client_id(given: str | None = None) -> str:
    """The client ID to sign in with: the request's, else the environment's.

    Raises ``ValueError`` with what to do when there is none, or when it is not
    the GUID that Azure shows as "Application (client) ID". Called before any
    thread or network call, so a missing ID fails at once instead of as an
    opaque error from Microsoft (#81).
    """
    client_id = (given or "").strip() or os.environ.get(CLIENT_ID_ENV, "").strip()
    client_id = client_id or DEFAULT_CLIENT_ID
    if not client_id:
        raise ValueError(
            "OneDrive needs the client ID of your Azure app registration. Give it "
            f"with --client-id, in the Client ID field, or in {CLIENT_ID_ENV} in the "
            "daemon's environment. Refer to Provider Setup, OneDrive."
        )
    if not _GUID.match(client_id):
        raise ValueError(
            f"{client_id!r} is not a OneDrive client ID. Copy the Application (client) "
            "ID from the overview page of your Azure app registration. It looks like "
            "11111111-2222-3333-4444-555555555555."
        )
    return client_id


def _authority(tenant: str) -> str:
    return f"https://{AUTHORITY_HOST}/{tenant}"


def _record(account: dict, client_id: str) -> str:
    """The account, in the format of azure-identity's AuthenticationRecord."""
    return json.dumps(
        {
            "authority": account.get("environment", AUTHORITY_HOST),
            "clientId": client_id,
            "homeAccountId": account["home_account_id"],
            "tenantId": account.get("realm", ""),
            "username": account.get("username", ""),
            "version": "1.0",
        }
    )


def _creds_path(account_id: str) -> Path:
    # CREDS_DIR is read at call time, so a test or probe can point it elsewhere.
    return CREDS_DIR / f"onedrive_{account_id}.json"


def _write_creds(account_id: str, creds: dict) -> None:
    # Encrypted and owner-only. The salt is written beside the credentials
    # rather than in the shared data directory: these live under the config
    # directory, which is a separate volume in a container, and a shared salt
    # would mean the ciphertext and its only key could be restored apart.
    from cloud_drive_sync.auth.credentials import write_encrypted_json

    path = _creds_path(account_id)
    write_encrypted_json(path, creds, path.with_suffix(".salt"))


@dataclass
class DeviceCodeSignIn:
    """A device-code sign-in between showing the code and the user's approval."""

    verification_uri: str
    user_code: str
    expires_at: float
    message: str
    client_id: str
    tenant: str
    app: Any = field(repr=False)
    cache: Any = field(repr=False)
    flow: dict = field(repr=False)

    def cancel(self) -> None:
        """Stop the wait in ``finish_device_code`` within about a second.

        MSAL documents this: it polls until ``expires_at``, and checks it
        between polls.
        """
        self.flow["expires_at"] = 0


class _MsalCredential:
    """``get_token(*scopes)`` for OneDriveClient, from the saved MSAL cache.

    Never prompts. When the cache cannot give a token it raises
    ``OneDriveSignInRequired``, so a restart reports "sign in again" instead of
    starting a device code that nobody sees. A network error is raised as it is.

    The MSAL app is built on first use, not here: building it fetches the
    authority's metadata over the network (measured), and creating a client at
    startup must not need the network.
    """

    def __init__(self, creds: dict) -> None:
        self._creds = creds
        self._lock = threading.Lock()
        self._app = None
        self._cache = None

    def _load(self):
        msal = _require_msal()
        record_text = self._creds.get("authentication_record")
        cache_text = self._creds.get("token_cache")
        if not record_text or not cache_text:
            raise OneDriveSignInRequired(
                "This OneDrive account has no saved sign-in. Sign in again: "
                "cloud-drive-sync-daemon account add --provider onedrive"
            )
        self._record = json.loads(record_text)
        self._cache = msal.SerializableTokenCache()
        self._cache.deserialize(cache_text)
        self._app = msal.PublicClientApplication(
            self._creds.get("client_id") or self._record.get("clientId"),
            authority=_authority(self._creds.get("tenant_id") or DEFAULT_TENANT),
            token_cache=self._cache,
        )

    def get_token(self, *scopes: str) -> Any:
        with self._lock:
            if self._app is None:
                self._load()
            home = self._record.get("homeAccountId")
            account = next(
                (a for a in self._app.get_accounts() if a.get("home_account_id") == home),
                None,
            )
            result = None
            if account is not None:
                result = self._app.acquire_token_silent_with_error(
                    list(scopes or SCOPES), account=account
                )
            self._persist()
            if not result or "access_token" not in result:
                detail = (result or {}).get("error_description") or (result or {}).get("error")
                raise OneDriveSignInRequired(
                    "The OneDrive sign-in has expired"
                    + (f" ({detail})" if detail else "")
                    + ". Sign in again: cloud-drive-sync-daemon account add --provider onedrive"
                )
            return SimpleNamespace(
                token=result["access_token"],
                expires_on=int(time.time()) + int(result.get("expires_in", 0)),
            )

    def _persist(self) -> None:
        """Write a changed cache back, so a rotated refresh token is not lost."""
        if self._cache is None or not self._cache.has_state_changed:
            return
        self._creds["token_cache"] = self._cache.serialize()
        account_id = self._creds.get("account_id")
        if not account_id:
            # Still signing in: save_credentials writes the file, with this cache.
            return
        try:
            _write_creds(account_id, self._creds)
        except Exception as exc:
            log.warning("Could not save the refreshed OneDrive token for %s: %s", account_id, exc)


class OneDriveAuth(AuthProvider):
    """Handles OneDrive authentication with the device code flow."""

    def __init__(self, client_id: str = "") -> None:
        self._client_id = client_id or DEFAULT_CLIENT_ID

    def begin_device_code(self, client_id: str | None = None) -> DeviceCodeSignIn:
        """Ask Microsoft for a device code. Returns at once, without waiting.

        ``client_id`` overrides the one this instance was built with; with
        neither, ``CDS_ONEDRIVE_CLIENT_ID`` is used.
        """
        client_id = resolve_client_id(client_id or self._client_id)
        msal = _require_msal()
        tenant = DEFAULT_TENANT
        cache = msal.SerializableTokenCache()
        app = msal.PublicClientApplication(
            client_id, authority=_authority(tenant), token_cache=cache
        )
        flow = app.initiate_device_flow(scopes=list(SCOPES))
        if "user_code" not in flow:
            raise RuntimeError(
                "Microsoft did not start the sign-in: "
                + str(flow.get("error_description") or flow.get("error") or flow)
            )
        return DeviceCodeSignIn(
            verification_uri=flow.get("verification_uri", ""),
            user_code=flow["user_code"],
            expires_at=float(flow.get("expires_at", time.time() + flow.get("expires_in", 900))),
            message=flow.get("message", ""),
            client_id=client_id,
            tenant=tenant,
            app=app,
            cache=cache,
            flow=flow,
        )

    @staticmethod
    def finish_device_code(signin: DeviceCodeSignIn) -> dict:
        """Wait for the user's approval, then return the credentials to save.

        Blocks until the user approves, the code expires, or ``signin.cancel()``.
        """
        result = signin.app.acquire_token_by_device_flow(signin.flow)
        if "access_token" not in result:
            if signin.flow.get("expires_at", 1) == 0:
                raise RuntimeError("The OneDrive sign-in was cancelled.")
            raise RuntimeError(
                "The OneDrive sign-in did not complete: "
                + str(result.get("error_description") or result.get("error") or "no token")
            )
        accounts = signin.app.get_accounts()
        if not accounts:
            raise RuntimeError("The OneDrive sign-in returned no account.")
        log.info("Microsoft device code authorization successful")
        return {
            "type": "device_code",
            "client_id": signin.client_id,
            "tenant_id": signin.tenant,
            "authentication_record": _record(accounts[0], signin.client_id),
            "token_cache": signin.cache.serialize(),
        }

    def run_auth_flow(self, headless: bool = False, extra: dict | None = None) -> Any:
        """Sign in with the device code flow and wait for the approval.

        The device code flow works the same with and without a browser on this
        machine, so ``headless`` does not change it. The browser flow that
        ``headless=False`` used to run could never start (it asked for
        ``offline_access``) and listened on a port on the daemon's machine.
        """
        signin = self.begin_device_code((extra or {}).get("client_id"))
        log.info(
            "To sign in, visit %s and enter code: %s",
            signin.verification_uri,
            signin.user_code,
        )
        print(f"\nTo sign in, visit: {signin.verification_uri}")
        print(f"Enter code: {signin.user_code}\n")
        return self.finish_device_code(signin)

    def save_credentials(self, creds: Any, account_id: str) -> None:
        """Save OneDrive credentials to disk."""
        # Recorded in the credentials, so a token refresh after a restart knows
        # which file to write the new cache to.
        if isinstance(creds, dict):
            creds["account_id"] = account_id
        _write_creds(account_id, creds)
        log.info("Saved OneDrive credentials for %s", account_id)

    def load_credentials(self, account_id: str) -> Any | None:
        """Load OneDrive credentials from disk."""
        creds_path = _creds_path(account_id)
        # Reads an encrypted file, and transparently upgrades one written before
        # encryption landed — the upgrade has to happen on read, because
        # save_credentials only runs when an account is added.
        from cloud_drive_sync.auth.credentials import read_encrypted_json

        data = read_encrypted_json(
            creds_path,
            creds_path.with_suffix(".salt"),
            label=f"OneDrive credentials for {account_id}",
        )
        if data is not None:
            log.debug("Loaded OneDrive credentials for %s", account_id)
        return data

    def delete_credentials(self, account_id: str) -> None:
        # The salt sibling has to go too, or it is left behind pointing at nothing.
        creds_path = _creds_path(account_id)
        creds_path.unlink(missing_ok=True)
        creds_path.with_suffix(".salt").unlink(missing_ok=True)

    async def create_client(self, creds: Any) -> CloudClient:
        """Create an OneDriveClient from saved credentials."""
        from cloud_drive_sync.providers.onedrive.client import OneDriveClient

        return OneDriveClient(self._build_credential(creds))

    async def get_account_email(self, client: CloudClient) -> str:
        """Get the account email from the connected client."""
        about = await client.get_about()
        return about.get("user", {}).get("emailAddress", "unknown")

    def _build_credential(self, creds: dict[str, Any]) -> Any:
        """A credential that gets tokens from the saved sign-in, never by prompting.

        A file with no saved sign-in (one written before #102) is refused here,
        offline, so the daemon registers no client and the account shows as
        disconnected. The credential itself is lazy and would have looked fine.
        """
        if not creds.get("authentication_record") or not creds.get("token_cache"):
            raise OneDriveSignInRequired(
                "This OneDrive account has no saved sign-in. Sign in again: "
                "cloud-drive-sync-daemon account add --provider onedrive"
            )
        return _MsalCredential(creds)
