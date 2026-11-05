"""Durable session store.

Two properties carry the design: what reaches the store is unreadable without
the account's own password, and a broken store degrades to the old behaviour
(a login) rather than to an error.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any

import httpx
import pytest

from loseit_mcp.auth import Session
from loseit_mcp.sessionstore import HttpSessionStore, MemorySessionStore
from loseit_mcp.tokencache import TokenCache
from tests.conftest import make_jwt

SECRET = b"x" * 48


def _session(email: str = "u@example.com", exp_offset: int = 14 * 86400) -> Session:
    return Session(make_jwt(exp_offset=exp_offset), "1", "U", email)


class TestWriteThrough:
    def test_a_put_reaches_the_store_sealed(self) -> None:
        store = MemorySessionStore()
        cache = TokenCache(secret=SECRET, store=store)
        session = _session()
        cache.put("u@example.com", "pw", session)

        assert len(store.entries) == 1
        blob, expires_at = next(iter(store.entries.values()))
        assert session.token.encode() not in blob
        assert b"u@example.com" not in blob
        assert 13 * 86400 < expires_at - time.time() <= 14 * 86400

    def test_a_fresh_process_recovers_the_session(self) -> None:
        """The whole point: the token survives the cache that minted it."""
        store = MemorySessionStore()
        session = _session()
        TokenCache(secret=SECRET, store=store).put("u@example.com", "pw", session)

        reborn = TokenCache(secret=SECRET, store=store)
        recovered = reborn.get("u@example.com", "pw")
        assert recovered is not None
        assert recovered.token == session.token
        assert recovered.user_id == session.user_id
        assert recovered.user_name == session.user_name
        assert recovered.email == session.email
        # And it's now in memory, so the next hit doesn't pay for the store.
        assert reborn.stats()["entries"] == 1

    def test_wrong_password_cannot_open_a_stored_session(self) -> None:
        """The auth-bypass guard, extended to the store: the key derivation
        includes the password, and so does the encryption key. A wrong
        password must miss, and must not break anything."""
        store = MemorySessionStore()
        TokenCache(secret=SECRET, store=store).put("u@example.com", "right", _session())
        key = TokenCache(secret=SECRET).key_for("u@example.com", "right")

        # Simulate an attacker who can plant the real blob under the key the
        # wrong password would derive — still unreadable.
        wrong_key = TokenCache(secret=SECRET).key_for("u@example.com", "wrong")
        store.entries[wrong_key] = store.entries[key]

        assert TokenCache(secret=SECRET, store=store).get("u@example.com", "wrong") is None
        # The real entry is untouched; the undecryptable copy was cleaned out.
        assert key in store.entries
        assert wrong_key not in store.entries

    def test_a_different_server_secret_cannot_open_it_either(self) -> None:
        store = MemorySessionStore()
        TokenCache(secret=SECRET, store=store).put("u@example.com", "pw", _session())
        other = TokenCache(secret=b"y" * 48, store=store)
        # Different secret, different key — a miss before decryption is even tried.
        assert other.get("u@example.com", "pw") is None

    def test_expired_stored_sessions_are_dropped_not_served(self) -> None:
        store = MemorySessionStore()
        TokenCache(secret=SECRET, store=store).put("u@example.com", "pw", _session(exp_offset=-10))
        assert TokenCache(secret=SECRET, store=store).get("u@example.com", "pw") is None
        assert store.entries == {}

    def test_garbage_in_the_store_is_a_miss_and_is_removed(self) -> None:
        store = MemorySessionStore()
        cache = TokenCache(secret=SECRET, store=store)
        store.entries[cache.key_for("u@example.com", "pw")] = (b"\x01not a real blob", time.time() + 99)
        assert cache.get("u@example.com", "pw") is None
        assert store.entries == {}

    def test_invalidate_reaches_the_store(self) -> None:
        store = MemorySessionStore()
        cache = TokenCache(secret=SECRET, store=store)
        cache.put("u@example.com", "pw", _session())
        cache.invalidate("u@example.com", "pw")
        assert store.entries == {}
        assert TokenCache(secret=SECRET, store=store).get("u@example.com", "pw") is None

    def test_memory_is_preferred_over_the_store(self) -> None:
        class Counting(MemorySessionStore):
            gets = 0

            def get(self, key: str) -> bytes | None:
                self.gets += 1
                return super().get(key)

        store = Counting()
        cache = TokenCache(secret=SECRET, store=store)
        cache.put("u@example.com", "pw", _session())
        for _ in range(5):
            assert cache.get("u@example.com", "pw") is not None
        assert store.gets == 0

    def test_without_a_store_nothing_changes(self) -> None:
        cache = TokenCache(secret=SECRET)
        assert not cache.durable
        cache.put("u@example.com", "pw", _session())
        assert cache.get("u@example.com", "pw") is not None


def _store(handler: Any) -> HttpSessionStore:
    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer s3cret"},
    )
    return HttpSessionStore("https://example.test/_store", "s3cret", client=client)


KEY = "ab" * 32


class TestHttpStore:
    def test_round_trip(self) -> None:
        shelf: dict[str, dict[str, Any]] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["Authorization"] == "Bearer s3cret"
            key = request.url.path.rsplit("/", 1)[-1]
            if request.method == "PUT":
                shelf[key] = json.loads(request.content)
                return httpx.Response(204)
            if request.method == "GET":
                return httpx.Response(200, json=shelf[key]) if key in shelf else httpx.Response(404)
            if request.method == "DELETE":
                shelf.pop(key, None)
                return httpx.Response(204)
            return httpx.Response(405)

        store = _store(handler)
        assert store.get(KEY) is None
        store.put(KEY, b"\x00blob", 1234.5)
        assert shelf[KEY] == {"value": base64.b64encode(b"\x00blob").decode(), "expires_at": 1234.5}
        assert store.get(KEY) == b"\x00blob"
        store.delete(KEY)
        assert store.get(KEY) is None

    @pytest.mark.parametrize(
        "failure",
        [
            lambda req: httpx.Response(500),
            lambda req: httpx.Response(403),
            lambda req: httpx.Response(200, text="not json"),
            lambda req: httpx.Response(200, json={"value": "@@not base64@@"}),
            lambda req: httpx.Response(200, json={}),
            lambda req: (_ for _ in ()).throw(httpx.ConnectError("refused")),
        ],
    )
    def test_any_failure_is_a_miss_and_is_logged(self, failure: Any, caplog: Any) -> None:
        store = _store(failure)
        with caplog.at_level(logging.WARNING, logger="loseit_mcp.sessionstore"):
            assert store.get(KEY) is None
            store.put(KEY, b"x", time.time() + 10)  # must not raise
            store.delete(KEY)  # must not raise
        assert any("session store" in r.message for r in caplog.records)

    def test_a_failing_store_still_lets_the_cache_work(self) -> None:
        store = _store(lambda req: httpx.Response(503))
        cache = TokenCache(secret=SECRET, store=store)
        cache.put("u@example.com", "pw", _session())
        assert cache.get("u@example.com", "pw") is not None
        assert cache.get("u@example.com", "other") is None

    def test_key_is_validated_before_it_becomes_a_url(self) -> None:
        store = _store(lambda req: httpx.Response(200))
        # The failure is swallowed like any other, but nothing is sent.
        sent: list[str] = []
        store._client = httpx.Client(
            transport=httpx.MockTransport(lambda r: sent.append(str(r.url)) or httpx.Response(404))
        )
        assert store.get("../enroll") is None
        assert sent == []

    def test_url_and_secret_are_required(self) -> None:
        with pytest.raises(ValueError):
            HttpSessionStore("example.test/_store", "s")
        with pytest.raises(ValueError):
            HttpSessionStore("https://example.test/_store", "")


class TestServeWiring:
    """``_build_session_store`` refuses half a configuration at startup."""

    def test_nothing_configured_means_no_store(self, monkeypatch: Any) -> None:
        from loseit_mcp.cli import _build_session_store

        for var in ("LOSEIT_SESSION_STORE_URL", "LOSEIT_SESSION_STORE_SECRET", "LOSEIT_CACHE_SECRET"):
            monkeypatch.delenv(var, raising=False)
        assert _build_session_store() is None

    def test_url_without_secret_is_refused(self, monkeypatch: Any) -> None:
        from loseit_mcp.cli import _build_session_store
        from loseit_mcp.config import ConfigError

        monkeypatch.setenv("LOSEIT_SESSION_STORE_URL", "https://example.test/_store")
        monkeypatch.delenv("LOSEIT_SESSION_STORE_SECRET", raising=False)
        with pytest.raises(ConfigError, match="together"):
            _build_session_store()

    def test_store_without_a_pinned_cache_secret_is_refused(self, monkeypatch: Any) -> None:
        """A random per-process secret would seal blobs nothing can reopen."""
        from loseit_mcp.cli import _build_session_store
        from loseit_mcp.config import ConfigError

        monkeypatch.setenv("LOSEIT_SESSION_STORE_URL", "https://example.test/_store")
        monkeypatch.setenv("LOSEIT_SESSION_STORE_SECRET", "s")
        monkeypatch.delenv("LOSEIT_CACHE_SECRET", raising=False)
        with pytest.raises(ConfigError, match="LOSEIT_CACHE_SECRET"):
            _build_session_store()
        monkeypatch.setenv("LOSEIT_CACHE_SECRET", "short")
        with pytest.raises(ConfigError, match="LOSEIT_CACHE_SECRET"):
            _build_session_store()

    def test_full_configuration_builds_a_store(self, monkeypatch: Any) -> None:
        from loseit_mcp.cli import _build_session_store

        monkeypatch.setenv("LOSEIT_SESSION_STORE_URL", "https://example.test/_store")
        monkeypatch.setenv("LOSEIT_SESSION_STORE_SECRET", "s")
        monkeypatch.setenv("LOSEIT_CACHE_SECRET", "r" * 43)
        store = _build_session_store()
        assert isinstance(store, HttpSessionStore)
        store.close()
