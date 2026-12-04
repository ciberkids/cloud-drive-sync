"""The OneDrive sign-in survives a restart (#102).

``_build_credential`` rebuilt a ``DeviceCodeCredential`` from the saved file with
no token cache and no account, so after a restart the first request started a
new device-code sign-in, printed to the daemon's stdout, and blocked a worker
thread until the code expired. The saved file held only the first access token.

Two more faults, measured against the real libraries (azure-identity 1.27.1,
msal 1.39.0) in a throwaway environment, made the sign-in fail before that:

- The scopes included ``offline_access``. MSAL reserves it and raises
  ``ValueError: You cannot use any scope value that is reserved`` before any
  request, so the sign-in never started.
- azure-identity's default tenant is ``organizations``, which refuses personal
  Microsoft accounts, the usual OneDrive account.

Now the sign-in keeps the account (an azure-identity style authentication
record) and MSAL's token cache, both inside the existing encrypted credentials
file. A restart rebuilds the client from them and gets a token silently. A token
refresh writes the new cache back to the same file. MSAL is used directly: it is
the library azure-identity wraps, and only MSAL exposes the cache and a way to
stop a device-code wait without private API.

msal is an optional extra and absent in CI, so a fake module tree stands in. It
refuses reserved scopes the way the real one does.
"""

from __future__ import annotations

import json
import sys

import pytest

from cloud_drive_sync.providers.onedrive import auth as od_auth
from tests.fake_msal import ACCOUNT, make_fake_msal

CLIENT_ID = "00000000-0000-0000-0000-0000000000c1"

@pytest.fixture
def fake_msal(monkeypatch):
    fake = make_fake_msal()
    monkeypatch.setitem(sys.modules, "msal", fake)
    return fake


@pytest.fixture
def creds_dir(tmp_path, monkeypatch):
    # Never the real ~/.config: CREDS_DIR is bound at import.
    path = tmp_path / "accounts"
    monkeypatch.setattr(od_auth, "CREDS_DIR", path)
    return path


def _signed_in(account_id: str = "someone@outlook.com") -> dict:
    auth = od_auth.OneDriveAuth(client_id=CLIENT_ID)
    creds = auth.run_auth_flow(headless=True)
    auth.save_credentials(creds, account_id)
    return creds


async def _restarted_client(account_id: str = "someone@outlook.com"):
    """What the daemon does at startup: a fresh instance loads, another builds."""
    creds = od_auth.OneDriveAuth().load_credentials(account_id)
    assert creds is not None
    return await od_auth.OneDriveAuth().create_client(creds)


def test_the_record_and_the_token_cache_are_saved_in_the_encrypted_file(fake_msal, creds_dir):
    creds = _signed_in()

    record = json.loads(creds["authentication_record"])
    assert record["homeAccountId"] == ACCOUNT["home_account_id"]
    assert record["username"] == ACCOUNT["username"]
    assert record["clientId"] == CLIENT_ID
    assert "RT-1" in creds["token_cache"]

    path = creds_dir / "onedrive_someone@outlook.com.json"
    assert b"RT-1" not in path.read_bytes(), "the refresh token is on disk in plaintext"
    assert sorted(p.name for p in creds_dir.iterdir()) == [
        "onedrive_someone@outlook.com.json",
        "onedrive_someone@outlook.com.salt",
    ], "a second, separate token cache was written"


async def test_a_restart_gets_a_token_without_a_new_device_code(fake_msal, creds_dir):
    _signed_in()
    assert len(fake_msal.device_flows) == 1

    client = await _restarted_client()
    token = await client._get_token()

    assert token == "AT-2"
    assert len(fake_msal.device_flows) == 1, "the restart started a new device-code sign-in"


async def test_a_refreshed_token_is_written_back(fake_msal, creds_dir):
    _signed_in()
    client = await _restarted_client()

    await client._get_token()

    saved = od_auth.OneDriveAuth().load_credentials("someone@outlook.com")
    assert "RT-2" in saved["token_cache"], "the rotated refresh token was lost"
    assert "RT-1" not in saved["token_cache"]


async def test_creating_the_client_makes_no_network_call(fake_msal, creds_dir):
    """msal fetches the authority's metadata when the app is built (measured)."""
    _signed_in()
    apps_before = len(fake_msal.apps)

    await _restarted_client()

    assert len(fake_msal.apps) == apps_before


@pytest.mark.parametrize(
    "saved",
    [
        # What the old code saved: the first access token, nothing to refresh.
        {"type": "device_code", "client_id": CLIENT_ID, "token": "old", "expires_on": 1},
        {"type": "interactive", "client_id": CLIENT_ID, "token": "old", "expires_on": 1},
    ],
)
async def test_without_a_saved_cache_the_answer_is_sign_in_again(
    fake_msal, creds_dir, saved, capsys
):
    # Refused when the client is built, so the daemon's startup registers no
    # client and the account shows as disconnected, not as connected and failing.
    with pytest.raises(od_auth.OneDriveSignInRequired, match="account add --provider onedrive"):
        await od_auth.OneDriveAuth().create_client(saved)

    assert fake_msal.device_flows == [], "a device code was started in the background"
    assert fake_msal.apps == [], "checking the saved sign-in needed the network"
    assert capsys.readouterr().out == ""


async def test_an_account_without_a_saved_sign_in_shows_as_disconnected(
    fake_msal, creds_dir, monkeypatch
):
    from cloud_drive_sync.config import Account
    from cloud_drive_sync.daemon import Daemon
    from cloud_drive_sync.providers.registry import get

    # The real msal is absent here, so the provider registered as unavailable,
    # and the daemon would skip the account before building anything.
    monkeypatch.setattr(get("onedrive"), "available", True)
    monkeypatch.setattr(
        od_auth.OneDriveAuth,
        "load_credentials",
        lambda self, account_id: {"type": "device_code", "client_id": CLIENT_ID, "token": "old"},
    )
    clients: dict = {}
    account = Account(email="someone@outlook.com", provider="onedrive")

    with pytest.raises(od_auth.OneDriveSignInRequired):
        await Daemon()._load_account_client(account, clients, None, None)

    # The caller logs it and moves on; list_accounts reports no client as
    # "disconnected".
    assert clients == {}


async def test_a_network_failure_is_not_reported_as_sign_in_again(fake_msal, creds_dir):
    _signed_in()
    client = await _restarted_client()
    fake_msal.silent_error = ConnectionError("network is unreachable")

    with pytest.raises(ConnectionError):
        await client._get_token()


def test_personal_microsoft_accounts_can_sign_in(fake_msal, creds_dir):
    _signed_in()

    authority = fake_msal.apps[0].authority
    assert authority.endswith("/common"), authority
    assert "organizations" not in authority


async def test_no_reserved_scope_reaches_msal_and_the_client_asks_for_the_same(
    fake_msal, creds_dir
):
    _signed_in()  # would raise ValueError on offline_access, as msal does
    client = await _restarted_client()

    await client._get_token()

    signed_in_with = fake_msal.device_flows[0]
    assert sorted(signed_in_with) == ["Files.ReadWrite.All", "User.Read"]
    # ".default" missed the cached token for these scopes (measured), so every
    # request would have gone to the network.
    assert fake_msal.silent_scopes[-1] == signed_in_with
