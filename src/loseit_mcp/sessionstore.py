"""Durable backing for the multi-tenant session cache.

The hosted container is put to sleep after a few idle minutes, and the
in-memory :class:`~loseit_mcp.tokencache.TokenCache` goes with it. Every wake
then costs one fresh login per account against Lose It's login endpoint —
which sits behind Cloudflare and rate-limits by source address. The container's
egress address is shared with other Cloudflare customers, so a handful of
logins a day was enough to be refused with HTTP 429 for hours at a time
(2026-11-05), while the 14-day session tokens those logins had minted were
simply thrown away.

This module is the fix: a small key/value store the cache writes sealed
sessions to, so a token outlives the process that obtained it and a login
happens about once a fortnight per account rather than several times a day.

The store itself is dumb and remote — on Cloudflare it is the Durable Object's
storage, reached over HTTP through the Worker at ``/_store/<key>`` with a
bearer secret. **Everything of value is encrypted before it gets here**, under
a key derived from the account's own password (see
:func:`loseit_mcp.tokencache.TokenCache`), so the store holds opaque blobs it
cannot open. Compromising the store, or the bearer secret, yields ciphertext
and expiry timestamps and nothing else.

A store failure is never a request failure: the cache treats an unreachable
store as a miss and carries on with a login, exactly as before the store
existed. That is logged, so a broken store is visible, but a user's tool call
never waits on or breaks because of it.
"""

from __future__ import annotations

import base64
import logging
import re
from typing import Protocol

import httpx

from . import __version__

logger = logging.getLogger(__name__)

# How long a store call may take before it is treated as a miss. The store is a
# single hop inside Cloudflare's network, so anything slow is already broken,
# and the alternative — a login — costs a second or two itself.
DEFAULT_TIMEOUT_SECONDS = 3.0

# Keys are the cache's HMAC hex digests. Anything else is a programming error
# on this side, and is refused before it can reach the URL.
_KEY = re.compile(r"^[0-9a-f]{64}$")


class SessionStore(Protocol):
    """What the token cache needs from a durable backend.

    ``value`` is opaque bytes — already encrypted by the caller. ``expires_at``
    is a Unix timestamp the store may use to discard dead entries on its own.
    """

    def get(self, key: str) -> bytes | None: ...

    def put(self, key: str, value: bytes, expires_at: float) -> None: ...

    def delete(self, key: str) -> None: ...


class MemorySessionStore:
    """An in-process store, for tests and for running the hosted stack locally."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[bytes, float]] = {}

    def get(self, key: str) -> bytes | None:
        entry = self.entries.get(key)
        return entry[0] if entry else None

    def put(self, key: str, value: bytes, expires_at: float) -> None:
        self.entries[key] = (value, expires_at)

    def delete(self, key: str) -> None:
        self.entries.pop(key, None)


class HttpSessionStore:
    """A store behind a tiny HTTP API: ``GET``/``PUT``/``DELETE /<key>``.

    ``PUT`` carries ``{"value": <base64>, "expires_at": <unix seconds>}``;
    ``GET`` answers the same shape, or 404. Every request carries
    ``Authorization: Bearer <secret>``.

    Failures of any kind — network, timeout, non-2xx, unparseable body — are
    logged at WARNING and reported as a miss (or, for writes, swallowed). See
    the module docstring for why.
    """

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("The session store URL must be absolute (http:// or https://).")
        if not secret:
            raise ValueError("The session store needs a bearer secret.")
        self._base = base_url.rstrip("/")
        self._client = client or httpx.Client(
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {secret}",
                "User-Agent": f"loseit-mcp/{__version__} session-store",
            },
        )

    def _url(self, key: str) -> str:
        if not _KEY.match(key):
            raise ValueError("Session store keys must be 64 hex characters.")
        return f"{self._base}/{key}"

    def get(self, key: str) -> bytes | None:
        try:
            resp = self._client.get(self._url(key))
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            value = resp.json().get("value")
            if not isinstance(value, str):
                raise TypeError("no value in response")
            return base64.b64decode(value, validate=True)
        except Exception as exc:  # noqa: BLE001 - a store failure is a cache miss
            logger.warning("session store get failed, treating as a miss: %s", _describe(exc))
            return None

    def put(self, key: str, value: bytes, expires_at: float) -> None:
        try:
            resp = self._client.put(
                self._url(key),
                json={
                    "value": base64.b64encode(value).decode("ascii"),
                    "expires_at": expires_at,
                },
            )
            resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - see class docstring
            logger.warning("session store put failed, session kept in memory only: %s", _describe(exc))

    def delete(self, key: str) -> None:
        try:
            resp = self._client.delete(self._url(key))
            if resp.status_code != 404:
                resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - see class docstring
            logger.warning("session store delete failed: %s", _describe(exc))

    def close(self) -> None:
        self._client.close()


def _describe(exc: BaseException) -> str:
    """One line about a failure, without the URL — its path is a cache key."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return f"{type(exc).__name__}: {exc}"[:200]
