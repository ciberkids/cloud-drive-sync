"""Trust a custom CA file for one Nextcloud account (#81).

For a self-signed or private-CA server. The file *replaces* the system store for
that account's connections; it does not add to it. That is what every client the
provider builds does with a path, measured rather than assumed: nc-py-api passes
it to niquests as ``verify``, which then refuses a public certificate, and
``ssl.create_default_context(cafile=...)`` loads only the file. nc-py-api gets the
path; httpx (uploads) and aiohttp (push) share one context built here, so those
two cannot drift apart.

There is deliberately no way to turn verification off. A self-signed server
certificate is its own CA, so pointing this at the server's certificate works.
"""

from __future__ import annotations

import os
import ssl
from pathlib import Path


def resolve_ca_bundle(path: str | None) -> str:
    """Return the absolute path of a usable CA file, or ``""`` when none is set.

    Raises ``ValueError`` naming the path when the file is missing or holds no
    certificate, so a typo fails the sign-in instead of failing every request.
    """
    if not path or not path.strip():
        return ""
    # Absolute, but symlinks kept: config.toml should name the link, so that a
    # certificate renewed by retargeting it is used after the next restart.
    absolute = Path(os.path.abspath(Path(path.strip()).expanduser()))
    if not absolute.is_file():
        raise ValueError(f"CA bundle not found: {absolute}")
    ssl_context(str(absolute))
    return str(absolute)


def ssl_context(path: str | None) -> ssl.SSLContext | None:
    """An SSL context that trusts only the certificates in *path*, or ``None``.

    ``None`` means "use the library default", which is the system store.
    """
    if not path:
        return None
    try:
        return ssl.create_default_context(cafile=path)
    except (ssl.SSLError, OSError, ValueError) as exc:
        raise ValueError(f"CA bundle {path} contains no usable certificate: {exc}") from exc


def aiohttp_ssl(context: ssl.SSLContext | None) -> ssl.SSLContext | bool:
    """The value for aiohttp's ``ssl=``: the context, or ``True`` for the default."""
    return context if context is not None else True
