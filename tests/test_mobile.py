"""The mobile-API building blocks: wire codec, foods, snapshot, records.

Expected wire layouts here come from the iOS app's own sync traffic for this
account (2026-12-16), not from the published notes the port started from, in
the two places where those differ.
"""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest

from loseit_mcp import records, wire
from loseit_mcp.foods import (
    MASS,
    VOLUME,
    Food,
    Serving,
    decode_catalog_food,
    decode_search_response,
    describe,
    portion_for,
    resolve_unit,
    scaled,
)
from loseit_mcp.gateway import device_id_for
from loseit_mcp.snapshot import EPOCH, Snapshot, day_date, day_number
from loseit_mcp.wire import Msg, WireError
from tests.fakes import catalog_food, decode_bundle, make_snapshot, search_response, uid

DAY = date(2026, 12, 16)


class TestWire:
    def test_round_trip(self) -> None:
        nested = Msg().str(1, "inner")
        raw = bytes(Msg().int(1, 7).double(2, 1.5).str(3, "héllo").msg(4, nested).raw(5, b"\x00"))
        m = wire.parse(raw)
        assert wire.first(m, 1) == 7
        assert wire.first(m, 2) == 1.5
        assert wire.text(m, 3) == "héllo"
        assert wire.text(wire.sub(m, 4), 1) == "inner"
        assert wire.first(m, 5) == b"\x00"

    def test_minus_one_is_a_ten_byte_varint(self) -> None:
        """protobuf-java sign-extends int32 -1, and Lose It uses it as "unset"."""
        raw = bytes(Msg().int(1, -1))
        assert len(raw) == 11
        assert wire.signed(wire.first(wire.parse(raw), 1)) == -1

    def test_repeated_fields_keep_order(self) -> None:
        raw = bytes(Msg().int(1, 1).int(1, 2).int(1, 3))
        assert wire.parse(raw)[1] == [1, 2, 3]

    @pytest.mark.parametrize("bad", [b"\x0a\x05ab", b"\x08", b"\x09\x00\x00", b"\x00\x01"])
    def test_malformed_input_raises(self, bad: bytes) -> None:
        with pytest.raises(WireError):
            wire.parse(bad)

    def test_a_wire_error_is_not_an_argument_error(self) -> None:
        """errors.translate passes ValueError through as the caller's mistake;
        a decoding failure is ours, and must not look like theirs."""
        assert not issubclass(WireError, ValueError)


class TestDays:
    def test_epoch(self) -> None:
        """Day 1 is 2001-01-01. Verified: day 9462 is a weigh-in recorded on
        2026-11-27."""
        assert day_number(date(2001, 1, 1)) == 1
        assert day_number(date(2026, 11, 27)) == 9462
        assert day_date(9462) == date(2026, 11, 27)
        assert day_date(0) == EPOCH


class TestDeviceId:
    def test_it_is_stable_and_case_insensitive(self) -> None:
        assert device_id_for("A@Example.com") == device_id_for(" a@example.com ")

    def test_it_differs_per_account_and_reveals_nothing(self) -> None:
        one, two = device_id_for("a@example.com"), device_id_for("b@example.com")
        assert one != two
        assert "example" not in one.lower()


def _yogurt() -> Food:
    raw = bytes(
        catalog_food(
            uid(1),
            "Greek Yogurt, Total, 0%",
            brand="Fage",
            category="Yogurt",
            nutrients={
                "energy": 100.0,
                "protein": 18.0,
                "carbohydrate": 7.0,
                "fat": 0.0,
                "weight": 170.0,
                "potassium": 240.0,
            },
            servings=[(8, 170.0), (640, 1.0)],
        )
    )
    food = decode_catalog_food(raw)
    assert food is not None
    return food


class TestCatalogDecoding:
    def test_fields(self) -> None:
        food = _yogurt()
        assert food.food_id == uid(1).hex()
        assert (food.name, food.brand, food.category) == ("Greek Yogurt, Total, 0%", "Fage", "Yogurt")
        assert food.nutrients["calories"] == 100.0
        assert food.nutrients["protein_g"] == 18.0
        assert food.nutrients["total_fat_g"] == 0.0, "a real zero stays zero"
        assert "fiber_g" not in food.nutrients, "absent is unknown, not zero"
        assert food.servings == (Serving(8, 170.0), Serving(640, 1.0))

    def test_the_weight_key_becomes_a_gram_serving_when_none_is_listed(self) -> None:
        raw = bytes(
            catalog_food(uid(2), "Bar", nutrients={"energy": 200.0, "weight": 40.0}, servings=[(5, 1.0)])
        )
        food = decode_catalog_food(raw)
        assert food is not None
        assert food.per_serving(MASS) == 40.0

    def test_unknown_measures_are_dropped(self) -> None:
        raw = bytes(catalog_food(uid(3), "Odd", servings=[(9999, 1.0), (5, 1.0)]))
        food = decode_catalog_food(raw)
        assert food is not None and food.servings == (Serving(5, 1.0),)

    def test_a_food_without_a_valid_id_is_skipped(self) -> None:
        assert decode_catalog_food(bytes(Msg().raw(1, b"short").str(2, "x"))) is None

    def test_search_response(self) -> None:
        body = search_response(catalog_food(uid(1), "A"), catalog_food(uid(2), "B"))
        assert [f.name for f in decode_search_response(body)] == ["A", "B"]

    def test_describe(self) -> None:
        d = describe(_yogurt())
        assert d["primary_serving"]["native_qty_per_serving"] == 170.0
        assert d["primary_serving"]["unit"] == "Grams"
        assert d["servings"] == ["170 Grams", "1 Container"]
        assert d["cross_class_conversion"] == {"per_serving_g": 170.0, "per_serving_ml": None}


class TestPortions:
    def test_grams(self) -> None:
        p = portion_for(_yogurt(), amount=85, unit="g")
        assert (p.measure_id, p.quantity, p.base_units) == (8, 85, 0.5)

    def test_any_weight_converts(self) -> None:
        p = portion_for(_yogurt(), amount=0.17, unit="kg")
        assert p.base_units == pytest.approx(1.0)
        assert p.measure_id == 9

    def test_a_listed_count_unit(self) -> None:
        p = portion_for(_yogurt(), amount=2, unit="containers")
        assert (p.measure_id, p.base_units) == (640, 2.0)

    def test_servings_multiply_the_primary_serving(self) -> None:
        p = portion_for(_yogurt(), servings=1.5)
        assert (p.measure_id, p.quantity, p.base_units) == (8, 255.0, 1.5)

    def test_default_is_one_serving(self) -> None:
        assert portion_for(_yogurt()).base_units == 1.0

    def test_oz_is_weight_for_a_food_with_a_weight(self) -> None:
        p = portion_for(_yogurt(), amount=6, unit="oz")
        assert p.measure_id == 6
        assert p.base_units == pytest.approx(6 * 28.349523125 / 170)
        assert p.note and "weight" in p.note

    def test_oz_is_volume_for_a_food_only_measured_by_volume(self) -> None:
        milk = Food(uid(4).hex(), "Milk", nutrients={"calories": 120.0}, servings=(Serving(3, 1.0),))
        p = portion_for(milk, amount=8, unit="oz")
        assert p.measure_id == 10
        assert p.base_units == pytest.approx(1.0, rel=1e-3)
        assert p.note and "fluid" in p.note

    def test_crossing_weight_and_volume_is_refused(self) -> None:
        with pytest.raises(ValueError, match="no serving by volume") as caught:
            portion_for(_yogurt(), amount=1, unit="cup")
        assert "container" in str(caught.value), "the refusal names what would work"

    def test_an_unlisted_count_unit_is_refused(self) -> None:
        with pytest.raises(ValueError, match="not measured in"):
            portion_for(_yogurt(), amount=1, unit="slice")

    def test_an_unknown_unit_is_refused(self) -> None:
        with pytest.raises(ValueError, match="Unknown unit"):
            portion_for(_yogurt(), amount=1, unit="handful")

    def test_serving_is_always_available(self) -> None:
        assert portion_for(_yogurt(), amount=2, unit="serving").base_units == 2.0

    @pytest.mark.parametrize(
        ("unit", "measure_id"),
        [("g", 8), ("Grams", 8), ("mL", 11), ("tbsp", 2), ("fl_oz", 10), ("fl oz", 10), ("CUP", 3)],
    )
    def test_unit_aliases(self, unit: str, measure_id: int) -> None:
        assert resolve_unit(unit) == measure_id

    def test_scaling_keeps_unknowns_unknown(self) -> None:
        assert scaled({"calories": 100.0, "fiber_g": None}, 0.5) == {"calories": 50.0, "fiber_g": None}

    def test_volume_conversion(self) -> None:
        milk = Food(uid(5).hex(), "Milk", servings=(Serving(3, 1.0),))
        assert milk.per_serving(VOLUME) == pytest.approx(236.588, rel=1e-4)
        assert portion_for(milk, amount=120, unit="ml").base_units == pytest.approx(0.5072, rel=1e-3)


class TestSnapshot:
    def _snap(self) -> Snapshot:
        return Snapshot(
            make_snapshot(
                entries=[
                    {
                        "uid": uid(10),
                        "food_uid": uid(1),
                        "day": DAY,
                        "meal": 0,
                        "quantity": 85.0,
                        "base_units": 0.5,
                        "measure_id": 8,
                        "measure_name": "Gram",
                        "measure_plural": "Grams",
                        "nutrients": {"Calories": 50.0, "Protein": 9.0, "Fiber": -1.0},
                    },
                    {
                        "uid": uid(11),
                        "food_uid": uid(2),
                        "day": DAY,
                        "meal": 2,
                        "order": 4,
                        "nutrients": {"Calories": 300.0},
                    },
                    {"uid": uid(12), "food_uid": uid(2), "day": DAY, "deleted": 1},
                    {"uid": uid(13), "food_uid": uid(2), "day": date(2026, 12, 15)},
                ],
                foods=[
                    {
                        "uid": uid(1),
                        "name": "Yogurt",
                        "brand": "Fage",
                        "image": "Yogurt",
                        "measure_id": 8,
                        "quantity": 85.0,
                        "base_units": 0.5,
                        "usages": 7,
                        "nutrients": {"Calories": 50.0, "Protein": 9.0, "Fiber": -1.0},
                    },
                    {"uid": uid(2), "name": "Calories"},
                ],
                servings=[(uid(1), 640, 1.0, 1.0)],
                overrides=[(uid(11), "Leftover lasagna")],
                days=[{"day": date(2026, 12, 14), "budget": 1800.0, "food": 1700.0}],
                weights=[(date(2026, 12, 1), 180.4, 0), (date(2026, 12, 8), 179.0, 1)],
            )
        )

    def test_entries_for_a_day(self) -> None:
        entries = self._snap().entries(DAY)
        assert [e.entry_id for e in entries] == [uid(10).hex(), uid(11).hex()], "deleted excluded"
        first = entries[0].to_dict()
        assert first["food_name"] == "Yogurt" and first["food_brand"] == "Fage"
        assert (first["amount"], first["unit"], first["servings"]) == (85.0, "Grams", 0.5)
        assert first["meal"] == "breakfast"
        assert first["nutrients"] == {"calories": 50.0, "protein_g": 9.0}, "-1 is unknown"

    def test_an_override_name_wins(self) -> None:
        """Quick "Add Calories" entries all use one food; their names live in
        EntityValues."""
        assert self._snap().entries(DAY)[1].name == "Leftover lasagna"

    def test_next_order(self) -> None:
        snap = self._snap()
        assert snap.next_order(DAY, 2) == 5
        assert snap.next_order(DAY, 3) == 0

    def test_day_totals_fall_back_to_the_latest_profile(self) -> None:
        totals = self._snap().day_totals(DAY)
        assert totals is not None
        assert totals.budget == 1800.0, "profile carried from the latest earlier day"
        assert totals.food == 0.0, "but not that day's eating"
        assert not totals.exists

    def test_weights_exclude_deleted(self) -> None:
        weights = self._snap().weights(date(2026, 11, 1), DAY)
        assert [(w["date"], w["weight"]) for w in weights] == [("2026-12-01", 180.4)]

    def test_library_food_is_per_base_serving(self) -> None:
        food = self._snap().library_food(uid(1))
        assert food is not None
        assert food.nutrients["calories"] == 100.0, "50 kcal for 0.5 base servings"
        assert food.nutrients["fiber_g"] is None
        assert food.servings == (Serving(8, 170.0), Serving(640, 1.0))
        assert food.total_usages == 7
        assert food.source == "library"

    def test_unknown_library_food(self) -> None:
        assert self._snap().library_food(uid(99)) is None


class TestRecords:
    def _log(self) -> tuple[records.Plan, Food]:
        food = _yogurt()
        portion = portion_for(food, amount=85, unit="g")
        snap = Snapshot(make_snapshot(days=[{"day": DAY, "food": 1000.0, "budget": 1900.0}]))
        plan = records.plan_log(
            user_id=42,
            entry_uid=uid(77),
            day=DAY,
            meal=1,
            order=3,
            food=food,
            portion=portion,
            totals=scaled(food.nutrients, portion.base_units),
            day_totals=snap.day_totals(DAY),
        )
        return plan, food

    def test_log_entry_layout(self) -> None:
        plan, food = self._log()
        sent = decode_bundle(plan.body)
        assert sent.user_id == 42
        (entry,) = sent.records(7)
        ctx = wire.sub(entry, 2)
        assert wire.first(ctx, 2) == day_number(DAY)
        assert (wire.first(ctx, 3), wire.first(ctx, 4)) == (1, 3)
        assert wire.first(ctx, 5) == uid(77)
        assert wire.first(ctx, 6) == 0

        ident = wire.sub(entry, 3)
        assert wire.text(ident, 2) == food.name
        assert wire.text(ident, 5) == "Fage", "field 5 is the brand"
        assert wire.text(ident, 6) == "Yogurt"
        assert wire.first(ident, 8) == food.uid

    def test_product_type_is_zero_whatever_the_curation(self) -> None:
        """A catalog curation level in field 4 gets the bundle an HTTP 500."""
        food = dataclasses.replace(_yogurt(), curation=10)
        portion = portion_for(food, servings=1)
        plan = records.plan_log(
            user_id=42,
            entry_uid=uid(77),
            day=DAY,
            meal=1,
            order=0,
            food=food,
            portion=portion,
            totals=scaled(food.nutrients, portion.base_units),
            day_totals=None,
        )
        sent = decode_bundle(plan.body)
        (entry,) = sent.records(7)
        (library,) = sent.records(2)
        assert wire.first(wire.sub(entry, 3), 4) == 0
        assert wire.first(wire.sub(library, 2), 4) == 0

    def test_serving_size_carries_base_units_then_quantity(self) -> None:
        plan, _ = self._log()
        (entry,) = decode_bundle(plan.body).records(7)
        serving = wire.sub(entry, 4)
        size = wire.sub(serving, 1)
        assert (wire.first(size, 2), wire.first(size, 3)) == (0.5, 85.0)
        assert wire.first(wire.sub(size, 4), 1) == 8
        nutrients = wire.sub(serving, 2)
        assert wire.first(nutrients, 1) == 0.5
        assert wire.first(nutrients, 2) == 50.0, "totals, not per serving"

    def test_unknown_nutrients_are_left_out_of_the_map(self) -> None:
        """The server refuses -1 inside the map; the fixed fields carry it."""
        plan, _ = self._log()
        (entry,) = decode_bundle(plan.body).records(7)
        nutrients = wire.sub(wire.sub(entry, 4), 2)
        keys = {wire.text(wire.parse(e), 1) for e in nutrients[13]}
        assert keys == {"energy", "protein", "carbohydrate", "fat"}
        assert wire.first(nutrients, 8) == -1.0, "fiber unknown in the fixed field"

    def test_the_food_joins_the_library(self) -> None:
        plan, food = self._log()
        (library,) = decode_bundle(plan.body).records(2)
        assert wire.first(wire.sub(library, 2), 8) == food.uid
        assert wire.first(library, 5) == (day_number(DAY) - 1) * 24
        assert wire.first(wire.sub(wire.sub(library, 3), 1), 5) == 1

    def test_the_banner_moves_by_the_entry(self) -> None:
        plan, _ = self._log()
        (daily,) = decode_bundle(plan.body).records(12)
        assert wire.first(daily, 3) == 1050.0
        assert wire.first(wire.sub(daily, 2), 1) == 1900.0
        assert len(plan.txn_ids) == 2

    def test_delete_is_a_tombstone_and_decrements_the_banner(self) -> None:
        snap = Snapshot(
            make_snapshot(
                entries=[
                    {
                        "uid": uid(5),
                        "food_uid": uid(1),
                        "day": DAY,
                        "created": 123,
                        "nutrients": {"Calories": 200.0},
                    }
                ],
                foods=[{"uid": uid(1), "name": "Toast"}],
                days=[{"day": DAY, "food": 500.0}],
            )
        )
        entry = snap.entry(uid(5))
        assert entry is not None
        plan = records.plan_delete(user_id=1, entry=entry, day_totals=snap.day_totals(DAY))
        sent = decode_bundle(plan.body)
        (tomb,) = sent.records(7)
        ctx = wire.sub(tomb, 2)
        assert wire.first(ctx, 5) == uid(5) and wire.first(ctx, 6) == 1
        assert wire.first(ctx, 12) == 123, "the original creation time is kept"
        (daily,) = sent.records(12)
        assert wire.first(daily, 3) == 300.0
        assert not sent.records(2), "a delete does not touch the library"

    def test_weight(self) -> None:
        plan = records.plan_weight(user_id=1, day=DAY, weight=181.2)
        (w,) = decode_bundle(plan.body).records(6)
        assert wire.first(w, 1) == day_number(DAY)
        assert wire.first(w, 2) == 181.2
        assert wire.first(w, 5) == 0

    def test_acknowledged(self) -> None:
        reply = bytes(Msg().int(1, 5).int(1, 9).int(4, 1))
        assert records.acknowledged(reply) == {5, 9}
        assert records.acknowledged(b"\xff") == set()

    def test_describe_reply(self) -> None:
        reply = bytes(Msg().int(1, 5).int(4, 1).str(6, "conflict"))
        expected = f"{len(reply)} bytes, fields 1=[5] 4=[1] 6=['conflict']"
        assert records.describe_reply(reply) == expected
        assert records.describe_reply(b"") == "empty reply"
        assert "not protobuf: '<html>'" in records.describe_reply(b"<html>")
