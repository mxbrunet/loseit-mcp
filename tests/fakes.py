"""Test doubles for the mobile sync API.

``make_snapshot`` builds a real SQLite file with the columns the snapshot
reader uses, so reads are tested against SQL rather than a mock of it.
``FakeGateway`` answers like the gateway does, and decodes every bundle it is
sent so tests can assert on what would have gone over the wire.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from loseit_mcp import wire
from loseit_mcp.snapshot import day_number
from loseit_mcp.wire import Msg

_NUTRIENT_COLS = (
    "Calories",
    "Fat",
    "SaturatedFat",
    "Cholesterol",
    "Sodium",
    "Carbohydrates",
    "Fiber",
    "Sugars",
    "Protein",
)

_SCHEMA = f"""
CREATE TABLE FoodLogEntries (
    Id INTEGER, Date INTEGER, Timestamp INTEGER, TimeZoneOffset REAL, MealType INTEGER,
    EntryOrder INTEGER, FoodId INTEGER, BaseUnits REAL, Quantity REAL, MeasureId INTEGER,
    MeasureName TEXT, MeasureNamePlural TEXT,
    {", ".join(f"{c} REAL" for c in _NUTRIENT_COLS)},
    UniqueId BLOB, FoodUniqueId BLOB, Deleted INTEGER, LocallyMigratedRecord INTEGER,
    Created INTEGER, LastUpdated INTEGER
);
CREATE TABLE ActiveFoods (
    Id INTEGER, Name TEXT, UsdaNum INTEGER, ProductType INTEGER, ProductName TEXT,
    Image TEXT, LastUsed INTEGER, TotalUsages INTEGER, MeasureId INTEGER, MeasureName TEXT,
    MeasureNamePlural TEXT, LastServingQuantity REAL, LastServingBaseUnits REAL,
    {", ".join(f"LastServing{c} REAL" for c in _NUTRIENT_COLS)},
    Visible INTEGER, UniqueId BLOB, VisibleInMyFoods INTEGER, LocallyMigratedRecord INTEGER,
    LastUpdated INTEGER
);
CREATE TABLE ActiveFoodServings (
    FoodUniqueId BLOB, MeasureId INTEGER, Quantity FLOAT, BaseMultiplier FLOAT,
    Created INTEGER, LastUpdated INTEGER, Deleted INTEGER DEFAULT 0
);
CREATE TABLE EntityValues (
    EntityId BLOB, EntityType INTEGER, Name TEXT, Value TEXT, Deleted INTEGER, LastUpdated INTEGER
);
CREATE TABLE DailyLogEntries (
    Date INTEGER, CurrentWeight REAL, CurrentEER REAL, CurrentActivityLevel INTEGER,
    BudgetCalories REAL, FoodCalories REAL, ExerciseCalories REAL, LastUpdated INTEGER
);
CREATE TABLE RecordedWeights (Date INTEGER, Weight REAL, LastUpdated INTEGER, Deleted INTEGER);
"""


def uid(n: int) -> bytes:
    return n.to_bytes(16, "big")


def make_snapshot(
    *,
    entries: list[dict[str, Any]] = (),
    foods: list[dict[str, Any]] = (),
    servings: list[tuple[bytes, int, float, float]] = (),
    overrides: list[tuple[bytes, str]] = (),
    days: list[dict[str, Any]] = (),
    weights: list[tuple[date, float, int]] = (),
) -> bytes:
    con = sqlite3.connect(":memory:")
    con.executescript(_SCHEMA)
    for e in entries:
        nutrients = e.get("nutrients", {})
        con.execute(
            "INSERT INTO FoodLogEntries (Date, MealType, EntryOrder, BaseUnits, Quantity,"
            " MeasureId, MeasureName, MeasureNamePlural, "
            + ", ".join(_NUTRIENT_COLS)
            + ", UniqueId, FoodUniqueId, Deleted, Created, LastUpdated) VALUES ("
            + ", ".join("?" * (8 + len(_NUTRIENT_COLS) + 5))
            + ")",
            (
                day_number(e["day"]),
                e.get("meal", 1),
                e.get("order", 0),
                e.get("base_units", 1.0),
                e.get("quantity", 1.0),
                e.get("measure_id", 31),
                e.get("measure_name", "Serving"),
                e.get("measure_plural", "Servings"),
                *(nutrients.get(c, -1.0) for c in _NUTRIENT_COLS),
                e["uid"],
                e["food_uid"],
                e.get("deleted", 0),
                e.get("created", 1_700_000_000_000),
                e.get("updated", 1_700_000_000_000),
            ),
        )
    for f in foods:
        nutrients = f.get("nutrients", {})
        con.execute(
            "INSERT INTO ActiveFoods (Name, ProductName, Image, TotalUsages, MeasureId,"
            " LastServingQuantity, LastServingBaseUnits, "
            + ", ".join(f"LastServing{c}" for c in _NUTRIENT_COLS)
            + ", UniqueId, Visible) VALUES ("
            + ", ".join("?" * (7 + len(_NUTRIENT_COLS) + 2))
            + ")",
            (
                f["name"],
                f.get("brand", ""),
                f.get("image", "Food"),
                f.get("usages", 1),
                f.get("measure_id", 31),
                f.get("quantity", 1.0),
                f.get("base_units", 1.0),
                *(nutrients.get(c, -1.0) for c in _NUTRIENT_COLS),
                f["uid"],
                1,
            ),
        )
    for food_uid, measure_id, quantity, multiplier in servings:
        con.execute(
            "INSERT INTO ActiveFoodServings (FoodUniqueId, MeasureId, Quantity, BaseMultiplier)"
            " VALUES (?, ?, ?, ?)",
            (food_uid, measure_id, quantity, multiplier),
        )
    for entity, name in overrides:
        con.execute(
            "INSERT INTO EntityValues VALUES (?, 9, 'FoodLogOverrideName', ?, 0, 1)",
            (entity, name),
        )
    for d in days:
        con.execute(
            "INSERT INTO DailyLogEntries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                day_number(d["day"]),
                d.get("weight", 180.0),
                d.get("eer", 2400.0),
                d.get("activity", 1),
                d.get("budget", 1900.0),
                d.get("food", 0.0),
                d.get("exercise", 0.0),
                1,
            ),
        )
    for day, weight, deleted in weights:
        con.execute(
            "INSERT INTO RecordedWeights VALUES (?, ?, ?, ?)",
            (day_number(day), weight, 1_700_000_000_000, deleted),
        )
    con.commit()
    raw = con.serialize()
    con.close()
    return raw


def catalog_food(
    food_uid: bytes,
    name: str,
    *,
    brand: str = "",
    category: str = "",
    nutrients: dict[str, float] | None = None,
    servings: list[tuple[int, float]] = (),
) -> Msg:
    """A ``com.fitnow.foundation.food.v1.Food`` message."""
    values = Msg()
    for key, value in (nutrients or {}).items():
        values.msg(1, Msg().str(1, key).double(2, value))
    food = (
        Msg().raw(1, food_uid).str(2, name).str(3, brand).str(4, category).str(5, "en-US")
    )
    food.msg(6, values)
    for measure_id, size in servings:
        food.msg(7, Msg().int(1, measure_id).double(2, size))
    return food.int(8, 30).int(9, 1)


def search_response(*foods: Msg) -> bytes:
    out = Msg()
    for f in foods:
        out.msg(1, f)
    return bytes(out)


@dataclass
class SentBundle:
    user_id: int
    transactions: list[dict[int, list[Any]]]

    def records(self, field_no: int) -> list[dict[int, list[Any]]]:
        return [wire.parse(r) for tx in self.transactions for r in tx.get(field_no, [])]


def decode_bundle(body: bytes) -> SentBundle:
    top = wire.parse(body)
    return SentBundle(
        user_id=wire.first(top, 4),
        transactions=[wire.parse(t) for t in top.get(1, [])],
    )


@dataclass
class FakeGateway:
    """Stands in for :class:`loseit_mcp.gateway.Gateway`."""

    snapshot_bytes: bytes = b""
    search_bytes: bytes = b""
    token: str = "token"
    user_id: int = 10313492
    ack: bool = True
    sent: list[SentBundle] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    fail_with: list[Exception] = field(default_factory=list)
    closed: bool = False

    def _maybe_fail(self) -> None:
        if self.fail_with:
            raise self.fail_with.pop(0)

    def snapshot(self) -> bytes:
        self.calls.append("snapshot")
        self._maybe_fail()
        return self.snapshot_bytes

    def search(self, query: str, *, limit: int) -> bytes:
        self.calls.append(f"search:{query}:{limit}")
        self._maybe_fail()
        return self.search_bytes

    def barcode(self, code: str) -> bytes | None:
        self.calls.append(f"barcode:{code}")
        self._maybe_fail()
        return None

    def post_bundle(self, body: bytes) -> bytes:
        self.calls.append("post")
        self._maybe_fail()
        bundle = decode_bundle(body)
        top = wire.parse(body)
        if wire.first(top, 2) is not None and not top.get(1):
            return b""  # a pull, not a write
        self.sent.append(bundle)
        reply = Msg()
        if self.ack:
            for tx in bundle.transactions:
                reply.int(1, wire.first(tx, 1))
        return bytes(reply.int(4, 1))

    def close(self) -> None:
        self.closed = True
