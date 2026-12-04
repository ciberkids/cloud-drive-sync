"""What this build of the daemon can do, found by running the code.

Written for #78. The packaged binaries were built without the optional
dependencies, so every provider but Google Drive, and the MCP server, were
missing from them, and the only sign was a failure when a user picked one.

Importing a package proves little in a frozen build. What goes missing there is
data files, and modules that are imported from a string. So each probe uses the
feature's SDK offline: it imports every SDK module the feature's code imports,
then builds the objects the feature builds, without any network call.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Feature:
    key: str
    label: str
    # Every SDK module the feature's code imports, at module level or inside a
    # function. test_selfcheck.py checks this list against the sources.
    modules: tuple[str, ...]
    probe: Callable[[], None]


@dataclass(frozen=True)
class Result:
    feature: Feature
    ok: bool
    detail: str = ""


def _probe_gdrive() -> None:
    from googleapiclient.discovery import build

    import cloud_drive_sync.providers.gdrive  # noqa: F401

    # The discovery document ships inside googleapiclient. A frozen build that
    # drops it fails here, as the real client would at sign-in.
    build("drive", "v3", developerKey="self-check", static_discovery=True, cache_discovery=False).close()


def _probe_dropbox() -> None:
    import dropbox

    import cloud_drive_sync.providers.dropbox as provider

    if not provider._available:
        raise ImportError("the Dropbox provider reports its SDK unavailable")
    # Builds the SDK's pinned HTTPS session.
    dropbox.Dropbox(oauth2_access_token="self-check").close()


def _probe_onedrive() -> None:
    import httpx
    import msal

    import cloud_drive_sync.providers.onedrive as provider

    if not provider._available:
        raise ImportError("the OneDrive provider reports its SDK unavailable")
    # Not a PublicClientApplication: building one fetches the authority's
    # metadata over the network, and a self-check must work offline.
    cache = msal.SerializableTokenCache()
    cache.deserialize(cache.serialize())
    httpx.Client().close()


def _probe_nextcloud() -> None:
    from nc_py_api import Nextcloud

    import cloud_drive_sync.providers.nextcloud as provider
    from cloud_drive_sync.providers.nextcloud import nc_patch

    if not provider._available:
        raise ImportError("the Nextcloud provider reports its SDK unavailable")
    # apply() imports nc_py_api.files.<name> from a string, which a frozen
    # build's analysis cannot see; it skips quietly when the module is missing.
    nc_patch.apply()
    if "nc_py_api.files._files" not in sys.modules:
        raise ImportError("nc_py_api.files._files could not be imported")
    Nextcloud(nextcloud_url="https://self-check.invalid", nc_auth_user="self-check", nc_auth_pass="self-check")


def _probe_box() -> None:
    from box_sdk_gen import BoxOAuth, OAuthConfig

    import cloud_drive_sync.providers.box as provider

    if not provider._available:
        raise ImportError("the Box provider reports its SDK unavailable")
    BoxOAuth(OAuthConfig(client_id="self-check", client_secret="self-check")).get_authorize_url()


def _probe_tls() -> None:
    import ssl
    from pathlib import Path

    import certifi

    # requests and httpx verify every provider's certificate against this
    # bundle. It is a data file, so a frozen build can lose it, and the first
    # sign would be a TLS error at sign-in.
    bundle = Path(certifi.where())
    if not bundle.is_file():
        raise FileNotFoundError(f"CA bundle missing: {bundle}")
    ssl.create_default_context(cafile=str(bundle))


async def _noop_app(scope, receive, send) -> None:  # pragma: no cover - never served
    return None


def _probe_mcp() -> None:
    import uvicorn

    from cloud_drive_sync.mcp import is_available
    from cloud_drive_sync.mcp.server import McpServer  # noqa: F401

    if not is_available():
        raise ImportError("mcp or uvicorn is not installed")
    # load() imports the HTTP protocol, lifespan and loop classes from strings
    # such as "uvicorn.protocols.http.h11_impl:H11Protocol", without binding.
    uvicorn.Config(app=_noop_app, host="127.0.0.1", port=0, log_config=None).load()


FEATURES: tuple[Feature, ...] = (
    Feature("tls", "TLS certificates", ("certifi",), _probe_tls),
    Feature(
        "gdrive",
        "Google Drive",
        (
            "googleapiclient.discovery",
            "googleapiclient.errors",
            "googleapiclient.http",
            "google.auth.transport.requests",
            "google.oauth2.credentials",
            "google_auth_oauthlib.flow",
        ),
        _probe_gdrive,
    ),
    Feature("dropbox", "Dropbox", ("dropbox", "dropbox.exceptions", "dropbox.files"), _probe_dropbox),
    Feature("onedrive", "OneDrive", ("msal", "httpx"), _probe_onedrive),
    Feature(
        "nextcloud",
        "Nextcloud",
        ("nc_py_api", "nc_py_api._misc", "nc_py_api.files", "nc_py_api.files._files", "httpx"),
        _probe_nextcloud,
    ),
    Feature(
        "box",
        "Box",
        (
            "box_sdk_gen",
            "box_sdk_gen.managers.chunked_uploads",
            "box_sdk_gen.managers.files",
            "box_sdk_gen.managers.folders",
            "box_sdk_gen.managers.uploads",
            "box_sdk_gen.schemas",
        ),
        _probe_box,
    ),
    Feature(
        "mcp",
        "MCP server",
        (
            "mcp",
            "mcp.server.lowlevel",
            "mcp.server.subscriptions",
            "mcp.server.transport_security",
            "mcp.types",
            "starlette.middleware.base",
            "starlette.responses",
            "uvicorn",
        ),
        _probe_mcp,
    ),
)


def run() -> list[Result]:
    """Probe every feature; never raises."""
    results = []
    for feature in FEATURES:
        try:
            for name in feature.modules:
                importlib.import_module(name)
            feature.probe()
        except Exception as exc:  # report, do not stop: the next feature may work
            results.append(Result(feature, False, f"{type(exc).__name__}: {exc}"))
        else:
            results.append(Result(feature, True))
    return results
