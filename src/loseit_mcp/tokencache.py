"""Multi-tenant token cache for the hosted (HTTP) deployment.

In the hosted model each request carries the caller's Lose It! credentials, and
we hold the resulting ``liauth`` JWT so we don't re-authenticate on every call.

**The cache key must depend on the password, not just the email.** Keying on
email alone would let anyone who knows an address reuse the real user's cached
token by sending any password at all — a complete authentication bypass. So the
key is an HMAC over both, which means a wrong password simply misses the cache
and falls through to a real login (which then fails, as it should).

Passwords are never stored: only the HMAC and the resulting JWT are kept.

Optionally, entries are also written through to a durable
:class:`~loseit_mcp.sessionstore.SessionStore`, so a session outlives the
process that logged in. What goes to the store is **sealed under a key derived
from the credentials themselves** (HKDF over ``email\\0password``, salted with
the server secret), so the store — and anyone who gets at it — holds blobs that
only a request carrying the right password can open. The same wrong-password
property holds there: a wrong password derives a different key and the blob
fails to decrypt, which is treated as a miss.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .auth import Session, decode_jwt_payload
from .sessionstore import SessionStore

logger = logging.getLogger(__name__)

# Refresh a little before actual expiry so a token can't die mid-request.
DEFAULT_LEEWAY_SECONDS = 300

# Bound the cache so a hostile caller can't grow it without limit by sending
# endless distinct credentials.
DEFAULT_MAX_ENTRIES = 1000

# Sealed-session envelope. Bumped if the layout changes, so old blobs fail
# cleanly (and get dropped) rather than being misparsed.
_SEAL_VERSION = b"\x01"
_SEAL_KEY_INFO = b"loseit-mcp/session-store/v1"
_NONCE_BYTES = 12


@dataclass(frozen=True)
class CachedSession:
    session: Session
    expires_at: float

    def is_valid(self, leeway: int = DEFAULT_LEEWAY_SECONDS) -> bool:
        return time.time() < self.expires_at - leeway


def _load_or_create_secret() -> bytes:
    """Return the HMAC secret for cache keys.

    ``LOSEIT_CACHE_SECRET`` pins it across restarts and across instances, which
    is what makes a durable session store usable at all: the key for an entry
    has to come out the same after a restart. Otherwise we generate a random
    per-process secret, which is safe but means the cache is cold after every
    restart.
    """
    configured = os.environ.get("LOSEIT_CACHE_SECRET")
    if configured:
        return configured.encode("utf-8")
    return os.urandom(32)


def session_expiry(session: Session) -> float:
    """Absolute expiry for a session, from the JWT's ``exp`` claim.

    Falls back to one hour when the claim is unreadable — short enough to stay
    safe, long enough to avoid hammering the login endpoint.
    """
    claims = decode_jwt_payload(session.token) or {}
    exp = claims.get("exp")
    if isinstance(exp, int | float) and exp > 0:
        return float(exp)
    return time.time() + 3600


class TokenCache:
    """Thread-safe, size-bounded credential-to-session cache.

    With a ``store``, every entry is also sealed and written through, and a
    miss in memory is retried against the store before being reported. The
    store is consulted outside the lock: it is a network call, and a slow
    store must not stall every other tenant's cache hits.
    """

    def __init__(
        self,
        *,
        secret: bytes | None = None,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        leeway_seconds: int = DEFAULT_LEEWAY_SECONDS,
        store: SessionStore | None = None,
    ) -> None:
        self._secret = secret or _load_or_create_secret()
        self._max_entries = max_entries
        self._leeway = leeway_seconds
        self._store = store
        self._entries: dict[str, CachedSession] = {}
        self._lock = threading.Lock()

    @property
    def durable(self) -> bool:
        """Whether entries survive this process."""
        return self._store is not None

    def key_for(self, email: str, password: str) -> str:
        """Derive the cache key. Depends on BOTH email and password by design."""
        return hmac.new(self._secret, _material(email, password), hashlib.sha256).hexdigest()

    def get(self, email: str, password: str) -> Session | None:
        """Return a still-valid cached session, or ``None``."""
        key = self.key_for(email, password)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                if entry.is_valid(self._leeway):
                    return entry.session
                del self._entries[key]

        if self._store is None:
            return None
        return self._recover(key, email, password)

    def put(self, email: str, password: str, session: Session) -> None:
        key = self.key_for(email, password)
        entry = CachedSession(session=session, expires_at=session_expiry(session))
        with self._lock:
            self._evict_locked()
            self._entries[key] = entry
        if self._store is not None:
            self._store.put(key, self._seal(email, password, session), entry.expires_at)

    def invalidate(self, email: str, password: str) -> None:
        """Drop an entry — used when the server rejects a cached token."""
        key = self.key_for(email, password)
        with self._lock:
            self._entries.pop(key, None)
        if self._store is not None:
            self._store.delete(key)

    def _recover(self, key: str, email: str, password: str) -> Session | None:
        """Bring an entry back from the store, or clean it out if it's no good."""
        assert self._store is not None
        blob = self._store.get(key)
        if blob is None:
            return None

        session = self._open(email, password, blob)
        if session is None:
            # Undecryptable means a wrong password (not ours to serve), a
            # rotated secret, or a format change. Either way it will never
            # open again, so stop paying to fetch it.
            self._store.delete(key)
            return None

        entry = CachedSession(session=session, expires_at=session_expiry(session))
        if not entry.is_valid(self._leeway):
            self._store.delete(key)
            return None

        with self._lock:
            self._evict_locked()
            self._entries[key] = entry
        logger.info("session recovered from the durable store")
        return session

    # ── Sealing ──────────────────────────────────────────────────────────

    def _seal_key(self, email: str, password: str) -> bytes:
        # The server secret as salt means an attacker holding only the store
        # cannot even start guessing passwords; one holding both still has to
        # guess the password per account.
        return HKDF(
            algorithm=hashes.SHA256(), length=32, salt=self._secret, info=_SEAL_KEY_INFO
        ).derive(_material(email, password))

    def _seal(self, email: str, password: str, session: Session) -> bytes:
        payload = json.dumps(
            {
                "t": session.token,
                "i": session.user_id,
                "n": session.user_name,
                "e": session.email,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = AESGCM(self._seal_key(email, password)).encrypt(nonce, payload, _SEAL_VERSION)
        return _SEAL_VERSION + nonce + ciphertext

    def _open(self, email: str, password: str, blob: bytes) -> Session | None:
        if len(blob) < 1 + _NONCE_BYTES + 16 or blob[:1] != _SEAL_VERSION:
            return None
        nonce, ciphertext = blob[1 : 1 + _NONCE_BYTES], blob[1 + _NONCE_BYTES :]
        try:
            plaintext = AESGCM(self._seal_key(email, password)).decrypt(
                nonce, ciphertext, _SEAL_VERSION
            )
            data = json.loads(plaintext)
            token, user_id, user_name = data["t"], data["i"], data["n"]
            if not all(isinstance(v, str) for v in (token, user_id, user_name)):
                raise TypeError("bad payload")
        except (InvalidTag, ValueError, KeyError, TypeError):
            return None
        stored_email = data.get("e")
        return Session(
            token=token,
            user_id=user_id,
            user_name=user_name,
            email=stored_email if isinstance(stored_email, str) else email,
        )

    # ── Bounding ─────────────────────────────────────────────────────────

    def _evict_locked(self) -> None:
        """Drop expired entries, then the soonest-to-expire if still over cap."""
        now = time.time()
        for key in [k for k, v in self._entries.items() if v.expires_at <= now]:
            del self._entries[key]
        while len(self._entries) >= self._max_entries:
            oldest = min(self._entries, key=lambda k: self._entries[k].expires_at)
            del self._entries[oldest]

    def stats(self) -> dict[str, int]:
        with self._lock:
            valid = sum(1 for v in self._entries.values() if v.is_valid(self._leeway))
            return {"entries": len(self._entries), "valid": valid}


def _material(email: str, password: str) -> bytes:
    return f"{email.strip().lower()}\0{password}".encode()
