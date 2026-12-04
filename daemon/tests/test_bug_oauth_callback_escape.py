"""The OAuth callback page escapes what it echoes.

``/api/accounts/oauth-callback`` put the ``error`` query parameter, and the
account name the provider returned, into its HTML as they were. A link with
``?error=<script>…</script>`` ran script on the daemon's own origin, where the
web UI's session cookie lives: a reflected XSS.
"""

from __future__ import annotations

import aiohttp
import pytest

from cloud_drive_sync.http.server import HttpServer
from cloud_drive_sync.ipc.protocol import JsonRpcResponse

PAYLOAD = "<script>alert(1)</script>"


class _Handler:
    def __init__(self, email: str = "user@example.com") -> None:
        self.email = email

    async def handle(self, request):
        if request.method == "exchange_auth_code":
            return JsonRpcResponse.success(request.id, {"status": "ok", "email": self.email})
        return JsonRpcResponse.success(request.id, {"ok": True})


@pytest.fixture
async def serve():
    started = []

    async def _make(handler):
        server = HttpServer(handler, host="127.0.0.1", port=0, auth_token=None)
        await server.start()
        port = next(iter(server._runner.sites))._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
        session = aiohttp.ClientSession()
        started.append((server, session))
        return session, f"http://127.0.0.1:{port}/api/accounts/oauth-callback"

    yield _make
    for server, session in started:
        await session.close()
        await server.stop()


async def test_the_error_parameter_is_escaped(serve):
    session, url = await serve(_Handler())

    async with session.get(url, params={"error": PAYLOAD}) as resp:
        body = await resp.text()

    assert PAYLOAD not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body


async def test_the_account_name_from_the_provider_is_escaped(serve):
    """A Nextcloud display name, say, comes from the server's profile."""
    session, url = await serve(_Handler(email=PAYLOAD))

    async with session.get(url, params={"code": "c", "state": "gdrive"}) as resp:
        body = await resp.text()

    assert PAYLOAD not in body
    assert "&lt;script&gt;" in body
    assert "window.close" in body, "the page's own script must stay"
