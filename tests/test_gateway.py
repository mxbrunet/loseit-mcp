"""The HTTP layer: what each request carries, and how answers are classified."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from loseit_mcp.gateway import (
    BUNDLE_URL,
    DATABASE_URL,
    FOOD_SEARCH_KEY,
    Gateway,
    LoseItAuthError,
    LoseItError,
)

SQLITE = b"SQLite format 3\x00" + b"\x00" * 16


def _gateway(handler: Callable[[httpx.Request], httpx.Response]) -> tuple[Gateway, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(record))
    gw = Gateway(token="tok", user_id=7, device_id="DEV", hours_from_gmt=-5, client=client)
    return gw, seen


class TestRequests:
    def test_gateway_calls_identify_as_the_app(self) -> None:
        """Without x-loseit-device-type the gateway answers 409 with an HTML
        page — which reads like a sync conflict, not a missing header."""
        gw, seen = _gateway(lambda r: httpx.Response(200, content=SQLITE))
        gw.snapshot()
        (req,) = seen
        assert str(req.url) == DATABASE_URL
        assert req.headers["x-loseit-device-type"] == "iPhone"
        assert req.headers["x-loseit-device"] == "DEV"
        assert req.headers["authorization"] == "Bearer tok"
        assert req.headers["x-loseit-hoursfromgmt"] == "-5"
        assert req.headers["user-agent"].startswith("LoseIt!/")

    def test_bundles_are_posted_raw(self) -> None:
        gw, seen = _gateway(lambda r: httpx.Response(200, content=b"\x20\x01"))
        assert gw.post_bundle(b"\x10\x01") == b"\x20\x01"
        assert str(seen[0].url) == BUNDLE_URL
        assert seen[0].content == b"\x10\x01"

    def test_search_uses_the_app_key_not_the_user_token(self) -> None:
        gw, seen = _gateway(lambda r: httpx.Response(200, content=b""))
        gw.search("greek yogurt", limit=5)
        (req,) = seen
        assert req.headers["x-api-key"] == FOOD_SEARCH_KEY
        assert "authorization" not in req.headers
        assert req.url.params["q"] == "greek yogurt"
        assert req.url.params["locale"] == "en-US"
        assert "brand" not in req.url.params, "an empty brand makes the service fail"

    def test_an_unknown_barcode_is_none(self) -> None:
        gw, _ = _gateway(lambda r: httpx.Response(404))
        assert gw.barcode("0123") is None

    def test_a_known_barcode_returns_the_food(self) -> None:
        gw, seen = _gateway(lambda r: httpx.Response(200, content=b"food"))
        assert gw.barcode("0123") == b"food"
        assert seen[0].url.params["barcode"] == "0123"

    def test_an_injected_client_is_not_closed(self) -> None:
        gw, _ = _gateway(lambda r: httpx.Response(200))
        gw.close()
        assert not gw._client.is_closed


class TestClassification:
    @pytest.mark.parametrize("status", [401, 403])
    def test_auth(self, status: int) -> None:
        gw, _ = _gateway(lambda r: httpx.Response(status))
        with pytest.raises(LoseItAuthError) as caught:
            gw.snapshot()
        assert caught.value.status == status

    @pytest.mark.parametrize(("status", "phrase"), [(429, "rate limiting"), (409, "headers"), (503, "503")])
    def test_other_statuses(self, status: int, phrase: str) -> None:
        gw, _ = _gateway(lambda r: httpx.Response(status, text="<html>"))
        with pytest.raises(LoseItError, match=phrase) as caught:
            gw.post_bundle(b"")
        assert not isinstance(caught.value, LoseItAuthError)
        assert caught.value.status == status

    def test_a_snapshot_that_is_not_sqlite_is_refused(self) -> None:
        gw, _ = _gateway(lambda r: httpx.Response(200, text="<html>", headers={"content-type": "text/html"}))
        with pytest.raises(LoseItError, match="not a SQLite file"):
            gw.snapshot()
