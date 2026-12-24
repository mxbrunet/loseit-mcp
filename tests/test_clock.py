"""The sync token follows Lose It's clock, not the host's.

On 2026-12-22 and 2026-12-23 every hosted write went "unacknowledged" while
reads worked and the same code wrote fine from a machine with a good clock.
The gateway refuses a bundle whose sync token is older than the account's
latest change, answering with those changes (field 3) instead of acks.
"""

from __future__ import annotations

import pytest

from loseit_mcp import clock, records, wire
from loseit_mcp.gateway import LoseItError
from loseit_mcp.wire import Msg
from tests.test_service import DAY, YOGURT, Harness, h  # noqa: F401


def _server_reply(server_ms: int, *, acks: tuple[int, ...] | list[int] = (), pushed: bool = False) -> bytes:
    reply = Msg()
    for tid in acks:
        reply.int(1, tid)
    if pushed:
        reply.raw(3, b"\x0aApplicationState")
    return bytes(reply.int(4, server_ms).int(5, server_ms))


class TestClock:
    def test_observe_corrects_now(self) -> None:
        local = clock.local_ms()
        clock.observe(local + 30_000, local, local)
        assert abs(clock.now_ms() - (local + 30_500)) < 1000
        assert clock.is_fresh()

    def test_unobserved_clock_is_local_and_stale(self) -> None:
        assert clock.offset_ms() == 0
        assert not clock.is_fresh()

    def test_server_time_reads_field_5(self) -> None:
        assert records.server_time(_server_reply(1798081434000)) == 1798081434000
        assert records.server_time(b"") is None
        assert records.server_time(b"\xff\xff") is None

    def test_pushed_changes(self) -> None:
        assert records.pushed_changes(_server_reply(1, pushed=True))
        assert not records.pushed_changes(_server_reply(1))


class TestWritesUseTheGatewayClock:
    def _install(self, h: Harness, skew_ms: int) -> list[bytes]:  # noqa: F811
        """The gateway runs ``skew_ms`` ahead of us; record what is sent."""
        gw = h.svc.client
        bodies: list[bytes] = []

        def post(body: bytes) -> bytes:
            bodies.append(body)
            top = wire.parse(body)
            server = clock.local_ms() + skew_ms
            acks = [wire.first(wire.parse(tx), 1) for tx in top.get(1, [])]
            if acks and wire.first(top, 2) < server - 1500:
                return _server_reply(server, pushed=True)  # stale token: refused
            return _server_reply(server, acks=acks)

        gw.post_bundle = post  # type: ignore[method-assign]
        return bodies

    def test_a_host_clock_behind_still_writes(self, h: Harness) -> None:  # noqa: F811
        h.svc.search_food("yogurt")
        bodies = self._install(h, skew_ms=45_000)
        h.svc.log_food(YOGURT, when=DAY.isoformat())
        pull, write = bodies
        assert not wire.parse(pull).get(1), "the clock is measured with a pull first"
        token = wire.first(wire.parse(write), 2)
        assert abs(token - (clock.local_ms() + 45_000)) < 3000

    def test_the_clock_is_measured_once_not_per_write(self, h: Harness) -> None:  # noqa: F811
        h.svc.search_food("yogurt")
        bodies = self._install(h, skew_ms=-20_000)
        h.svc.log_food(YOGURT, when=DAY.isoformat())
        h.svc.log_weight(180, when=DAY.isoformat())
        assert len(bodies) == 3

    def test_a_refusal_names_the_clock(self, h: Harness) -> None:  # noqa: F811
        h.svc.search_food("yogurt")
        gw = h.svc.client
        gw.post_bundle = lambda body: _server_reply(clock.local_ms(), pushed=True)  # type: ignore[method-assign]
        with pytest.raises(LoseItError, match="sync token is behind"):
            h.svc.log_food(YOGURT, when=DAY.isoformat())
