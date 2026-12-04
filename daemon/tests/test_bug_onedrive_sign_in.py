"""OneDrive sign-in from the CLI and the UI: the device code and the client ID (#81).

Gap 4. The device code was printed only to the daemon's stdout and log, so a user
who ran ``account add`` from the CLI or the UI never saw it, and the request then
blocked until the code expired. Now ``add_account`` returns the verification URL
and the code at once, a background thread waits for the approval, and
``get_auth_status`` reports how it went. Each sign-in has its own random state,
not one class-level slot, and the daemon's shutdown stops the wait.

Gap 5. ``DEFAULT_CLIENT_ID = ""`` and the auth class was built with no arguments,
so there was no way to give the client ID of an app registration. Now it comes
from ``--client-id``, the ``client_id`` param (the UI field), or
``CDS_ONEDRIVE_CLIENT_ID``, and an empty or malformed one fails before any thread
or network call.

msal is an optional extra and absent in CI, so a fake module tree stands in.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time

import aiohttp
import pytest
from click.testing import CliRunner

from cloud_drive_sync import cli as cli_mod
from cloud_drive_sync.config import Config
from cloud_drive_sync.http.server import HttpServer
from cloud_drive_sync.ipc.handlers import RequestHandler
from cloud_drive_sync.ipc.protocol import JsonRpcRequest
from cloud_drive_sync.providers.onedrive import auth as od_auth
from tests.fake_msal import make_fake_msal

CLIENT_ID = "11111111-2222-3333-4444-555555555555"


def _until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.02)


@pytest.fixture
def fake_msal(monkeypatch):
    fake = make_fake_msal(wait_for_approval=True)
    monkeypatch.setitem(sys.modules, "msal", fake)
    yield fake
    fake.approve.set()  # never leave a fake wait blocked


@pytest.fixture(autouse=True)
def _no_client_id_in_env(monkeypatch, tmp_path):
    monkeypatch.delenv("CDS_ONEDRIVE_CLIENT_ID", raising=False)
    monkeypatch.setattr(od_auth, "CREDS_DIR", tmp_path / "accounts")


@pytest.fixture
async def daemon(tmp_path, monkeypatch):
    """A daemon whose account setup after a sign-in is recorded, not run."""
    from cloud_drive_sync.daemon import Daemon

    d = Daemon(config_path=tmp_path / "config.toml")
    d._config = Config()
    d._loop = asyncio.get_running_loop()
    completed: list[tuple[str, dict]] = []

    def _complete(provider, auth_provider, creds):
        completed.append((provider, creds))
        return {"status": "ok", "email": "someone@outlook.com"}

    monkeypatch.setattr(d, "_complete_sign_in", _complete)
    d.completed = completed  # type: ignore[attr-defined]
    yield d
    d._cancel_sign_ins()


def _start(daemon, **extra) -> dict:
    return daemon._do_auth("onedrive", False, {"client_id": CLIENT_ID, **extra})


# ── Gap 4: the code reaches the caller, and the wait runs in the background ─


async def test_add_account_returns_the_link_and_the_code_at_once(daemon, fake_msal):
    started = time.monotonic()
    result = await asyncio.to_thread(_start, daemon)

    assert time.monotonic() - started < 2, "add_account waited for the approval"
    assert result["status"] == "device_code"
    assert result["verification_uri"] == "https://microsoft.com/devicelogin"
    assert result["user_code"] == "CODE-1"
    assert result["state"] and result["provider"] == "onedrive"
    assert result["expires_at"] > time.time()
    assert daemon._auth_status(result["state"]) == {"status": "pending"}


async def test_the_status_turns_ok_after_the_approval(daemon, fake_msal):
    result = await asyncio.to_thread(_start, daemon)
    fake_msal.waiting.wait(2)

    fake_msal.approve.set()
    await asyncio.to_thread(
        _until, lambda: daemon._auth_status(result["state"])["status"] != "pending"
    )

    assert daemon._auth_status(result["state"]) == {
        "status": "ok",
        "email": "someone@outlook.com",
    }
    (provider, creds), = daemon.completed
    assert provider == "onedrive"
    assert creds["client_id"] == CLIENT_ID
    assert "token_cache" in creds


async def test_two_sign_ins_have_their_own_state_and_code(daemon, fake_msal):
    first = await asyncio.to_thread(_start, daemon)
    second = await asyncio.to_thread(_start, daemon)

    assert first["state"] != second["state"]
    assert first["user_code"] != second["user_code"]
    assert daemon._auth_status(first["state"])["status"] == "pending"
    assert daemon._auth_status(second["state"])["status"] == "pending"


async def test_an_unknown_state_has_no_status(daemon):
    assert daemon._auth_status("not-a-sign-in")["status"] == "error"


async def test_shutdown_stops_the_wait_and_saves_nothing(daemon, fake_msal):
    result = await asyncio.to_thread(_start, daemon)
    fake_msal.waiting.wait(2)
    threads = [t for t in threading.enumerate() if t.name.startswith("onedrive-sign-in")]
    assert threads, "the wait does not run in its own thread"

    started = time.monotonic()
    await asyncio.to_thread(daemon._cancel_sign_ins)
    for t in threads:
        await asyncio.to_thread(t.join, 3)

    assert all(not t.is_alive() for t in threads), "the wait outlived the shutdown"
    assert time.monotonic() - started < 3
    assert daemon._auth_status(result["state"])["status"] == "cancelled"
    fake_msal.approve.set()  # an approval that arrives late changes nothing
    await asyncio.sleep(0.1)
    assert daemon.completed == []


async def test_the_daemons_shutdown_cancels_the_wait(daemon, fake_msal, monkeypatch, tmp_path):
    """The wiring, not only the method: _shutdown() calls it first."""
    # _shutdown removes the PID file; never the real one.
    monkeypatch.setattr("cloud_drive_sync.daemon.pid_path", lambda: tmp_path / "claude-test.pid")
    result = await asyncio.to_thread(_start, daemon)
    fake_msal.waiting.wait(2)

    await daemon._shutdown()

    assert daemon._auth_status(result["state"])["status"] == "cancelled"
    fake_msal.approve.set()
    await asyncio.sleep(0.1)
    assert daemon.completed == []


async def test_the_wait_is_a_daemon_thread_not_the_executor(daemon, fake_msal):
    """asyncio.to_thread threads are joined at exit: a 15-minute wait would hang it."""
    await asyncio.to_thread(_start, daemon)
    fake_msal.waiting.wait(2)

    threads = [t for t in threading.enumerate() if t.name.startswith("onedrive-sign-in")]
    assert threads and all(t.daemon for t in threads)


async def test_a_device_code_sign_in_cannot_be_finished_with_a_pasted_code(daemon, fake_msal):
    result = await asyncio.to_thread(_start, daemon)

    exchanged = await asyncio.to_thread(daemon._exchange_auth_code, result["state"], "a-code")

    assert exchanged["status"] == "error"
    assert daemon._auth_status(result["state"])["status"] == "pending"


async def test_the_handler_and_the_http_route_report_the_status(daemon, fake_msal):
    handler = RequestHandler(None, Config())
    handler.set_auth_callback(daemon._do_auth)
    handler.set_auth_status_callback(daemon._auth_status)

    added = await handler.handle(
        JsonRpcRequest(
            id=1,
            method="add_account",
            params={"provider": "onedrive", "headless": True, "client_id": CLIENT_ID},
        )
    )
    state = added.result["state"]
    assert added.result["status"] == "device_code", added.result

    status = await handler.handle(
        JsonRpcRequest(id=2, method="get_auth_status", params={"state": state})
    )
    assert status.result == {"status": "pending"}

    server = HttpServer(handler, host="127.0.0.1", port=0, auth_token=None)
    await server.start()
    try:
        port = next(iter(server._runner.sites))._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
        url = f"http://127.0.0.1:{port}/api/accounts/auth-status"
        async with aiohttp.ClientSession() as session, session.get(
            url, params={"state": state}
        ) as resp:
            body = await resp.json()
    finally:
        await server.stop()
    assert body == {"status": "pending"}


# ── Gap 5: the client ID ────────────────────────────────────────────────


@pytest.mark.parametrize("client_id", [None, "", "   "])
async def test_an_empty_client_id_fails_before_any_network_call(daemon, fake_msal, client_id):
    extra = {} if client_id is None else {"client_id": client_id}

    result = await asyncio.to_thread(daemon._do_auth, "onedrive", False, extra or None)

    assert result["status"] == "error"
    assert "client ID" in result["message"]
    assert "CDS_ONEDRIVE_CLIENT_ID" in result["message"]
    assert fake_msal.apps == [], "msal was reached without a client ID"
    assert not [t for t in threading.enumerate() if t.name.startswith("onedrive-sign-in")]
    assert len(daemon._pending) == 0


async def test_a_malformed_client_id_fails_early(daemon, fake_msal):
    result = await asyncio.to_thread(
        daemon._do_auth, "onedrive", False, {"client_id": "my-app-name"}
    )

    assert result["status"] == "error"
    assert "client ID" in result["message"]
    assert fake_msal.apps == []


async def test_the_daemon_reads_the_client_id_from_its_environment(daemon, fake_msal, monkeypatch):
    monkeypatch.setenv("CDS_ONEDRIVE_CLIENT_ID", CLIENT_ID)

    result = await asyncio.to_thread(daemon._do_auth, "onedrive", False, None)

    assert result["status"] == "device_code", result
    assert fake_msal.apps[0].client_id == CLIENT_ID


async def test_a_client_id_in_the_request_wins_over_the_environment(daemon, fake_msal, monkeypatch):
    monkeypatch.setenv("CDS_ONEDRIVE_CLIENT_ID", "99999999-9999-9999-9999-999999999999")

    await asyncio.to_thread(_start, daemon)

    assert fake_msal.apps[0].client_id == CLIENT_ID


async def test_the_handler_passes_the_client_id_on():
    seen = []
    handler = RequestHandler(None, Config())
    handler.set_auth_callback(lambda provider, headless, extra: seen.append(extra) or {"status": "ok"})

    await handler.handle(
        JsonRpcRequest(
            id=1, method="add_account", params={"provider": "onedrive", "client_id": CLIENT_ID}
        )
    )

    assert seen == [{"client_id": CLIENT_ID}]


# ── The CLI prints the code and waits ───────────────────────────────────


@pytest.fixture
def fake_daemon(monkeypatch):
    calls: list[tuple[str, dict]] = []
    statuses = iter([{"status": "pending"}, {"status": "pending"}, {"status": "ok", "email": "me@outlook.com"}])

    def fake(method, params=None):
        calls.append((method, params or {}))
        if method == "add_account":
            return {
                "status": "device_code",
                "provider": "onedrive",
                "state": "S1",
                "verification_uri": "https://microsoft.com/devicelogin",
                "user_code": "ABCD-EFGH",
                "expires_at": time.time() + 900,
            }
        if method == "get_auth_status":
            return next(statuses)
        return {}

    monkeypatch.setattr(cli_mod, "_run_client_call", fake)
    monkeypatch.setattr(cli_mod, "_AUTH_POLL_SECONDS", 0)
    return calls


def test_the_cli_prints_the_code_and_waits_for_the_approval(fake_daemon):
    result = CliRunner().invoke(
        cli_mod.cli, ["account", "add", "--provider", "onedrive", "--client-id", CLIENT_ID]
    )

    assert result.exit_code == 0, result.output
    assert "https://microsoft.com/devicelogin" in result.output
    assert "ABCD-EFGH" in result.output
    assert "Account added: me@outlook.com" in result.output
    method, params = fake_daemon[0]
    assert method == "add_account"
    assert params["client_id"] == CLIENT_ID
    assert [m for m, _ in fake_daemon].count("get_auth_status") == 3
    assert all(p == {"state": "S1"} for m, p in fake_daemon if m == "get_auth_status")


def test_the_cli_takes_the_client_id_from_the_environment(fake_daemon, monkeypatch):
    monkeypatch.setenv("CDS_ONEDRIVE_CLIENT_ID", CLIENT_ID)

    result = CliRunner().invoke(cli_mod.cli, ["account", "add", "--provider", "onedrive"])

    assert result.exit_code == 0, result.output
    assert fake_daemon[0][1]["client_id"] == CLIENT_ID


def test_the_cli_exits_non_zero_when_the_sign_in_fails(monkeypatch):
    def fake(method, params=None):
        if method == "add_account":
            return {"status": "device_code", "state": "S", "verification_uri": "u", "user_code": "c"}
        return {"status": "error", "message": "The code expired."}

    monkeypatch.setattr(cli_mod, "_run_client_call", fake)
    monkeypatch.setattr(cli_mod, "_AUTH_POLL_SECONDS", 0)

    result = CliRunner().invoke(
        cli_mod.cli, ["account", "add", "--provider", "onedrive", "--client-id", CLIENT_ID]
    )

    assert result.exit_code == 1
    assert "The code expired." in result.output


def test_client_id_is_refused_for_another_provider(fake_daemon):
    result = CliRunner().invoke(
        cli_mod.cli, ["account", "add", "--provider", "dropbox", "--client-id", CLIENT_ID]
    )

    assert result.exit_code != 0
    assert "--client-id" in result.output
    assert fake_daemon == []
