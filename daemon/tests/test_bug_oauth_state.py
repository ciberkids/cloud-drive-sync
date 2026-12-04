"""The OAuth ``state`` is a random value per sign-in, and it is checked (#104).

``GET /api/accounts/oauth-callback?code=…&state=<provider>`` exchanged whatever
code arrived, for the provider that ``state`` named. A page that made the browser
load that URL with the attacker's own authorization code attached the attacker's
cloud account to the daemon: a login CSRF. Google's headless flow sends no PKCE
challenge (measured: ``code_challenge_method`` is absent from its URL), and Box
uses none, so nothing else tied the code to the sign-in.

Now each sign-in that waits for a code gets a random state, which is written into
the provider's URL and held with the flow. The callback and the paste-back step
find the sign-in by that state, take the provider from it, and refuse anything
else before a code reaches a provider. One class-level slot per provider is gone,
so two sign-ins no longer overwrite each other.

The SDKs are optional extras and absent in CI. Google's flow library is a core
dependency, so it runs for real; Box gets a fake module tree.
"""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest

from cloud_drive_sync.auth.pending import PendingSignIns
from cloud_drive_sync.config import Config
from cloud_drive_sync.http.server import HttpServer
from cloud_drive_sync.ipc.handlers import RequestHandler
from cloud_drive_sync.ipc.protocol import JsonRpcRequest
from cloud_drive_sync.providers.base import AuthUrlReady
from cloud_drive_sync.providers.box.auth import BoxAuth
from cloud_drive_sync.providers.gdrive.auth import GoogleDriveAuth


class _Flow:
    """Stands in for an OAuth flow object: records the codes it is given."""

    def __init__(self) -> None:
        self.codes: list[str] = []
        self.credentials = {"token": "t"}

    def fetch_token(self, code: str) -> None:
        self.codes.append(code)


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    """A daemon whose sign-in completion is recorded instead of run."""
    from cloud_drive_sync.daemon import Daemon

    d = Daemon(config_path=tmp_path / "config.toml")
    d._config = Config()
    completed: list[tuple[str, object]] = []

    def _complete(provider, auth_provider, creds):
        completed.append((provider, creds))
        return {"status": "ok", "email": f"someone@{provider}.example"}

    monkeypatch.setattr(d, "_complete_sign_in", _complete)
    d.completed = completed  # type: ignore[attr-defined]
    return d


# ── The provider URL carries a random state ─────────────────────────────


def test_the_google_url_carries_a_random_state_that_is_handed_back(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)

    states = []
    for _ in range(2):
        with pytest.raises(AuthUrlReady) as info:
            GoogleDriveAuth()._run_console_flow()
        ready = info.value
        assert parse_qs(urlsplit(ready.url).query)["state"] == [ready.state]
        assert ready.flow is not None
        states.append(ready.state)

    assert states[0] != states[1], "the state must be new for every sign-in"
    assert len(states[0]) >= 32
    assert "gdrive" not in states


def test_the_box_url_carries_a_random_state(monkeypatch):
    class _OAuth:
        def get_authorize_url(self, options=None):
            return f"https://account.box.com/api/oauth2/authorize?state={options.state}"

    fake = ModuleType("box_sdk_gen")
    fake.BoxOAuth = lambda *_a, **_k: _OAuth()  # type: ignore[attr-defined]
    fake.OAuthConfig = lambda **_k: None  # type: ignore[attr-defined]
    fake.GetAuthorizeUrlOptions = SimpleNamespace  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "box_sdk_gen", fake)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)

    with pytest.raises(AuthUrlReady) as info:
        BoxAuth(client_id="cid", client_secret="secret").run_auth_flow(headless=True)

    ready = info.value
    assert ready.state and ready.state != "box"
    assert parse_qs(urlsplit(ready.url).query)["state"] == [ready.state]


# ── The daemon holds each sign-in under its own state ───────────────────


def test_add_account_returns_the_state_and_holds_the_flow(daemon, monkeypatch):
    flow = _Flow()

    def _raise(self, headless=False, extra=None):
        raise AuthUrlReady("https://accounts.example/auth?state=S1", flow=flow, state="S1")

    monkeypatch.setattr(GoogleDriveAuth, "run_auth_flow", _raise)

    result = daemon._do_auth("gdrive", True, None)

    assert result == {
        "status": "auth_url",
        "auth_url": "https://accounts.example/auth?state=S1",
        "provider": "gdrive",
        "state": "S1",
    }
    assert len(daemon._pending) == 1


def test_two_sign_ins_for_one_provider_do_not_overwrite_each_other(daemon):
    first, second = _Flow(), _Flow()
    a = daemon._pending.add("gdrive", first, state="state-a", redirect=True)
    b = daemon._pending.add("gdrive", second, state="state-b", redirect=True)

    assert daemon._exchange_auth_code(a.state, "code-a")["status"] == "ok"
    assert daemon._exchange_auth_code(b.state, "code-b")["status"] == "ok"

    assert first.codes == ["code-a"]
    assert second.codes == ["code-b"]


def test_an_unknown_state_is_refused_before_any_provider_is_called(daemon):
    flow = _Flow()
    daemon._pending.add("gdrive", flow, state="the-real-state", redirect=True)

    for forged in ("gdrive", "box", "not-the-state", ""):
        result = daemon._exchange_auth_code(forged, "attacker-code")
        assert result["status"] == "error", forged

    assert flow.codes == [], "a code reached the provider without the right state"
    assert daemon.completed == []


def test_the_provider_comes_from_the_sign_in_not_from_the_request(daemon):
    flow = _Flow()
    entry = daemon._pending.add("gdrive", flow, state="S", redirect=True)

    result = daemon._exchange_auth_code(entry.state, "code", provider="box")

    assert result["status"] == "error"
    assert flow.codes == []
    # The sign-in is still there for the right request.
    assert daemon._exchange_auth_code(entry.state, "code", provider="gdrive")["status"] == "ok"
    assert daemon.completed[0][0] == "gdrive"


def test_a_state_works_once(daemon):
    flow = _Flow()
    entry = daemon._pending.add("gdrive", flow, state="S", redirect=True)

    assert daemon._exchange_auth_code(entry.state, "code")["status"] == "ok"
    assert daemon._exchange_auth_code(entry.state, "code-again")["status"] == "error"
    assert flow.codes == ["code"]


def test_a_pasted_url_from_another_sign_in_is_refused_and_the_flow_kept(daemon):
    flow = _Flow()
    entry = daemon._pending.add("gdrive", flow, state="mine", redirect=True)

    result = daemon._exchange_auth_code(
        entry.state, "http://localhost/?state=someone-elses&code=their-code"
    )

    assert result["status"] == "error"
    assert "different sign-in" in result["message"]
    assert flow.codes == []
    ok = daemon._exchange_auth_code(entry.state, "http://localhost/?state=mine&code=my-code")
    assert ok["status"] == "ok"
    assert flow.codes == ["my-code"]


def test_the_callback_cannot_finish_a_sign_in_that_has_no_redirect(daemon):
    """Dropbox shows the code on its own page: its state is never in any URL."""
    dbx_flow = SimpleNamespace(codes=[])
    entry = daemon._pending.add("dropbox", (dbx_flow, "app-key"), redirect=False)

    result = daemon._exchange_auth_code(entry.state, "code", via_callback=True)

    assert result["status"] == "error"
    assert daemon.completed == []


def test_an_expired_sign_in_is_gone():
    now = [1000.0]
    pending = PendingSignIns(ttl=60, clock=lambda: now[0])
    entry = pending.add("gdrive", object())

    now[0] += 61

    assert pending.claim(entry.state) is None


# ── The RPC and the HTTP callback ───────────────────────────────────────


async def test_the_rpc_requires_the_state(daemon):
    handler = RequestHandler(None, Config())
    handler.set_exchange_code_callback(daemon._exchange_auth_code)

    response = await handler.handle(
        JsonRpcRequest(id=1, method="exchange_auth_code", params={"provider": "gdrive", "code": "c"})
    )

    assert response.error is not None
    assert "state" in response.error.message


@pytest.fixture
async def callback(daemon):
    """The real HttpServer in front of the real RequestHandler and the daemon."""
    handler = RequestHandler(None, Config())
    handler.set_exchange_code_callback(daemon._exchange_auth_code)
    server = HttpServer(handler, host="127.0.0.1", port=0, auth_token=None)
    await server.start()
    port = next(iter(server._runner.sites))._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
    session = aiohttp.ClientSession()
    try:
        yield session, f"http://127.0.0.1:{port}/api/accounts/oauth-callback"
    finally:
        await session.close()
        await server.stop()


@pytest.mark.parametrize(
    "query",
    [
        {"code": "attacker-code", "state": "gdrive"},  # the old form: state = provider
        {"code": "attacker-code", "state": "box"},
        {"code": "attacker-code", "state": "guessed"},
        {"code": "attacker-code"},
    ],
)
async def test_the_callback_refuses_a_code_without_the_sign_ins_state(daemon, callback, query):
    session, url = callback
    flow = _Flow()
    daemon._pending.add("gdrive", flow, state="real-state", redirect=True)

    async with session.get(url, params=query) as resp:
        body = await resp.text()

    assert resp.status == 400
    assert "Successful" not in body
    assert flow.codes == [], "the forged code was exchanged"
    assert daemon.completed == []


async def test_the_callback_finishes_the_sign_in_whose_state_it_carries(
    daemon, callback, monkeypatch
):
    session, url = callback
    entry = daemon._pending.add(
        "box", (SimpleNamespace(), "cid", "secret"), state="S-box", redirect=True
    )
    exchanged = []

    def _exchange(code, flow, state=None):
        exchanged.append((code, flow, state))
        return {"access_token": "at"}

    monkeypatch.setattr(BoxAuth, "exchange_code", staticmethod(_exchange))

    async with session.get(url, params={"code": "good", "state": entry.state}) as resp:
        body = await resp.text()

    assert resp.status == 200, body
    assert "Authorization Successful" in body
    assert exchanged == [("good", entry.flow, "S-box")]
    assert daemon.completed[0][0] == "box", "the provider must come from the sign-in"


async def test_a_failed_exchange_shows_a_failure_page(daemon, callback, monkeypatch):
    session, url = callback
    entry = daemon._pending.add("gdrive", _Flow(), state="S", redirect=True)
    monkeypatch.setattr(
        daemon, "_complete_sign_in", lambda *a: {"status": "error", "message": "quota"}
    )

    async with session.get(url, params={"code": "c", "state": entry.state}) as resp:
        body = await resp.text()

    assert resp.status == 400
    assert "Successful" not in body
    assert "quota" in body


async def test_add_account_through_the_handler_returns_the_state(daemon, monkeypatch):
    """End to end on the paste path: add_account, then exchange with its state."""
    flow = _Flow()

    def _raise(self, headless=False, extra=None):
        raise AuthUrlReady("https://accounts.example/auth", flow=flow, state="S9")

    monkeypatch.setattr(GoogleDriveAuth, "run_auth_flow", _raise)
    daemon._loop = asyncio.get_running_loop()
    handler = RequestHandler(None, Config())
    handler.set_auth_callback(daemon._do_auth)
    handler.set_exchange_code_callback(daemon._exchange_auth_code)

    added = await handler.handle(
        JsonRpcRequest(id=1, method="add_account", params={"provider": "gdrive", "headless": True})
    )
    state = added.result["state"]
    done = await handler.handle(
        JsonRpcRequest(
            id=2,
            method="exchange_auth_code",
            params={"state": state, "code": "http://localhost/?state=S9&code=the-code"},
        )
    )

    assert done.result == {"status": "ok", "email": "someone@gdrive.example"}
    assert flow.codes == ["the-code"]
