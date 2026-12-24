"""Lose It's clock, as seen from this host.

Every write bundle carries a sync token: the time, in milliseconds, up to
which the client has seen the account. The gateway compares it with its own
clock, and when anything changed after the token it answers with those
changes (reply field 3) and **applies none of the transactions**, with no
error. A host whose clock runs a few seconds behind therefore looks to the
gateway like a client that has fallen behind, and every write goes
"unacknowledged" while reads work.

That is what kept breaking the hosted container (2026-12-22 and 2026-12-23)
while the same code wrote fine from a machine with a good clock. So the token,
and the timestamps on the records themselves, follow the gateway's clock: each
bundle reply carries the server's time (field 5) and :func:`observe` keeps the
offset between it and ours. The offset is process-wide because the clock
belongs to the host, not to an account.
"""

from __future__ import annotations

import threading
import time

# How long an observed offset is trusted before a write re-measures it.
# Clocks drift slowly; this only bounds how stale the correction can get.
MAX_AGE_S = 600.0

# The gateway's time is whole seconds, so on average it reads 500 ms early.
_RESOLUTION_MS = 500

_lock = threading.Lock()
_offset_ms = 0
_observed_at: float | None = None


def local_ms() -> int:
    return int(time.time() * 1000)


def now_ms() -> int:
    """The current time on Lose It's clock, in milliseconds."""
    return local_ms() + _offset_ms


def offset_ms() -> int:
    """How far Lose It's clock runs ahead of ours (negative: behind)."""
    return _offset_ms


def is_fresh() -> bool:
    observed = _observed_at
    return observed is not None and time.monotonic() - observed < MAX_AGE_S


def observe(server_ms: int, sent_ms: int, received_ms: int) -> int:
    """Record the server's time from a reply to a request sent and answered
    at the given local times. Returns the new offset."""
    global _offset_ms, _observed_at
    midpoint = (sent_ms + received_ms) // 2
    offset = server_ms + _RESOLUTION_MS - midpoint
    with _lock:
        _offset_ms = offset
        _observed_at = time.monotonic()
    return offset


def reset() -> None:
    """Forget the observed offset (tests)."""
    global _offset_ms, _observed_at
    with _lock:
        _offset_ms = 0
        _observed_at = None
