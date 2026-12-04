"""A pasted redirect URL must work for every provider that takes a pasted code (#81).

The web UI asks for the whole address the browser lands on after sign-in
(``http://localhost/?code=...``), for every provider. Google parsed it; Dropbox and
Box handed the string to the SDK as the code, so the exchange failed with an
opaque ``invalid_grant`` from the provider.

Each provider now runs what the user pasted through one helper, which takes either
a bare code or a full redirect URL. A URL is parsed with ``urlsplit`` /
``parse_qs``, so a percent-encoded code (Google codes contain ``/``, sent as
``%2F``) arrives decoded, and a redirect that carries ``error=`` is reported as
the refusal it is instead of being sent to the provider as a code.

The SDKs are optional extras and absent in CI. ``exchange_code`` never imports
them, so a fake pending flow stands in; the TTY path does import them, so a fake
module tree stands in there.
"""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import pytest

from cloud_drive_sync.providers.base import extract_auth_code
from cloud_drive_sync.providers.box.auth import BoxAuth
from cloud_drive_sync.providers.dropbox.auth import DropboxAuth
from cloud_drive_sync.providers.gdrive.auth import GoogleDriveAuth

GOOGLE_URL = "http://localhost/?state=abc&code=4%2F0AfJohX-xyz&scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive"
BOX_URL = "http://localhost:8400/?state=box-state&code=AbC123box"


# ── The helper ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("pasted", "expected"),
    [
        # A bare Google code contains "/" and must pass through untouched.
        ("4/0AfJohX-xyz", "4/0AfJohX-xyz"),
        ("  4/0AfJohX-xyz\n", "4/0AfJohX-xyz"),
        ("AbC123box", "AbC123box"),
        # The full redirect URL, with the code percent-encoded.
        (GOOGLE_URL, "4/0AfJohX-xyz"),
        (BOX_URL, "AbC123box"),
        ("https://localhost/callback?code=x%20y", "x y"),
        ("  " + BOX_URL + "  ", "AbC123box"),
    ],
)
def test_the_helper_accepts_a_bare_code_or_a_redirect_url(pasted, expected):
    assert extract_auth_code(pasted) == expected


def test_a_redirect_that_carries_an_error_is_reported_as_a_refusal():
    with pytest.raises(ValueError, match="access_denied|did not grant"):
        extract_auth_code("http://localhost/?error=access_denied&state=x")


def test_the_error_description_is_preferred_when_present():
    with pytest.raises(ValueError, match="The user denied access"):
        extract_auth_code(
            "http://localhost/?error=access_denied&error_description=The+user+denied+access"
        )


@pytest.mark.parametrize(
    "pasted",
    [
        "http://localhost/",
        "http://localhost/?state=x",
        "http://localhost/?code=",
        "https://www.dropbox.com/oauth2/authorize_submit",
    ],
)
def test_a_url_without_a_code_is_refused_rather_than_sent_as_the_code(pasted):
    with pytest.raises(ValueError, match="code"):
        extract_auth_code(pasted)


@pytest.mark.parametrize("pasted", ["", "   ", "\n"])
def test_an_empty_paste_is_refused(pasted):
    with pytest.raises(ValueError):
        extract_auth_code(pasted)


# ── Dropbox ─────────────────────────────────────────────────────────────


class _FakeDropboxFlow:
    def __init__(self) -> None:
        self.codes: list[str] = []

    def start(self) -> str:
        return "https://www.dropbox.com/oauth2/authorize?client_id=k"

    def finish(self, code: str):
        self.codes.append(code)
        return SimpleNamespace(access_token="at", refresh_token="rt", expires_at=None)


@pytest.fixture
def dropbox_flow():
    # The flow is handed in by the daemon's pending sign-in now, not read from a
    # class-level slot (#104).
    return _FakeDropboxFlow()


def test_dropbox_exchange_accepts_a_full_redirect_url(dropbox_flow):
    creds = DropboxAuth.exchange_code(
        BOX_URL.replace("AbC123box", "dbx-code"), (dropbox_flow, "app-key")
    )

    assert dropbox_flow.codes == ["dbx-code"], "the URL was sent to Dropbox as the code"
    assert creds["refresh_token"] == "rt"


def test_dropbox_exchange_still_accepts_a_bare_code(dropbox_flow):
    DropboxAuth.exchange_code("  dbx-code  ", (dropbox_flow, "app-key"))
    assert dropbox_flow.codes == ["dbx-code"]


def test_dropbox_a_bad_paste_keeps_the_flow_so_the_user_can_paste_again(dropbox_flow):
    """The code is still valid after a mis-paste; throwing the flow away forced a restart."""
    with pytest.raises(ValueError):
        DropboxAuth.exchange_code(
            "https://www.dropbox.com/oauth2/authorize_submit", (dropbox_flow, "app-key")
        )
    assert dropbox_flow.codes == [], "a URL with no code reached Dropbox"

    DropboxAuth.exchange_code("dbx-code", (dropbox_flow, "app-key"))
    assert dropbox_flow.codes == ["dbx-code"]


def test_dropbox_terminal_prompt_accepts_a_redirect_url(monkeypatch):
    flow = _FakeDropboxFlow()
    fake = ModuleType("dropbox")
    fake.DropboxOAuth2FlowNoRedirect = lambda *a, **k: flow  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dropbox", fake)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda *_: "http://localhost/?code=tty-code")

    DropboxAuth("app-key").run_auth_flow(headless=True)

    assert flow.codes == ["tty-code"]


# ── Box ─────────────────────────────────────────────────────────────────


class _FakeBoxOAuth:
    def __init__(self, *_a, **_k) -> None:
        self.codes: list[str] = []

    def get_authorize_url(self, options=None) -> str:
        self.state = getattr(options, "state", None)
        return f"https://account.box.com/api/oauth2/authorize?client_id=c&state={self.state}"

    def get_tokens_authorization_code_grant(self, code: str):
        self.codes.append(code)
        return SimpleNamespace(access_token="at", refresh_token="rt")


@pytest.fixture
def box_oauth():
    return _FakeBoxOAuth()


def _box_flow(oauth):
    return (oauth, "cid", "secret")


def test_box_exchange_accepts_a_full_redirect_url(box_oauth):
    creds = BoxAuth.exchange_code(BOX_URL, _box_flow(box_oauth))

    assert box_oauth.codes == ["AbC123box"], "the URL was sent to Box as the code"
    assert creds["client_id"] == "cid"


def test_box_exchange_still_accepts_a_bare_code(box_oauth):
    BoxAuth.exchange_code("AbC123box", _box_flow(box_oauth))
    assert box_oauth.codes == ["AbC123box"]


def test_box_a_refused_redirect_is_reported_and_keeps_the_flow(box_oauth):
    with pytest.raises(ValueError, match="access_denied|did not grant"):
        BoxAuth.exchange_code(
            "http://localhost:8400/?error=access_denied&state=s", _box_flow(box_oauth)
        )
    # Nothing reached Box, so the flow can take the next paste. Holding it
    # between pastes is the daemon's job now (test_bug_oauth_state.py).
    assert box_oauth.codes == []


def test_box_terminal_prompt_accepts_a_redirect_url(monkeypatch):
    oauth = _FakeBoxOAuth()
    fake = ModuleType("box_sdk_gen")
    fake.BoxOAuth = lambda *_a, **_k: oauth  # type: ignore[attr-defined]
    fake.OAuthConfig = lambda **_k: None  # type: ignore[attr-defined]
    fake.GetAuthorizeUrlOptions = SimpleNamespace  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "box_sdk_gen", fake)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    # The redirect carries the state this sign-in put in its URL (#104).
    monkeypatch.setattr(
        "builtins.input", lambda *_: BOX_URL.replace("box-state", oauth.state)
    )

    BoxAuth(client_id="cid", client_secret="secret").run_auth_flow(headless=True)

    assert oauth.codes == ["AbC123box"]


# ── Google (already parsed the URL; now through the shared helper) ──────


class _FakeGoogleFlow:
    def __init__(self) -> None:
        self.codes: list[str] = []
        self.credentials = object()

    def fetch_token(self, code: str) -> None:
        self.codes.append(code)


@pytest.fixture
def google_flow():
    return _FakeGoogleFlow()


def test_google_exchange_decodes_the_code_in_the_url(google_flow):
    GoogleDriveAuth.exchange_code(GOOGLE_URL, google_flow)
    assert google_flow.codes == ["4/0AfJohX-xyz"]


def test_google_a_refused_redirect_is_not_sent_as_the_code(google_flow):
    """The old helper returned the whole URL when it had no ``code``."""
    with pytest.raises(ValueError, match="access_denied|did not grant"):
        GoogleDriveAuth.exchange_code("http://localhost/?error=access_denied", google_flow)
    assert google_flow.codes == []


# ── The CLI prompt says what it accepts ─────────────────────────────────


def test_the_cli_prompt_asks_for_the_url_or_the_code(monkeypatch):
    from click.testing import CliRunner

    from cloud_drive_sync import cli as cli_mod

    calls = []

    def fake(method, params=None):
        calls.append((method, params or {}))
        if method == "add_account":
            return {
                "status": "auth_url",
                "auth_url": "https://example.invalid/auth",
                "state": "s-1",
            }
        return {"status": "ok", "email": "a@example.com"}

    monkeypatch.setattr(cli_mod, "_run_client_call", fake)
    result = CliRunner().invoke(
        cli_mod.cli, ["account", "add", "--provider", "box"], input=BOX_URL + "\n"
    )

    assert result.exit_code == 0, result.output
    # The prompt used to ask only for "the authorization code".
    assert "redirect url or the code" in result.output.lower(), result.output
    # The daemon receives what was pasted; it does the parsing for every client.
    # The state names the sign-in on the daemon (#104).
    assert calls[-1] == (
        "exchange_auth_code",
        {"state": "s-1", "provider": "box", "code": BOX_URL},
    )
