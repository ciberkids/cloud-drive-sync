"""Sign-ins that wait for the user, keyed by a random value per sign-in.

A sign-in that cannot finish in one call (the user must open a link and come back
with a code) is held here between the two calls. Each one gets its own random key,
which is also the OAuth ``state`` that the provider sends back in its redirect.

This replaces one class-level slot per provider (``GoogleDriveAuth._pending_flow``
and the like). With one slot, a second sign-in overwrote the first, and the
second step identified its flow only by the provider name, so the OAuth callback
exchanged whatever code arrived with ``state=<provider>``: a login CSRF (#104).

Entries are single-use and short-lived. ``claim`` removes an entry while it is in
use, so two requests cannot exchange codes on the same flow at once. ``release``
puts it back when the step failed in a way the user can retry, such as a paste
with no code in it.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

#: How long a sign-in waits for its second step. Longer than a device code lives
#: (15 minutes at Microsoft), so the provider's own expiry is what the user sees.
PENDING_TTL_SECONDS = 20 * 60


def new_state() -> str:
    """A random, URL-safe value with 256 bits of entropy."""
    return secrets.token_urlsafe(32)


@dataclass
class PendingSignIn:
    """One sign-in between its first step and its second."""

    state: str
    provider: str
    #: Whatever the provider needs to finish: an OAuth flow object, a PKCE flow.
    flow: Any = None
    #: True when the provider sends ``state`` back in a redirect, so the OAuth
    #: callback may finish this sign-in. False for flows with no redirect
    #: (Dropbox shows the code on its own page), which the callback must refuse.
    redirect: bool = False
    created: float = field(default_factory=time.monotonic)
    #: ``"code"``: finished by a pasted code or the OAuth callback.
    #: ``"device_code"``: finished by a background wait (OneDrive), and polled.
    kind: str = "code"
    #: For a device code: the outcome, None while the wait runs.
    result: dict | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def status(self) -> dict:
        """What ``get_auth_status`` answers for this sign-in."""
        return self.result if self.result is not None else {"status": "pending"}


class PendingSignIns:
    """Thread-safe store of :class:`PendingSignIn`, keyed by state."""

    def __init__(
        self,
        ttl: float = PENDING_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, PendingSignIn] = {}

    def add(
        self,
        provider: str,
        flow: Any = None,
        *,
        state: str | None = None,
        redirect: bool = False,
        kind: str = "code",
    ) -> PendingSignIn:
        """Hold a new sign-in. ``state`` is generated when not given."""
        entry = PendingSignIn(
            state=state or new_state(),
            provider=provider,
            flow=flow,
            redirect=redirect,
            created=self._clock(),
            kind=kind,
        )
        with self._lock:
            self._expire()
            self._entries[entry.state] = entry
        return entry

    def claim(self, state: str) -> PendingSignIn | None:
        """Remove and return the sign-in for ``state``, or None.

        None for an unknown, expired or already-used state. The caller either
        finishes the sign-in or hands the entry back with :meth:`release`.
        """
        if not isinstance(state, str) or not state:
            return None
        with self._lock:
            self._expire()
            return self._entries.pop(state, None)

    def peek(self, state: str) -> PendingSignIn | None:
        """The sign-in for ``state``, left in place. For polling its status."""
        if not isinstance(state, str) or not state:
            return None
        with self._lock:
            self._expire()
            return self._entries.get(state)

    def entries(self) -> list[PendingSignIn]:
        """A snapshot of every sign-in still held."""
        with self._lock:
            return list(self._entries.values())

    def release(self, entry: PendingSignIn) -> None:
        """Put a claimed sign-in back, so the user can try the second step again."""
        with self._lock:
            if self._clock() - entry.created < self._ttl:
                self._entries[entry.state] = entry

    def __len__(self) -> int:
        with self._lock:
            self._expire()
            return len(self._entries)

    def _expire(self) -> None:
        now = self._clock()
        for key in [k for k, e in self._entries.items() if now - e.created >= self._ttl]:
            del self._entries[key]
