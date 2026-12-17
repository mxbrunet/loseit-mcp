"""Foods, measures and portions.

A food here is whatever can be logged: a hit from the public catalog, or a
food from the account's own library (anything it has logged before, including
foods made by ``log_custom_food``). Both reduce to the same model: nutrition
for one *base serving*, plus the servings the food can be measured in, each
expressed as an amount of some measure per base serving.

That base serving is what Lose It calls "base units" on a diary entry. Logging
33 g of a peanut butter whose base serving is 100 g records ``quantity=33``
in grams and ``base_units=0.33``, with nutrient totals scaled by 0.33 — the
layout the iOS app itself sends.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from . import wire

# Our nutrient label -> (FoodNutrients field number, catalog/map key).
NUTRIENTS: dict[str, tuple[int, str]] = {
    "calories": (2, "energy"),
    "total_fat_g": (3, "fat"),
    "saturated_fat_g": (4, "saturated_fat"),
    "cholesterol_mg": (5, "cholesterol"),
    "sodium_mg": (6, "sodium"),
    "carb_g": (7, "carbohydrate"),
    "fiber_g": (8, "fiber"),
    "sugar_g": (9, "sugar"),
    "protein_g": (10, "protein"),
}
_LABEL_FOR_KEY = {key: label for label, (_, key) in NUTRIENTS.items()}

# Snapshot column for each label, in FoodLogEntries and (prefixed with
# "LastServing") in ActiveFoods.
NUTRIENT_COLUMNS: dict[str, str] = {
    "calories": "Calories",
    "total_fat_g": "Fat",
    "saturated_fat_g": "SaturatedFat",
    "cholesterol_mg": "Cholesterol",
    "sodium_mg": "Sodium",
    "carb_g": "Carbohydrates",
    "fiber_g": "Fiber",
    "sugar_g": "Sugars",
    "protein_g": "Protein",
}

MASS, VOLUME, COUNT = "mass", "volume", "count"


@dataclass(frozen=True)
class Measure:
    singular: str
    plural: str
    kind: str = COUNT
    # Grams (mass) or millilitres (volume) in one of this measure.
    factor: float = 0.0


# The app's FoodMeasureType enum. Ids are what goes on the wire.
MEASURES: dict[int, Measure] = {
    1: Measure("Teaspoon", "Teaspoons", VOLUME, 4.92892159375),
    2: Measure("Tablespoon", "Tablespoons", VOLUME, 14.78676478125),
    3: Measure("Cup", "Cups", VOLUME, 236.5882365),
    4: Measure("Piece", "Pieces"),
    5: Measure("Each", "Each"),
    6: Measure("Ounce", "Ounces", MASS, 28.349523125),
    7: Measure("Pound", "Pounds", MASS, 453.59237),
    8: Measure("Gram", "Grams", MASS, 1.0),
    9: Measure("Kilogram", "Kilograms", MASS, 1000.0),
    10: Measure("Fluid Ounce", "Fluid Ounces", VOLUME, 29.5735295625),
    11: Measure("Milliliter", "Milliliters", VOLUME, 1.0),
    12: Measure("Liter", "Liters", VOLUME, 1000.0),
    13: Measure("Gallon", "Gallons", VOLUME, 3785.411784),
    14: Measure("Pint", "Pints", VOLUME, 473.176473),
    15: Measure("Quart", "Quarts", VOLUME, 946.352946),
    16: Measure("Milligram", "Milligrams", MASS, 0.001),
    17: Measure("Microgram", "Micrograms", MASS, 0.000001),
    18: Measure("Intake", "Intakes"),
    20: Measure("Bottle", "Bottles"),
    21: Measure("Box", "Boxes"),
    22: Measure("Can", "Cans"),
    24: Measure("Cube", "Cubes"),
    25: Measure("Jar", "Jars"),
    26: Measure("Stick", "Sticks"),
    27: Measure("Tablet", "Tablets"),
    30: Measure("Slice", "Slices"),
    31: Measure("Serving", "Servings"),
    36: Measure("Individual Package", "Individual Packages"),
    37: Measure("Scoop", "Scoops"),
    38: Measure("Metric Cup", "Metric Cups", VOLUME, 250.0),
    40: Measure("Imperial Fluid Ounce", "Imperial Fluid Ounces", VOLUME, 28.4130625),
    44: Measure("Tablespoon (AUS)", "Tablespoons (AUS)", VOLUME, 20.0),
    45: Measure("Dessert Spoon", "Dessert Spoons", VOLUME, 10.0),
    46: Measure("Pot", "Pots"),
    47: Measure("Punnet", "Punnets"),
    640: Measure("Container", "Containers"),
    650: Measure("Package", "Packages"),
    660: Measure("Pouch", "Pouches"),
}
SERVING = 31
OUNCE = 6
FLUID_OUNCE = 10

_UNIT_ALIASES: dict[str, int] = {
    "g": 8, "gram": 8, "grams": 8, "gr": 8,
    "kg": 9, "kilo": 9, "kilos": 9,
    "mg": 16, "mcg": 17, "ug": 17, "µg": 17,
    "lb": 7, "lbs": 7,
    "ml": 11, "millilitre": 11, "millilitres": 11,
    "l": 12, "litre": 12, "litres": 12,
    "tsp": 1, "tbsp": 2, "tbs": 2, "tbl": 2,
    "c": 3,
    "fl_oz": 10, "floz": 10, "fl oz": 10, "fl. oz": 10, "fl.oz": 10, "fluid ounce": 10,
    "fluid ounces": 10,
    "pt": 14, "qt": 15, "gal": 13,
    "ea": 5, "pc": 4, "pcs": 4,
}
for _mid, _m in MEASURES.items():
    _UNIT_ALIASES.setdefault(_m.singular.lower(), _mid)
    _UNIT_ALIASES.setdefault(_m.plural.lower(), _mid)
_OUNCE_ALIASES = frozenset({"oz", "ounce", "ounces"})


def measure_label(measure_id: int, quantity: float = 1.0) -> str:
    m = MEASURES.get(measure_id)
    if m is None:
        return f"unit {measure_id}"
    return m.singular if math.isclose(quantity, 1.0) else m.plural


@dataclass(frozen=True)
class Serving:
    """``amount`` of ``measure_id`` makes one base serving."""

    measure_id: int
    amount: float

    def label(self) -> str:
        return f"{_num(self.amount)} {measure_label(self.measure_id, self.amount)}"


@dataclass(frozen=True)
class Food:
    food_id: str
    name: str
    brand: str = ""
    category: str = ""
    # Per base serving. None means unknown, which is not the same as zero.
    nutrients: dict[str, float | None] = field(default_factory=dict)
    servings: tuple[Serving, ...] = ()
    curation: int = 0
    source: str = "catalog"
    # Uses so far, for the library record; only known for library foods.
    total_usages: int = 0

    @property
    def uid(self) -> bytes:
        return bytes.fromhex(self.food_id)

    @property
    def primary(self) -> Serving:
        return self.servings[0] if self.servings else Serving(SERVING, 1.0)

    def per_serving(self, kind: str) -> float | None:
        """Grams or millilitres in one base serving, when any serving says."""
        for s in self.servings:
            m = MEASURES.get(s.measure_id)
            if m is not None and m.kind == kind and s.amount > 0:
                return s.amount * m.factor
        return None


def _num(value: float) -> str:
    return f"{round(value, 3):g}"


def _round(value: float | None, places: int = 2) -> float | None:
    return None if value is None else round(value, places)


# ── Catalog decoding ────────────────────────────────────────────────────


def decode_catalog_food(raw: bytes) -> Food | None:
    """A ``com.fitnow.foundation.food.v1.Food`` message, or None if unusable."""
    m = wire.parse(raw)
    uid = wire.first(m, 1)
    if not isinstance(uid, bytes) or len(uid) != 16:
        return None

    values: dict[str, float] = {}
    for entry_raw in wire.sub(m, 6).get(1, []):
        entry = wire.parse(entry_raw)
        key = wire.text(entry, 1)
        value = wire.first(entry, 2)
        if key and isinstance(value, float) and math.isfinite(value):
            values[key] = value

    servings: list[Serving] = []
    for s_raw in m.get(7, []):
        s = wire.parse(s_raw)
        mid, amount = wire.first(s, 1, 0), wire.first(s, 2, 0.0)
        if mid in MEASURES and isinstance(amount, float) and amount > 0:
            servings.append(Serving(int(mid), amount))
    # The nutrient map carries the serving's weight under "weight"; keep it as
    # a gram serving when no listed serving is by weight, so grams still work.
    weight = values.get("weight")
    if weight and weight > 0 and not any(MEASURES[s.measure_id].kind == MASS for s in servings):
        servings.append(Serving(8, weight))

    nutrients: dict[str, float | None] = {}
    for key, value in values.items():
        label = _LABEL_FOR_KEY.get(key)
        if label is not None and value >= 0:
            nutrients[label] = value

    return Food(
        food_id=uid.hex(),
        name=wire.text(m, 2).strip(),
        brand=wire.text(m, 3).strip(),
        category=wire.text(m, 4).strip(),
        nutrients=nutrients,
        servings=tuple(servings),
        curation=int(wire.first(m, 8, 0) or 0),
    )


def decode_search_response(raw: bytes) -> list[Food]:
    foods = (decode_catalog_food(f) for f in wire.parse(raw).get(1, []))
    return [f for f in foods if f is not None and f.name]


# ── Presentation ────────────────────────────────────────────────────────


def describe(food: Food) -> dict[str, Any]:
    """The shape ``describe_food`` returns, and search hits are built from."""
    primary = food.primary
    return {
        "food_id": food.food_id,
        "name": food.name,
        "brand": food.brand,
        "category": food.category,
        "source": food.source,
        "primary_serving": {
            "ordinal": primary.measure_id,
            "unit": measure_label(primary.measure_id, primary.amount),
            "canonical_per_serving": 1.0,
            "native_qty_per_serving": _round(primary.amount, 3),
        },
        "servings": [s.label() for s in food.servings] or ["1 Serving"],
        "cross_class_conversion": {
            "per_serving_g": _round(food.per_serving(MASS)),
            "per_serving_ml": _round(food.per_serving(VOLUME)),
        },
        "nutrients_per_serving": {k: _round(v) for k, v in food.nutrients.items() if v is not None},
    }


def search_hit(food: Food) -> dict[str, Any]:
    detail = describe(food)
    return {
        "food_id": food.food_id,
        "name": food.name,
        "brand": food.brand,
        "category": food.category,
        "nutrition_available": True,
        "primary_serving": detail["primary_serving"],
        "nutrients_per_serving": detail["nutrients_per_serving"],
    }


# ── Portions ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Portion:
    """What a diary entry records: an amount in a measure, and the scale."""

    measure_id: int
    quantity: float
    base_units: float
    note: str | None = None

    @property
    def unit(self) -> str:
        return measure_label(self.measure_id, self.quantity)


def resolve_unit(unit: str) -> int | None:
    key = " ".join(unit.strip().lower().replace("_", " ").split()).rstrip(".")
    if key in _UNIT_ALIASES:
        return _UNIT_ALIASES[key]
    key = key.replace(" ", "_")
    return _UNIT_ALIASES.get(key)


def portion_for(
    food: Food,
    *,
    servings: float | None = None,
    amount: float | None = None,
    unit: str | None = None,
) -> Portion:
    """Turn a requested portion into what the diary records.

    Weights convert to any weight and volumes to any volume. Crossing between
    them, or using a count unit ("slice", "container"), needs the food itself
    to list a serving in that class or unit — otherwise the conversion would
    be a guess, so it is refused with the units that would work.
    """
    if amount is None or unit is None:
        multiplier = 1.0 if servings is None else float(servings)
        if multiplier <= 0:
            raise ValueError("servings must be greater than zero.")
        p = food.primary
        return Portion(p.measure_id, p.amount * multiplier, multiplier)

    if amount <= 0:
        raise ValueError("serving_amount must be greater than zero.")

    note = None
    lowered = unit.strip().lower()
    if lowered in _OUNCE_ALIASES:
        # A bare "oz" is a weight ounce or a fluid ounce. Resolve it against
        # the food: by weight if it has a weight, else by volume if it has one.
        if food.per_serving(MASS) is None and food.per_serving(VOLUME) is not None:
            measure_id = FLUID_OUNCE
            note = "fluid ounces (this food is measured by volume)"
        else:
            measure_id = OUNCE
            note = f"weight ounces ({MEASURES[OUNCE].factor:g} g each)"
    else:
        resolved = resolve_unit(unit)
        if resolved is None:
            raise ValueError(f"Unknown unit {unit!r}. {_units_hint(food)}")
        measure_id = resolved

    measure = MEASURES[measure_id]
    if measure.kind in (MASS, VOLUME):
        per = food.per_serving(measure.kind)
        if per is None:
            raise ValueError(
                f"{food.name!r} has no serving by {'weight' if measure.kind == MASS else 'volume'}, "
                f"so {unit!r} cannot be converted. {_units_hint(food)}"
            )
        base_units = amount * measure.factor / per
    else:
        match = next((s for s in food.servings if s.measure_id == measure_id), None)
        if match is not None:
            base_units = amount / match.amount
        elif measure_id == SERVING:
            base_units = amount
        else:
            raise ValueError(f"{food.name!r} is not measured in {unit!r}. {_units_hint(food)}")
    return Portion(measure_id, amount, base_units, note)


def _units_hint(food: Food) -> str:
    options: list[str] = []
    if food.per_serving(MASS) is not None:
        options.append("any weight (g, oz, lb)")
    if food.per_serving(VOLUME) is not None:
        options.append("any volume (mL, cup, tbsp, fl_oz)")
    for s in food.servings:
        m = MEASURES.get(s.measure_id)
        if m is not None and m.kind == COUNT:
            options.append(m.singular.lower())
    options.append("or `servings` as a multiplier of " + food.primary.label())
    return "Usable: " + ", ".join(dict.fromkeys(options)) + "."


def scaled(nutrients: dict[str, float | None], base_units: float) -> dict[str, float | None]:
    return {k: (None if v is None else v * base_units) for k, v in nutrients.items()}
