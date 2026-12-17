"""HTTP access to Lose It's mobile sync API.

Lose It ended food tracking on the web on 2026-12-16, taking the GWT-RPC
endpoint this server used to drive with it. The phone apps were unaffected:
they keep a local copy of the account and sync it through a protobuf API,
which is what this module talks to. Three hosts are involved:

- ``sync.loseit.com/account/login`` exchanges an email and password for a
  14-day bearer JWT (see :mod:`loseit_mcp.auth`). Unlike the web login form it
  carries no reCAPTCHA.
- ``gateway.loseit.com`` takes that JWT. ``/user/database?newschema`` returns
  the whole account as a SQLite file (read by :mod:`loseit_mcp.snapshot`), and
  ``/user/loseItTransactionBundle`` accepts writes (built by
  :mod:`loseit_mcp.records`).
- ``food-search.prod.fitnowinc.com`` searches the public food catalog. It
  authenticates with a static key compiled into the app, not the user's JWT.

The request shapes were worked out by fxrouleau/loseit-mcp (wire format, from
the decompiled Android app), the-mace/loseit-mcp-local (iOS sign-in) and
silvercj/ha-loseit, all MIT licensed; this is an independent implementation
checked against live traffic.

**The gateway refuses requests without ``x-loseit-device-type``** — with an
HTTP 409 and an HTML error page, which reads like a sync conflict rather than
a missing header. It cost an afternoon once; the header is sent on every call.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx

APP_VERSION = "18.5.400.8831"
USER_AGENT = f"LoseIt!/{APP_VERSION} (iOS 27.0; iPhone15,2)"

LOGIN_URL = "https://sync.loseit.com/account/login"
DATABASE_URL = "https://gateway.loseit.com/user/database?newschema"
BUNDLE_URL = "https://gateway.loseit.com/user/loseItTransactionBundle"
FOOD_SEARCH_URL = "https://food-search.prod.fitnowinc.com/food/search"
BARCODE_URL = "https://food-search.prod.fitnowinc.com/food/barcode"

# The app's own key for the food-search service. Public in the sense that
# every copy of the app ships it; it identifies the app, not a user.
FOOD_SEARCH_KEY = "70D980AE-FEA1-4058-82EC-E5C5FC229647"

# The snapshot is a few megabytes and Lose It builds it on demand.
_TIMEOUT = httpx.Timeout(60.0, connect=10.0)

_DEVICE_NAMESPACE = uuid.UUID("5d0b8c8e-6f0a-4f43-9f5e-3c1b2a8d7e61")


class LoseItError(RuntimeError):
    """Lose It refused a request or answered in a way we cannot use."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class LoseItAuthError(LoseItError):
    """The bearer token is missing, expired or revoked."""


def device_id_for(identity: str) -> str:
    """A stable device identifier for an account.

    The app sends one with every request. Deriving it from the account rather
    than minting one per process means a container restart looks like the
    same phone coming back, not a new device appearing — and it needs no
    storage, which matters for multi-tenant serving where nothing is written
    to disk. It is a one-way hash, so it reveals nothing about the account.
    """
    return str(uuid.uuid5(_DEVICE_NAMESPACE, identity.strip().lower())).upper()


def app_headers(device_id: str, hours_from_gmt: int | None) -> dict[str, str]:
    """Headers every request carries, matching the iOS app."""
    return {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "x-loseit-version": APP_VERSION,
        "x-loseit-device-type": "iPhone",
        "x-loseit-device": device_id,
        "x-fitnow-deviceid": device_id,
        "x-loseit-hoursfromgmt": str(hours_from_gmt if hours_from_gmt is not None else 0),
    }


def _raise_for(resp: httpx.Response, what: str) -> None:
    status = resp.status_code
    if status == 200:
        return
    if status in (401, 403):
        raise LoseItAuthError(f"{what}: HTTP {status}, token expired or invalid", status=status)
    if status == 429:
        raise LoseItError(f"{what}: HTTP 429, Lose It is rate limiting this server", status=status)
    if status == 409:
        raise LoseItError(
            f"{what}: HTTP 409 from the sync gateway (the app's request headers may "
            "have changed)",
            status=status,
        )
    raise LoseItError(f"{what}: HTTP {status}", status=status)


class Gateway:
    """One account's connection to the mobile API."""

    def __init__(
        self,
        *,
        token: str,
        user_id: int,
        device_id: str,
        hours_from_gmt: int | None,
        client: httpx.Client | None = None,
    ) -> None:
        self.token = token
        self.user_id = user_id
        self.device_id = device_id
        self.hours_from_gmt = hours_from_gmt
        self._client = client or httpx.Client(timeout=_TIMEOUT)
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _gateway_headers(self) -> dict[str, str]:
        return {
            **app_headers(self.device_id, self.hours_from_gmt),
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/octet-stream; charset=utf-8",
            "Cookie": "loseitlocale=en-US",
        }

    def _catalog_headers(self) -> dict[str, str]:
        return {**app_headers(self.device_id, self.hours_from_gmt), "x-api-key": FOOD_SEARCH_KEY}

    def snapshot(self) -> bytes:
        """The whole account as a SQLite database file."""
        resp = self._client.post(DATABASE_URL, headers=self._gateway_headers(), content=b"")
        _raise_for(resp, "database snapshot")
        if not resp.content.startswith(b"SQLite format 3\x00"):
            raise LoseItError(
                "database snapshot: response was not a SQLite file "
                f"({resp.headers.get('content-type', 'no content type')})"
            )
        return resp.content

    def post_bundle(self, body: bytes) -> bytes:
        """Send a transaction bundle; returns the raw response message."""
        resp = self._client.post(BUNDLE_URL, headers=self._gateway_headers(), content=body)
        _raise_for(resp, "transaction bundle")
        return resp.content

    def search(self, query: str, *, limit: int, locale: str = "en-US") -> bytes:
        """Free-text catalog search; returns a ``FoodSearchResponse``."""
        # The locale takes a hyphen. An empty `brand` parameter makes the
        # service fail with HTTP 500, so it is never sent.
        params: dict[str, Any] = {"q": query, "locale": locale, "limit": limit}
        resp = self._client.get(FOOD_SEARCH_URL, headers=self._catalog_headers(), params=params)
        _raise_for(resp, "food search")
        return resp.content

    def barcode(self, code: str, *, locale: str = "en_US") -> bytes | None:
        """Look a barcode up; returns a ``Food`` message, or ``None`` if unknown."""
        params = {"barcode": code, "preferred_locale": locale}
        resp = self._client.get(BARCODE_URL, headers=self._catalog_headers(), params=params)
        if resp.status_code == 404:
            return None
        _raise_for(resp, "barcode lookup")
        return resp.content or None
