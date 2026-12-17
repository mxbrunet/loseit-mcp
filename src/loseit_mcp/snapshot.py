"""Reading the account snapshot.

``gateway.loseit.com/user/database`` returns the account as the SQLite file
the phone app keeps locally. There is no lighter read: the gateway's other
read path returns records *changed* since a time, not records *for* a day, so
answering "what did I eat on the 3rd" from it would mean mirroring the whole
account anyway.

The file is opened in memory and never written to disk, so multi-tenant
serving keeps its promise of storing nothing.

Days are numbered from 2000-12-31 (day 1 is 2001-01-01). Nutrient columns use
-1 for "unknown", which is surfaced as ``None`` rather than as a value.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .foods import NUTRIENT_COLUMNS, Food, Serving, measure_label

EPOCH = date(2000, 12, 31)
MEALS = {0: "breakfast", 1: "lunch", 2: "dinner", 3: "snacks"}


def day_number(d: date) -> int:
    return (d - EPOCH).days


def day_date(n: int) -> date:
    return EPOCH + timedelta(days=n)


def _known(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return None if number < 0 else number


def _iso_ms(ms: Any) -> str | None:
    if not isinstance(ms, int) or ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


@dataclass(frozen=True)
class Entry:
    """One diary entry, with everything needed to re-send or delete it."""

    uid: bytes
    food_uid: bytes
    day: date
    meal: int
    order: int
    quantity: float
    base_units: float
    measure_id: int
    measure_name: str
    measure_plural: str
    created: int | None
    last_updated: int | None
    name: str
    brand: str
    image: str
    nutrients: dict[str, float | None]

    @property
    def entry_id(self) -> str:
        return self.uid.hex()

    @property
    def unit(self) -> str:
        if self.quantity == 1:
            return self.measure_name or measure_label(self.measure_id, 1)
        return self.measure_plural or self.measure_name or measure_label(self.measure_id, 2)

    def to_dict(self) -> dict[str, Any]:
        macros = {k: round(v, 2) for k, v in self.nutrients.items() if v is not None}
        calories = self.nutrients.get("calories")
        return {
            "entry_id": self.entry_id,
            "food_id": self.food_uid.hex(),
            "food_name": self.name,
            "food_brand": self.brand,
            "meal": MEALS.get(self.meal, str(self.meal)),
            "amount": round(self.quantity, 3),
            "unit": self.unit,
            "servings": round(self.base_units, 3),
            "calories": None if calories is None else round(calories, 1),
            "nutrients": macros,
            "logged_at": _iso_ms(self.last_updated),
        }


@dataclass(frozen=True)
class DayTotals:
    """A day's ``DailyLogEntries`` row, which drives the app's calorie banner."""

    day_num: int
    weight: float
    eer: float
    activity_level: int
    budget: float
    food: float
    exercise: float
    exists: bool


_ENTRY_COLUMNS = ", ".join(f'fle."{c}" AS "{k}"' for k, c in NUTRIENT_COLUMNS.items())
_ENTRY_SQL = f"""
SELECT fle.UniqueId, fle.FoodUniqueId, fle.Date, fle.MealType, fle.EntryOrder,
       fle.Quantity, fle.BaseUnits, fle.MeasureId, fle.MeasureName, fle.MeasureNamePlural,
       fle.Created, fle.LastUpdated, fle.Deleted,
       af.Name AS af_name, af.ProductName AS af_brand, af.Image AS af_image,
       (SELECT Value FROM EntityValues ev
         WHERE ev.EntityId = fle.UniqueId AND ev.Name = 'FoodLogOverrideName'
           AND COALESCE(ev.Deleted, 0) = 0
         ORDER BY ev.LastUpdated DESC LIMIT 1) AS override,
       {_ENTRY_COLUMNS}
FROM FoodLogEntries fle
LEFT JOIN ActiveFoods af ON af.UniqueId = fle.FoodUniqueId
"""


class Snapshot:
    """A read-only view over one downloaded account database."""

    def __init__(self, raw: bytes) -> None:
        self._con = sqlite3.connect(":memory:", check_same_thread=False)
        self._con.deserialize(raw)
        self._con.row_factory = sqlite3.Row
        self.size = len(raw)

    def close(self) -> None:
        self._con.close()

    def _entry(self, row: sqlite3.Row) -> Entry:
        name = row["af_name"] or "Food"
        return Entry(
            uid=bytes(row["UniqueId"]),
            food_uid=bytes(row["FoodUniqueId"] or b""),
            day=day_date(int(row["Date"])),
            meal=int(row["MealType"] or 0),
            order=int(row["EntryOrder"] or 0),
            quantity=float(row["Quantity"] if row["Quantity"] is not None else 1),
            base_units=float(row["BaseUnits"] if row["BaseUnits"] is not None else 1),
            measure_id=int(row["MeasureId"] or 31),
            measure_name=row["MeasureName"] or "",
            measure_plural=row["MeasureNamePlural"] or "",
            created=row["Created"],
            last_updated=row["LastUpdated"],
            name=row["override"] or name,
            brand=row["af_brand"] or "",
            image=row["af_image"] or "",
            nutrients={k: _known(row[k]) for k in NUTRIENT_COLUMNS},
        )

    def entries(self, day: date) -> list[Entry]:
        rows = self._con.execute(
            _ENTRY_SQL + " WHERE fle.Date = ? AND COALESCE(fle.Deleted, 0) = 0"
            " ORDER BY fle.MealType, fle.EntryOrder, fle.Created",
            (day_number(day),),
        )
        return [self._entry(r) for r in rows]

    def entry(self, uid: bytes) -> Entry | None:
        row = self._con.execute(
            _ENTRY_SQL + " WHERE fle.UniqueId = ? AND COALESCE(fle.Deleted, 0) = 0", (uid,)
        ).fetchone()
        return None if row is None else self._entry(row)

    def next_order(self, day: date, meal: int) -> int:
        row = self._con.execute(
            "SELECT MAX(EntryOrder) FROM FoodLogEntries"
            " WHERE Date = ? AND MealType = ? AND COALESCE(Deleted, 0) = 0",
            (day_number(day), meal),
        ).fetchone()
        return 0 if row is None or row[0] is None else int(row[0]) + 1

    def day_totals(self, day: date) -> DayTotals | None:
        """The day's banner row, or a template from the latest one."""
        n = day_number(day)
        row = self._con.execute("SELECT * FROM DailyLogEntries WHERE Date = ?", (n,)).fetchone()
        template = row or self._con.execute(
            "SELECT * FROM DailyLogEntries WHERE Date <= ? ORDER BY Date DESC LIMIT 1", (n,)
        ).fetchone() or self._con.execute(
            "SELECT * FROM DailyLogEntries ORDER BY Date LIMIT 1"
        ).fetchone()
        if template is None:
            return None
        return DayTotals(
            day_num=n,
            weight=float(template["CurrentWeight"] or 0),
            eer=float(template["CurrentEER"] or 0),
            activity_level=int(template["CurrentActivityLevel"] or 1),
            budget=float(template["BudgetCalories"] or 0),
            food=float(row["FoodCalories"] or 0) if row else 0.0,
            exercise=float(row["ExerciseCalories"] or 0) if row else 0.0,
            exists=row is not None,
        )

    def weights(self, start: date, end: date) -> list[dict[str, Any]]:
        rows = self._con.execute(
            "SELECT Date, Weight, LastUpdated FROM RecordedWeights"
            " WHERE Date BETWEEN ? AND ? AND COALESCE(Deleted, 0) = 0 AND Weight > 0"
            " ORDER BY Date",
            (day_number(start), day_number(end)),
        )
        return [
            {
                "date": day_date(int(r["Date"])).isoformat(),
                "weight": round(float(r["Weight"]), 2),
                "recorded_at": _iso_ms(r["LastUpdated"]),
            }
            for r in rows
        ]

    def library_food(self, uid: bytes) -> Food | None:
        """A food from the account's own library, by its id."""
        row = self._con.execute("SELECT * FROM ActiveFoods WHERE UniqueId = ?", (uid,)).fetchone()
        if row is None:
            return None
        last_base = float(row["LastServingBaseUnits"] or 0)
        if last_base <= 0:
            last_base = 1.0
        nutrients = {
            k: (None if (v := _known(row[f"LastServing{c}"])) is None else v / last_base)
            for k, c in NUTRIENT_COLUMNS.items()
        }
        servings: list[Serving] = []
        quantity = float(row["LastServingQuantity"] or 0)
        measure_id = int(row["MeasureId"] or 31)
        if quantity > 0:
            servings.append(Serving(measure_id, quantity / last_base))
        for s in self._con.execute(
            "SELECT MeasureId, Quantity, BaseMultiplier FROM ActiveFoodServings"
            " WHERE FoodUniqueId = ? AND COALESCE(Deleted, 0) = 0",
            (uid,),
        ):
            multiplier = float(s["BaseMultiplier"] or 0)
            amount = float(s["Quantity"] or 0)
            if multiplier > 0 and amount > 0 and int(s["MeasureId"]) != measure_id:
                servings.append(Serving(int(s["MeasureId"]), amount / multiplier))
        return Food(
            food_id=uid.hex(),
            name=row["Name"] or "",
            brand=row["ProductName"] or "",
            category=row["Image"] or "",
            nutrients=nutrients,
            servings=tuple(servings),
            source="library",
            total_usages=int(row["TotalUsages"] or 0),
        )
