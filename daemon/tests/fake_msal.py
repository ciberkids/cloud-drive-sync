"""A stand-in for the ``msal`` package, which is an optional extra absent in CI.

It covers the public calls the OneDrive provider makes, and behaves like
msal 1.39.0 where that matters to the tests (measured in a throwaway venv):

- Reserved scopes (``offline_access``, ``openid``, ``profile``) raise
  ``ValueError`` before any request.
- ``acquire_token_by_device_flow`` polls until the user approves, the code
  expires, or the caller sets the flow's ``expires_at`` to 0.
- ``acquire_token_silent_with_error`` returns ``None`` when the cache has
  nothing to refresh with.

Install it with ``monkeypatch.setitem(sys.modules, "msal", make_fake_msal())``.
"""

from __future__ import annotations

import json
import threading
import time
from types import ModuleType

RESERVED = {"openid", "profile", "offline_access"}
ACCOUNT = {
    "home_account_id": "uid-1.9188040d-6c67-4c5b-b112-36a304b66dad",
    "environment": "login.microsoftonline.com",
    "realm": "9188040d-6c67-4c5b-b112-36a304b66dad",
    "username": "someone@outlook.com",
}


class FakeTokenCache:
    """A token cache: its whole state is what serialize() returns."""

    def __init__(self) -> None:
        self.state: dict = {}
        self.has_state_changed = False

    def serialize(self) -> str:
        self.has_state_changed = False
        return json.dumps(self.state)

    def deserialize(self, blob: str) -> None:
        self.state = json.loads(blob)
        self.has_state_changed = False


def make_fake_msal(*, wait_for_approval: bool = False) -> ModuleType:
    """A fake ``msal`` module.

    With ``wait_for_approval``, the device-code wait blocks until
    ``fake.approve.set()`` (the user approves) or until the flow is cancelled.
    Without it, the user approves at once.
    """
    fake = ModuleType("msal")
    fake.apps = []  # type: ignore[attr-defined]
    fake.device_flows = []  # type: ignore[attr-defined]
    fake.silent_scopes = []  # type: ignore[attr-defined]
    fake.silent_error = None  # type: ignore[attr-defined]
    fake.initiate_error = None  # type: ignore[attr-defined]
    fake.approve = threading.Event()  # type: ignore[attr-defined]
    fake.waiting = threading.Event()  # type: ignore[attr-defined]
    if not wait_for_approval:
        fake.approve.set()

    def _check(scopes):
        if set(scopes) & RESERVED:
            raise ValueError("You cannot use any scope value that is reserved.")

    class PublicClientApplication:
        def __init__(self, client_id, authority=None, token_cache=None, **_kw):
            self.client_id = client_id
            self.authority = authority
            self.cache = token_cache
            fake.apps.append(self)

        def initiate_device_flow(self, scopes=None):
            _check(scopes)
            if fake.initiate_error:
                return {"error": "invalid_client", "error_description": fake.initiate_error}
            fake.device_flows.append(list(scopes))
            n = len(fake.device_flows)
            return {
                "user_code": f"CODE-{n}",
                "verification_uri": "https://microsoft.com/devicelogin",
                "expires_in": 900,
                "expires_at": time.time() + 900,
                "message": "To sign in, use a web browser...",
                "device_code": f"dc-{n}",
                "interval": 5,
            }

        def acquire_token_by_device_flow(self, flow, **_kw):
            fake.waiting.set()
            while not fake.approve.is_set():
                if flow.get("expires_at", 0) < time.time():
                    return {"error": "authorization_pending"}
                time.sleep(0.02)
            self.cache.state = {"account": ACCOUNT, "refresh_token": "RT-1", "access_token": "AT-1"}
            self.cache.has_state_changed = True
            return {"access_token": "AT-1", "expires_in": 3600}

        def get_accounts(self, username=None):
            return [dict(ACCOUNT)] if "account" in self.cache.state else []

        def acquire_token_silent_with_error(self, scopes, account, **_kw):
            _check(scopes)
            fake.silent_scopes.append(list(scopes))
            if fake.silent_error is not None:
                raise fake.silent_error
            if account is None or "refresh_token" not in self.cache.state:
                return None
            # A refresh: the provider rotates the refresh token.
            self.cache.state["refresh_token"] = "RT-2"
            self.cache.state["access_token"] = "AT-2"
            self.cache.has_state_changed = True
            return {"access_token": "AT-2", "expires_in": 3600, "token_type": "Bearer"}

    fake.PublicClientApplication = PublicClientApplication  # type: ignore[attr-defined]
    fake.SerializableTokenCache = FakeTokenCache  # type: ignore[attr-defined]
    return fake
