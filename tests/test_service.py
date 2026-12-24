"""Service layer: operations end to end against a fake gateway.

The fake decodes every bundle it is sent, so these assert on what would have
gone over the wire, not on which internal function was called.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from loseit_mcp import service as service_module
from loseit_mcp import wire
from loseit_mcp.auth import Session
from loseit_mcp.config import Settings
from loseit_mcp.gateway import LoseItAuthError, LoseItError
from loseit_mcp.service import (
    FOOD_CACHE,
    SNAPSHOT_CACHE,
    LoseItService,
    _parse_date,
    account_today,
    parse_meal,
)
from loseit_mcp.snapshot import day_number
from tests.conftest import make_jwt
from tests.fakes import FakeGateway, catalog_food, make_snapshot, search_response, uid

DAY = date(2026, 12, 16)
YOGURT = uid(1).hex()


@pytest.fixture(autouse=True)
def _clean_caches() -> Iterator[None]:
    FOOD_CACHE.clear()
    SNAPSHOT_CACHE.clear()
    yield
    FOOD_CACHE.clear()
    SNAPSHOT_CACHE.clear()


def _snapshot() -> bytes:
    return make_snapshot(
        entries=[
            {
                "uid": uid(10),
                "food_uid": uid(2),
                "day": DAY,
                "meal": 0,
                "nutrients": {"Calories": 300.0, "Protein": 20.0},
            },
        ],
        foods=[
            {
                "uid": uid(2),
                "name": "Toast",
                "measure_id": 30,
                "quantity": 2.0,
                "base_units": 2.0,
                "usages": 4,
                "nutrients": {"Calories": 300.0, "Protein": 20.0},
            },
        ],
        days=[{"day": DAY, "food": 300.0, "budget": 1900.0}],
        weights=[(DAY - timedelta(days=3), 181.0, 0), (DAY, 180.0, 0)],
    )


def _search() -> bytes:
    return search_response(
        catalog_food(
            uid(1),
            "Greek Yogurt",
            brand="Fage",
            category="Yogurt",
            nutrients={"energy": 100.0, "protein": 18.0, "carbohydrate": 7.0, "fat": 0.0},
            servings=[(8, 170.0)],
        )
    )


class Harness:
    def __init__(self, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
        self.gateways: list[FakeGateway] = []
        self.logins = 0
        self.snapshot = _snapshot()
        self.search = _search()

        def resolve(_settings: Settings, *, force_login: bool = False) -> Session:
            if force_login:
                self.logins += 1
            return Session(
                token=make_jwt(sub="10313492") + str(self.logins),
                user_id="10313492",
                user_name="Tester",
                email="user@example.com",
            )

        monkeypatch.setattr(service_module, "resolve_session", resolve)

        def build(svc: LoseItService, session: Session) -> FakeGateway:
            gw = FakeGateway(
                snapshot_bytes=self.snapshot,
                search_bytes=self.search,
                token=session.token,
                user_id=int(session.user_id),
            )
            self.gateways.append(gw)
            return gw

        monkeypatch.setattr(LoseItService, "_build_client", build)
        self.svc = LoseItService(settings)

    @property
    def gw(self) -> FakeGateway:
        return self.gateways[-1]

    def sent(self) -> list[Any]:
        return [b for g in self.gateways for b in g.sent]


@pytest.fixture
def h(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(settings, monkeypatch)


class TestSearchAndDescribe:
    def test_hits_carry_nutrition(self, h: Harness) -> None:
        (hit,) = h.svc.search_food("yogurt", limit=5)
        assert hit["food_id"] == YOGURT
        assert hit["nutrition_available"] is True
        assert hit["nutrients_per_serving"]["calories"] == 100.0
        assert hit["primary_serving"]["native_qty_per_serving"] == 170.0
        assert h.gw.calls == ["search:yogurt:5"], "one request, no per-hit lookups"

    def test_the_limit_is_bounded(self, h: Harness) -> None:
        h.svc.search_food("yogurt", limit=10_000)
        assert h.gw.calls == ["search:yogurt:50"]

    def test_an_empty_query_is_refused(self, h: Harness) -> None:
        with pytest.raises(ValueError):
            h.svc.search_food("  ")

    def test_a_searched_food_can_be_described_without_a_download(self, h: Harness) -> None:
        h.svc.search_food("yogurt")
        assert h.svc.describe_food(YOGURT)["name"] == "Greek Yogurt"
        assert "snapshot" not in h.gw.calls

    def test_a_library_food_is_described_from_the_snapshot(self, h: Harness) -> None:
        detail = h.svc.describe_food(uid(2).hex())
        assert detail["name"] == "Toast"
        assert detail["source"] == "library"
        assert detail["nutrients_per_serving"]["calories"] == 150.0

    def test_an_unknown_food_says_to_search_again(self, h: Harness) -> None:
        with pytest.raises(ValueError, match="run search_food again"):
            h.svc.describe_food(uid(99).hex())

    def test_a_malformed_id_is_refused_before_any_request(self, h: Harness) -> None:
        with pytest.raises(ValueError, match="32-character"):
            h.svc.describe_food("not-an-id")
        assert not h.gateways


class TestDiary:
    def test_entries_and_totals(self, h: Harness) -> None:
        day = h.svc.get_diary(DAY.isoformat())
        assert day["entry_count"] == 1
        assert day["total_calories"] == 300.0
        assert day["calorie_budget"] == 1900.0
        assert day["calories_remaining"] == 1600.0
        assert day["entries"][0]["entry_id"] == uid(10).hex()

    def test_an_empty_day(self, h: Harness) -> None:
        day = h.svc.get_diary("2026-01-01")
        assert day["entry_count"] == 0 and day["entries"] == []

    def test_back_to_back_reads_download_once(self, h: Harness) -> None:
        h.svc.get_diary(DAY.isoformat())
        h.svc.get_weight_history(end=DAY.isoformat())
        assert h.gw.calls.count("snapshot") == 1


class TestLogFood:
    def test_dry_run_sends_nothing(self, h: Harness) -> None:
        h.svc.search_food("yogurt")
        result = h.svc.log_food(YOGURT, meal="lunch", serving_amount=85, serving_unit="g",
                                when=DAY.isoformat(), dry_run=True)
        assert result["dry_run"] is True
        assert (result["amount"], result["unit"], result["servings"]) == (85, "Grams", 0.5)
        assert result["calories"] == 50.0
        assert not h.sent()

    def test_a_log_is_sent_and_confirmed(self, h: Harness) -> None:
        h.svc.search_food("yogurt")
        result = h.svc.log_food(YOGURT, meal="dinner", servings=2, when=DAY.isoformat())
        (bundle,) = h.sent()
        (entry,) = bundle.records(7)
        ctx = wire.sub(entry, 2)
        assert wire.first(ctx, 2) == day_number(DAY)
        assert wire.first(ctx, 3) == 2
        assert wire.first(ctx, 5).hex() == result["entry_id"]
        (daily,) = bundle.records(12)
        assert wire.first(daily, 3) == 500.0, "300 already eaten + 200"
        assert result["food"] == {"food_id": YOGURT, "name": "Greek Yogurt", "brand": "Fage"}

    def test_a_write_reads_a_fresh_snapshot(self, h: Harness) -> None:
        """A banner total computed from a cached copy would overwrite a change
        another device made in the meantime."""
        h.svc.get_diary(DAY.isoformat())
        h.svc.search_food("yogurt")
        h.svc.log_food(YOGURT, when=DAY.isoformat())
        assert h.gw.calls.count("snapshot") == 2

    def test_a_write_invalidates_the_cached_snapshot(self, h: Harness) -> None:
        h.svc.search_food("yogurt")
        h.svc.log_food(YOGURT, when=DAY.isoformat())
        h.svc.get_diary(DAY.isoformat())
        assert h.gw.calls.count("snapshot") == 2

    def test_a_library_food_keeps_its_usage_count(self, h: Harness) -> None:
        h.svc.log_food(uid(2).hex(), meal="breakfast", servings=1, when=DAY.isoformat())
        (library,) = h.sent()[0].records(2)
        assert wire.first(library, 6) == 5, "4 earlier uses + this one"

    def test_an_unacknowledged_write_is_reported(self, h: Harness) -> None:
        h.svc.search_food("yogurt")
        h.gw.ack = False
        with pytest.raises(LoseItError, match="did not confirm.*Gateway reply"):
            h.svc.log_food(YOGURT, when=DAY.isoformat())

    def test_meals(self, h: Harness) -> None:
        assert [parse_meal(m) for m in ("Breakfast", "lunch", "supper", "snack")] == [0, 1, 2, 3]
        with pytest.raises(ValueError):
            parse_meal("brunch")


class TestPortionValidation:
    def test_amount_without_unit_raises(self, h: Harness) -> None:
        with pytest.raises(ValueError, match="together"):
            h.svc.log_food(YOGURT, serving_amount=100, dry_run=True)

    def test_unit_without_amount_raises(self, h: Harness) -> None:
        with pytest.raises(ValueError, match="together"):
            h.svc.log_food(YOGURT, serving_unit="g", dry_run=True)

    def test_servings_combined_with_amount_raises(self, h: Harness) -> None:
        with pytest.raises(ValueError, match="not both"):
            h.svc.log_food(YOGURT, servings=1, serving_amount=100, serving_unit="g", dry_run=True)


class TestCustomFood:
    def test_every_nutrient_is_recorded(self, h: Harness) -> None:
        """saturated_fat_g used to be dropped by the GWT SDK's payload builder."""
        result = h.svc.log_custom_food(
            "Lasagna", 400, protein_g=25, saturated_fat_g=8, servings=1.5, dry_run=True
        )
        assert result["calories"] == 600.0
        assert result["nutrients"]["saturated_fat_g"] == 12.0
        assert "ignored_nutrients" not in result

    def test_it_becomes_a_new_library_food(self, h: Harness) -> None:
        result = h.svc.log_custom_food("Lasagna", 400, brand="Mom", when=DAY.isoformat())
        (bundle,) = h.sent()
        (library,) = bundle.records(2)
        ident = wire.sub(library, 2)
        assert wire.text(ident, 2) == "Lasagna"
        assert wire.text(ident, 5) == "Mom"
        assert wire.first(ident, 8).hex() == result["food"]["food_id"]
        assert FOOD_CACHE.get(result["food"]["food_id"]) is None, "user data stays out of the shared cache"

    @pytest.mark.parametrize(("kwargs", "match"), [({"name": " "}, "name"), ({"servings": 0}, "servings"),
                                                   ({"protein_g": -1}, "negative")])
    def test_bad_input(self, h: Harness, kwargs: dict[str, Any], match: str) -> None:
        args = {"name": "X", "calories": 100, **kwargs}
        with pytest.raises(ValueError, match=match):
            h.svc.log_custom_food(**args)


class TestDelete:
    def test_it_sends_a_tombstone(self, h: Harness) -> None:
        result = h.svc.delete_entry(uid(10).hex(), when=DAY.isoformat())
        assert result["deleted"]["food_name"] == "Toast"
        (bundle,) = h.sent()
        (tomb,) = bundle.records(7)
        assert wire.first(wire.sub(tomb, 2), 6) == 1
        (daily,) = bundle.records(12)
        assert wire.first(daily, 3) == 0.0

    def test_the_wrong_day_is_refused(self, h: Harness) -> None:
        with pytest.raises(ValueError, match="No entry"):
            h.svc.delete_entry(uid(10).hex(), when="2026-12-15")
        assert not h.sent()

    def test_a_malformed_id_is_refused(self, h: Harness) -> None:
        with pytest.raises(ValueError, match="entry_id"):
            h.svc.delete_entry("abc")


class TestWeight:
    def test_history(self, h: Harness) -> None:
        hist = h.svc.get_weight_history(end=DAY.isoformat(), days=7)
        assert hist["count"] == 2
        assert (hist["latest"], hist["change"]) == (180.0, -1.0)

    def test_history_span_is_bounded(self, h: Harness) -> None:
        with pytest.raises(ValueError, match="maximum"):
            h.svc.get_weight_history(start="1990-01-01", end=DAY.isoformat())

    def test_log(self, h: Harness) -> None:
        h.svc.log_weight(179.5, when=DAY.isoformat())
        (w,) = h.sent()[0].records(6)
        assert (wire.first(w, 1), wire.first(w, 2)) == (day_number(DAY), 179.5)

    def test_dry_run_and_validation(self, h: Harness) -> None:
        assert h.svc.log_weight(179.5, dry_run=True)["dry_run"] is True
        with pytest.raises(ValueError):
            h.svc.log_weight(0)
        assert not h.sent()


class TestSnapshotCacheIsolation:
    def test_it_is_keyed_by_token_not_user_id(self) -> None:
        """The user id is an unverified JWT claim. A forged token naming
        someone else's id must not be served their cached diary."""
        SNAPSHOT_CACHE.put("real-token", 1, b"diary")
        assert SNAPSHOT_CACHE.get("real-token") == b"diary"
        assert SNAPSHOT_CACHE.get("forged-token") is None

    def test_invalidation_covers_every_token_of_the_account(self) -> None:
        SNAPSHOT_CACHE.put("a", 1, b"x")
        SNAPSHOT_CACHE.put("b", 1, b"y")
        SNAPSHOT_CACHE.put("c", 2, b"z")
        SNAPSHOT_CACHE.invalidate(1)
        assert SNAPSHOT_CACHE.get("a") is None and SNAPSHOT_CACHE.get("b") is None
        assert SNAPSHOT_CACHE.get("c") == b"z"


class TestRetrying:
    def test_a_read_reauthenticates_once(self, h: Harness) -> None:
        h.svc.client.fail_with.append(LoseItAuthError("HTTP 401", status=401))
        assert h.svc.get_diary(DAY.isoformat())["entry_count"] == 1
        assert h.logins == 1

    def test_a_read_retries_a_transient_fault(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(service_module.time, "sleep", lambda _s: None)
        h.svc.client.fail_with += [httpx.ReadTimeout("slow"), LoseItError("HTTP 503", status=503)]
        assert h.svc.search_food("yogurt")
        assert h.gw.calls.count("search:yogurt:15") == 3

    def test_a_rate_limit_is_not_retried(self, h: Harness) -> None:
        h.svc.client.fail_with.append(LoseItError("HTTP 429", status=429))
        with pytest.raises(LoseItError):
            h.svc.search_food("yogurt")
        assert h.gw.calls == ["search:yogurt:15"]

    def test_a_write_is_attempted_once_on_a_transient_failure(self, h: Harness) -> None:
        """A write that seemed to fail may have landed; a retry could log twice."""
        h.svc.search_food("yogurt")
        gw = h.svc.client

        def failing(body: bytes) -> bytes:
            if not wire.parse(body).get(1):
                return b""  # the clock check before the write
            gw.calls.append("post")
            raise LoseItError("HTTP 503", status=503)

        gw.post_bundle = failing  # type: ignore[method-assign]
        with pytest.raises(LoseItError):
            h.svc.log_food(YOGURT, when=DAY.isoformat())
        assert gw.calls.count("post") == 1

    def test_a_write_reauthenticates_once(self, h: Harness) -> None:
        h.svc.search_food("yogurt")
        h.svc.client.ack = True
        first = h.svc.client

        def expired(body: bytes) -> bytes:
            raise LoseItAuthError("HTTP 401", status=401)

        first.post_bundle = expired  # type: ignore[method-assign]
        h.svc.log_food(YOGURT, when=DAY.isoformat())
        assert h.logins == 1
        assert len(h.gateways[-1].sent) == 1, "sent once, on the fresh session"


class TestDates:
    def test_today_uses_account_offset(self) -> None:
        assert _parse_date("today", -7) == account_today(-7)

    def test_yesterday_is_relative_to_account_today(self) -> None:
        assert _parse_date("yesterday", 9) == account_today(9) - timedelta(days=1)

    def test_iso_dates_pass_through(self) -> None:
        assert _parse_date("2026-07-04") == date(2026, 7, 4)

    @pytest.mark.parametrize("bad", ["07/04/2026", "tomorrow", "2026-13-01"])
    def test_invalid_dates_raise(self, bad: str) -> None:
        with pytest.raises(ValueError):
            _parse_date(bad)

    def test_none_and_date_pass_through(self) -> None:
        assert _parse_date(None) is None
        assert _parse_date(date(2026, 1, 2)) == date(2026, 1, 2)
