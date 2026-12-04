"""A Nextcloud account can trust a custom CA file, for a self-signed server (#81).

Every HTTP client the provider builds verified against the system store only, and
nothing could change that, so a self-signed or private-CA server could not be
added at all. nc-py-api reads ``NPA_NC_CERT`` from the environment, but that
reaches only nc-py-api's own requests: uploads go through ``httpx`` and push
through ``aiohttp``, and both ignored it.

``ca_bundle`` is a path stored with the account in ``config.toml``. When it is
set, every client trusts the certificates in that file *instead of* the system
store, the same for all three libraries: nc-py-api (niquests) given a path,
``ssl.create_default_context(cafile=...)`` for httpx and aiohttp. Turning
verification off is not offered.

The httpx and aiohttp clients are exercised against a real TLS server on
127.0.0.1 with a certificate generated here, because a fake would only show that
an argument was passed, not that the handshake succeeds. nc-py-api is an optional
extra, absent in CI, so a fake module records what it was given. Push swallows
connection errors and falls back to polling, so a client that missed the CA
would be invisible end to end: each one is asserted separately.
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import ssl
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from aiohttp import web

from cloud_drive_sync.config import Account, Config
from cloud_drive_sync.providers.nextcloud import auth as nc_auth
from cloud_drive_sync.providers.nextcloud.client import NextcloudClient
from cloud_drive_sync.providers.nextcloud.operations import NextcloudFileOps
from cloud_drive_sync.providers.nextcloud.push import (
    CAPABILITIES_PATH,
    NextcloudPushPoller,
    discover_push_endpoints,
    fetch_pre_auth_token,
)

PRE_AUTH_TOKEN = "claude-test-push-token"


def _make_cert(directory: Path) -> tuple[Path, Path]:
    """A self-signed certificate for 127.0.0.1, written as PEM files."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "claude-test-nextcloud")])
    now = datetime.datetime.now(datetime.UTC)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(ski, critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "claude-test-ca.pem"
    key_path = directory / "claude-test-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@pytest.fixture
def ca_file(tmp_path) -> Path:
    return _make_cert(tmp_path)[0]


@pytest.fixture
async def server(tmp_path):
    """A TLS server on 127.0.0.1 that answers like the Nextcloud endpoints we call."""
    cert_path, key_path = _make_cert(tmp_path)
    state: dict = {"base": ""}

    async def capabilities(request):
        base = state["base"]
        ws = base.replace("https://", "wss://") + "/push/ws"
        return web.json_response(
            {"ocs": {"data": {"capabilities": {"notify_push": {
                "endpoints": {"websocket": ws, "pre_auth": base + "/push/pre_auth"},
            }}}}}
        )

    async def pre_auth(request):
        return web.Response(text=PRE_AUTH_TOKEN)

    async def put_file(request):
        state["uploaded"] = await request.read()
        return web.Response(status=201)

    async def websocket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        state["ws_login"] = (await ws.receive_str(), await ws.receive_str())
        await ws.send_str("authenticated")
        state["ws_listen"] = await ws.receive_str()
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get(CAPABILITIES_PATH, capabilities)
    app.router.add_post("/push/pre_auth", pre_auth)
    app.router.add_get("/push/ws", websocket)
    app.router.add_put("/remote.php/dav/files/{user}/{name}", put_file)

    runner = web.AppRunner(app)
    await runner.setup()
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(cert_path), str(key_path))
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    state["base"] = f"https://127.0.0.1:{port}"
    state["ca"] = cert_path
    try:
        yield state
    finally:
        await runner.cleanup()


def _client(server_state, ca_bundle: str = "") -> NextcloudClient:
    nc = MagicMock()
    nc.user = "alice"
    return NextcloudClient(
        nc, server_state["base"], username="alice", app_password="pw", ca_bundle=ca_bundle
    )


# ── httpx: uploads ──────────────────────────────────────────────────────


async def _upload(client: NextcloudClient, tmp_path: Path) -> None:
    local = tmp_path / "x.txt"
    local.write_bytes(b"claude-test payload")
    client._nc.files.listdir.return_value = [SimpleNamespace(name="x.txt")]
    client._file_to_dict = MagicMock(return_value={"id": "1", "name": "x.txt"})  # type: ignore[method-assign]
    ops = NextcloudFileOps(client)
    # Unwrapped: the retry decorator would sleep through three backoffs on the
    # failing case.
    await NextcloudFileOps.upload_file.__wrapped__(ops, local, "root")


async def test_upload_trusts_the_ca_file(server, tmp_path):
    await _upload(_client(server, str(server["ca"])), tmp_path)
    assert server["uploaded"] == b"claude-test payload"


async def test_upload_without_the_ca_file_is_refused(server, tmp_path):
    """The control: the server really is untrusted by default."""
    with pytest.raises(Exception, match="(?i)certificate|ssl"):
        await _upload(_client(server), tmp_path)
    assert "uploaded" not in server


# ── aiohttp: push discovery, pre-auth token, WebSocket ──────────────────


async def test_push_discovery_trusts_the_ca_file(server):
    ctx = _client(server, str(server["ca"]))._ssl_context
    found = await discover_push_endpoints(server["base"], "alice", "pw", ssl_context=ctx)
    assert found is not None and found.websocket.endswith("/push/ws")

    # Without it, discovery quietly reports "no push", which is the invisible case.
    assert await discover_push_endpoints(server["base"], "alice", "pw") is None


async def test_the_pre_auth_token_request_trusts_the_ca_file(server):
    ctx = _client(server, str(server["ca"]))._ssl_context
    url = server["base"] + "/push/pre_auth"
    assert await fetch_pre_auth_token(url, "alice", "pw", ssl_context=ctx) == PRE_AUTH_TOKEN
    assert await fetch_pre_auth_token(url, "alice", "pw") is None


async def test_the_poller_start_discovers_through_the_ca_file(server):
    poller = NextcloudPushPoller(_client(server, str(server["ca"])), MagicMock())
    await poller.start()
    try:
        assert poller._endpoint and poller._endpoint.endswith("/push/ws")
    finally:
        await poller.stop()


async def test_the_websocket_and_its_token_trust_the_ca_file(server):
    poller = NextcloudPushPoller(_client(server, str(server["ca"])), MagicMock())
    poller._endpoint = server["base"].replace("https://", "wss://") + "/push/ws"
    poller._pre_auth_url = server["base"] + "/push/pre_auth"

    await asyncio.wait_for(poller._connect_once(), timeout=10)

    # An empty user is how notify_push tells a token from a password: the token
    # request went through the CA too, or the password would have been sent.
    assert server["ws_login"] == ("", PRE_AUTH_TOKEN)
    assert server["ws_listen"] == "listen notify_file_id"


async def test_the_websocket_without_the_ca_file_is_refused(server):
    poller = NextcloudPushPoller(_client(server), MagicMock())
    poller._endpoint = server["base"].replace("https://", "wss://") + "/push/ws"
    with pytest.raises(Exception, match="(?i)certificate|ssl"):
        await asyncio.wait_for(poller._connect_once(), timeout=10)


# ── nc-py-api: sign-in and the client built at startup ──────────────────


class _FakeNextcloud:
    instances: list[dict] = []

    def __init__(self, **kwargs) -> None:
        _FakeNextcloud.instances.append(kwargs)
        self.user = kwargs.get("nc_auth_user", "")
        self.users = SimpleNamespace(
            get_user=lambda: SimpleNamespace(display_name="Alice", email="alice@example.com", quota={})
        )


@pytest.fixture
def fake_nc(monkeypatch, tmp_path):
    fake = ModuleType("nc_py_api")
    fake.Nextcloud = _FakeNextcloud  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "nc_py_api", fake)
    monkeypatch.setattr(nc_auth, "_CREDS_DIR", tmp_path / "claude-test-nc-creds")
    _FakeNextcloud.instances = []
    return _FakeNextcloud


def _extra(**more) -> dict:
    return {"server_url": "https://cloud.example.com", "username": "alice", "app_password": "pw", **more}


def test_sign_in_passes_the_ca_file_to_nc_py_api(fake_nc, ca_file):
    creds = nc_auth.NextcloudAuth().run_auth_flow(extra=_extra(ca_bundle=str(ca_file)))

    assert fake_nc.instances[-1]["npa_nc_cert"] == str(ca_file)
    assert creds["ca_bundle"] == str(ca_file)


def test_sign_in_without_a_ca_file_keeps_the_library_default(fake_nc):
    creds = nc_auth.NextcloudAuth().run_auth_flow(extra=_extra())

    assert "npa_nc_cert" not in fake_nc.instances[-1]
    assert "ca_bundle" not in creds


def test_a_missing_ca_file_is_refused_before_connecting(fake_nc, tmp_path):
    missing = tmp_path / "claude-test-missing.pem"
    with pytest.raises(ValueError, match="claude-test-missing.pem"):
        nc_auth.NextcloudAuth().run_auth_flow(extra=_extra(ca_bundle=str(missing)))
    assert fake_nc.instances == []


def test_a_file_without_a_certificate_is_refused(fake_nc, tmp_path):
    junk = tmp_path / "claude-test-not-a-cert.pem"
    junk.write_text("not a certificate\n")
    with pytest.raises(ValueError, match="certificate"):
        nc_auth.NextcloudAuth().run_auth_flow(extra=_extra(ca_bundle=str(junk)))
    assert fake_nc.instances == []


async def test_create_client_applies_the_ca_file_to_every_client(fake_nc, ca_file):
    client = await nc_auth.NextcloudAuth().create_client(
        {"server_url": "https://cloud.example.com", "username": "alice",
         "app_password": "pw", "ca_bundle": str(ca_file)}
    )

    assert fake_nc.instances[-1]["npa_nc_cert"] == str(ca_file)
    assert isinstance(client._ssl_context, ssl.SSLContext)


def test_the_path_is_not_stored_in_the_credentials_file(fake_nc, ca_file):
    """config.toml holds it. A second copy here would win over an edit to the config."""
    auth = nc_auth.NextcloudAuth()
    auth.save_credentials(_extra(ca_bundle=str(ca_file)), "alice@example.com")

    loaded = auth.load_credentials("alice@example.com")
    assert loaded is not None
    assert "ca_bundle" not in loaded


# ── Stored with the account in config.toml ──────────────────────────────


def test_the_ca_file_round_trips_through_the_config(tmp_path):
    path = tmp_path / "config.toml"
    cfg = Config()
    cfg.accounts = [
        Account(email="a@example.com", provider="nextcloud", ca_bundle="/etc/claude-test-ca.pem"),
        Account(email="b@example.com", provider="gdrive"),
    ]
    cfg.save(path)

    text = path.read_text()
    assert text.count("ca_bundle") == 1, "an empty value should not be written"
    loaded = Config.load(path)
    assert loaded.accounts[0].ca_bundle == "/etc/claude-test-ca.pem"
    assert loaded.accounts[1].ca_bundle == ""


# ── The daemon: config is the source, on sign-in and at startup ─────────


@pytest.fixture
def nextcloud_available(monkeypatch):
    """nc-py-api is absent in CI, which marks the provider unavailable."""
    from cloud_drive_sync.providers.registry import get

    monkeypatch.setattr(get("nextcloud"), "available", True)


async def test_the_daemon_records_the_ca_file_on_the_account(fake_nc, ca_file, tmp_path):
    from cloud_drive_sync.daemon import Daemon

    daemon = Daemon(config_path=tmp_path / "config.toml")
    daemon._config = Config()
    daemon._loop = asyncio.get_running_loop()

    result = await asyncio.to_thread(
        daemon._do_auth, "nextcloud", False, _extra(ca_bundle=str(ca_file))
    )
    assert result["status"] == "ok", result
    (acct,) = daemon._config.accounts
    assert acct.ca_bundle == str(ca_file)

    # Signing in again without it clears it: that sign-in proved it unnecessary.
    result = await asyncio.to_thread(daemon._do_auth, "nextcloud", False, _extra())
    assert result["status"] == "ok", result
    assert daemon._config.accounts[0].ca_bundle == ""


async def test_the_ca_file_from_the_config_reaches_the_client_at_startup(
    fake_nc, ca_file, nextcloud_available, monkeypatch
):
    from cloud_drive_sync.daemon import Daemon

    monkeypatch.setattr(
        nc_auth.NextcloudAuth, "load_credentials",
        lambda self, account_id: {"server_url": "https://cloud.example.com",
                                  "username": "alice", "app_password": "pw"},
    )
    daemon = Daemon()
    clients: dict = {}
    account = Account(email="alice@example.com", provider="nextcloud", ca_bundle=str(ca_file))

    await daemon._load_account_client(account, clients, None, None)

    client = clients["nextcloud:alice@example.com"]
    assert fake_nc.instances[-1]["npa_nc_cert"] == str(ca_file)
    assert isinstance(client._ssl_context, ssl.SSLContext)


def test_the_handler_forwards_the_ca_file():
    from cloud_drive_sync.ipc.handlers import RequestHandler

    seen = {}

    def auth_callback(provider, headless, extra):
        seen["extra"] = extra
        return {"status": "ok"}

    handler = RequestHandler(engine=None, config=Config())
    handler.set_auth_callback(auth_callback)
    asyncio.run(handler._add_account({"provider": "nextcloud", **_extra(ca_bundle="/x.pem")}))

    assert seen["extra"]["ca_bundle"] == "/x.pem"


# ── The CLI option ──────────────────────────────────────────────────────


@pytest.fixture
def cli_calls(monkeypatch):
    from cloud_drive_sync import cli as cli_mod

    recorded: list[tuple[str, dict]] = []

    def fake(method, params=None):
        recorded.append((method, params or {}))
        return {"status": "ok", "email": "alice@example.com"}

    monkeypatch.setattr(cli_mod, "_run_client_call", fake)
    monkeypatch.delenv("CDS_NEXTCLOUD_APP_PASSWORD", raising=False)
    return cli_mod, recorded


_NC_ARGS = [
    "account", "add", "--provider", "nextcloud",
    "--server-url", "https://cloud.example.com", "--username", "alice", "--app-password", "pw",
]


def test_the_cli_sends_the_ca_file_as_an_absolute_path(cli_calls, ca_file, monkeypatch):
    from click.testing import CliRunner

    cli_mod, calls = cli_calls
    monkeypatch.chdir(ca_file.parent)

    result = CliRunner().invoke(cli_mod.cli, [*_NC_ARGS, "--ca-bundle", ca_file.name])

    assert result.exit_code == 0, result.output
    (params,) = [p for m, p in calls if m == "add_account"]
    # Absolute, because the daemon does not share the command's working directory.
    assert params["ca_bundle"] == str(ca_file)


def test_the_cli_refuses_a_missing_ca_file(cli_calls, tmp_path):
    from click.testing import CliRunner

    cli_mod, calls = cli_calls
    result = CliRunner().invoke(
        cli_mod.cli, [*_NC_ARGS, "--ca-bundle", str(tmp_path / "claude-test-missing.pem")]
    )

    assert result.exit_code == 2, result.output
    assert "claude-test-missing.pem" in result.output
    assert not calls


def test_the_cli_refuses_the_ca_file_for_another_provider(cli_calls, ca_file):
    from click.testing import CliRunner

    cli_mod, calls = cli_calls
    result = CliRunner().invoke(
        cli_mod.cli, ["account", "add", "--provider", "dropbox", "--ca-bundle", str(ca_file)]
    )

    assert result.exit_code == 2, result.output
    assert "--ca-bundle" in result.output
    assert "nextcloud" in result.output
    assert not calls
