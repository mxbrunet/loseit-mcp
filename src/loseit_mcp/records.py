"""Write transactions for the sync gateway.

A write is a ``LoseItGatewayTransactionBundleRequest``: a list of
transactions, each carrying the records it changes, plus a sync token and the
account's numeric id. Changing a record means re-sending it whole under the
same unique id; deleting one sets its ``deleted`` flag (a tombstone).

Field layouts below follow what the iOS app sends, captured from the
account's own sync traffic. Two details differ from the published notes this
started from, and both matter for how an entry reads back in the app:

- ``FoodServingSize`` field 2 is the number of *base servings* and field 3
  the amount in the entry's own measure (33 g of a 100 g-based food is
  ``2=0.33, 3=33``), not the same number twice.
- ``FoodIdentifier`` field 5 carries the brand (the app's ``ProductName``);
  fields 6 and 7 carry the category, which picks the app's food icon.
  Field 4 is the app's ``ProductType`` and must be 0: a catalog food's
  curation level there gets the bundle an HTTP 500.

Unknown nutrients are -1 in the fixed fields and left out of the nutrient
map entirely: the server refuses a -1 inside the map.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date

from . import clock, wire
from .foods import MEASURES, NUTRIENTS, Food, Portion, measure_label
from .snapshot import DayTotals, Entry, day_number
from .wire import Msg

UNSET = -1

# Lose It records the "last used" day of a library food in hours, counted
# from 2001-01-01 — day 9461 is stored as 227040.
_LAST_USED_ORIGIN = 1

# Transaction field numbers.
_TX_ACTIVE_FOODS = 2
_TX_WEIGHTS = 6
_TX_FOOD_LOG = 7
_TX_DAILY = 12
_TX_KIND = 16


def now_ms() -> int:
    """Now on Lose It's clock (see :mod:`.clock`), not this host's."""
    return clock.now_ms()


def _txn_id() -> int:
    return int.from_bytes(os.urandom(4), "big") & 0x7FFFFFFF


def _num(value: float) -> str:
    return f"{round(value, 3):g}"


@dataclass(frozen=True)
class Identity:
    """What ``FoodIdentifier`` carries about a food."""

    uid: bytes
    name: str
    brand: str = ""
    category: str = ""

    @classmethod
    def of(cls, food: Food) -> Identity:
        return cls(food.uid, food.name, food.brand, food.category or "Food")

    @classmethod
    def of_entry(cls, entry: Entry) -> Identity:
        return cls(entry.food_uid, entry.name, entry.brand, entry.image or "Food")


def food_identifier(ident: Identity) -> Msg:
    return (
        Msg()
        .int(1, UNSET)
        .str(2, ident.name)
        .int(3, UNSET)
        # The app's ProductType, 0 on every record it writes. Not the catalog
        # food's curation level: sending that (10 for many catalog foods) makes
        # the gateway fail the whole bundle with HTTP 500.
        .int(4, 0)
        .str(5, ident.brand)
        .str(6, ident.category or "Food")
        .str(7, ident.category or "Food")
        .raw(8, ident.uid)
    )


def food_serving(
    *,
    measure_id: int,
    quantity: float,
    base_units: float,
    totals: dict[str, float | None],
    measure_name: str = "",
    measure_plural: str = "",
    in_library: bool = False,
) -> Msg:
    """A serving with its nutrient totals.

    The app sets the size's field 5 on a library record and clears it on a
    diary entry; its meaning is not known, so it is mirrored.
    """
    measure = MEASURES.get(measure_id)
    singular = measure_name or (measure.singular if measure else "Serving")
    plural = measure_plural or (measure.plural if measure else "Servings")
    unit = singular if quantity == 1 else plural
    size = (
        Msg()
        .str(1, f"{_num(quantity)} {unit}")
        .double(2, base_units)
        .double(3, quantity)
        .msg(4, Msg().int(1, measure_id).str(2, singular).str(3, plural))
        .bool(5, in_library)
    )
    nutrients = Msg().double(1, base_units)
    for label, (field, _) in NUTRIENTS.items():
        value = totals.get(label)
        nutrients.double(field, UNSET if value is None else value)
    for label, (_, key) in NUTRIENTS.items():
        value = totals.get(label)
        if value is not None:
            nutrients.msg(13, Msg().str(1, key).double(2, value))
    return Msg().msg(1, size).msg(2, nutrients)


def food_log_entry(
    *,
    uid: bytes,
    day: date,
    meal: int,
    order: int,
    ident: Identity,
    serving: Msg,
    created_ms: int | None = None,
    deleted: bool = False,
) -> Msg:
    now = now_ms()
    context = (
        Msg()
        .int(1, UNSET)
        .int(2, day_number(day))
        .int(3, meal)
        .int(4, order)
        .raw(5, uid)
        .bool(6, deleted)
        .bool(7, False)
        .int(8, now)
        .bool(9, False)
        .int(12, created_ms or now)
    )
    return Msg().msg(2, context).msg(3, food_identifier(ident)).msg(4, serving)


def active_food(*, ident: Identity, serving: Msg, day: date, total_usages: int) -> Msg:
    """The account's library record for a food, refreshed with each log."""
    last_used = (day_number(day) - _LAST_USED_ORIGIN) * 24
    return (
        Msg()
        .int(1, UNSET)
        .msg(2, food_identifier(ident))
        .msg(3, serving)
        .bool(4, True)
        .int(5, last_used)
        .int(6, max(1, total_usages))
        .bool(7, True)
        .bool(8, False)
        .int(9, now_ms())
    )


def daily_totals(totals: DayTotals, food_calories: float) -> Msg:
    """The day's banner record with a new food-calorie total."""
    activity = (
        Msg().double(1, totals.weight).double(2, totals.eer).int(3, totals.activity_level)
    )
    return (
        Msg()
        .int(1, totals.day_num)
        .msg(2, Msg().double(1, totals.budget).msg(2, activity))
        .double(3, max(0.0, food_calories))
        .double(4, totals.exercise)
        .int(5, now_ms())
    )


def recorded_weight(day: date, weight: float, *, deleted: bool = False) -> Msg:
    return Msg().int(1, day_number(day)).double(2, weight).int(4, now_ms()).bool(5, deleted)


def transaction(field_records: list[tuple[int, Msg]]) -> tuple[int, Msg]:
    tid = _txn_id()
    tx = Msg().int(1, tid)
    for field, record in sorted(field_records, key=lambda fr: fr[0]):
        tx.msg(field, record)
    tx.int(_TX_KIND, 2)
    return tid, tx


def bundle(transactions: list[Msg], user_id: int) -> bytes:
    req = Msg()
    for tx in transactions:
        req.msg(1, tx)
    # The app sends wall-clock milliseconds as the sync token. A token older
    # than the account's latest change gets every transaction refused, so it
    # must be on the server's clock: see :mod:`.clock`.
    req.int(2, now_ms() - 1000).int(4, user_id)
    return bytes(req)


@dataclass(frozen=True)
class Plan:
    """A write ready to send: the bundle and the transaction ids to expect back."""

    body: bytes
    txn_ids: tuple[int, ...]


def _plan(txns: list[tuple[int, Msg]], user_id: int) -> Plan:
    return Plan(bundle([t for _, t in txns], user_id), tuple(i for i, _ in txns))


def _banner(totals: DayTotals | None, delta: float) -> list[tuple[int, Msg]]:
    if totals is None or not delta:
        return []
    return [transaction([(_TX_DAILY, daily_totals(totals, totals.food + delta))])]


def plan_log(
    *,
    user_id: int,
    entry_uid: bytes,
    day: date,
    meal: int,
    order: int,
    food: Food,
    portion: Portion,
    totals: dict[str, float | None],
    day_totals: DayTotals | None,
) -> Plan:
    ident = Identity.of(food)

    def serving(in_library: bool) -> Msg:
        return food_serving(
            measure_id=portion.measure_id,
            quantity=portion.quantity,
            base_units=portion.base_units,
            totals=totals,
            in_library=in_library,
        )

    entry = food_log_entry(
        uid=entry_uid, day=day, meal=meal, order=order, ident=ident, serving=serving(False)
    )
    library = active_food(
        ident=ident, serving=serving(True), day=day, total_usages=food.total_usages + 1
    )
    txns = [transaction([(_TX_ACTIVE_FOODS, library), (_TX_FOOD_LOG, entry)])]
    txns += _banner(day_totals, totals.get("calories") or 0.0)
    return _plan(txns, user_id)


def plan_delete(*, user_id: int, entry: Entry, day_totals: DayTotals | None) -> Plan:
    serving = food_serving(
        measure_id=entry.measure_id,
        quantity=entry.quantity,
        base_units=entry.base_units,
        totals=entry.nutrients,
        measure_name=entry.measure_name,
        measure_plural=entry.measure_plural,
    )
    tombstone = food_log_entry(
        uid=entry.uid,
        day=entry.day,
        meal=entry.meal,
        order=entry.order,
        ident=Identity.of_entry(entry),
        serving=serving,
        created_ms=entry.created,
        deleted=True,
    )
    txns = [transaction([(_TX_FOOD_LOG, tombstone)])]
    txns += _banner(day_totals, -(entry.nutrients.get("calories") or 0.0))
    return _plan(txns, user_id)


def plan_weight(*, user_id: int, day: date, weight: float) -> Plan:
    return _plan([transaction([(_TX_WEIGHTS, recorded_weight(day, weight))])], user_id)


def pull(user_id: int, since_ms: int) -> bytes:
    """A read-only bundle: "send me what changed since ``since_ms``".

    Used as a cheap authenticated probe. The gateway answers with the records
    changed in that window, which for a recent ``since_ms`` is a few hundred
    bytes, against several megabytes for a snapshot.
    """
    return bytes(Msg().int(2, since_ms).int(4, user_id))


def acknowledged(response: bytes) -> set[int]:
    """Transaction ids the server confirmed applying."""
    try:
        top = wire.parse(response)
    except wire.WireError:
        return set()
    return {int(v) for v in top.get(1, []) if isinstance(v, int)}


def server_time(response: bytes) -> int | None:
    """The gateway's clock when it answered (reply field 5), in milliseconds."""
    try:
        value = wire.first(wire.parse(response), 5)
    except wire.WireError:
        return None
    return value if isinstance(value, int) and value > 0 else None


def pushed_changes(response: bytes) -> bool:
    """Whether the reply carries records changed after our sync token (field 3).

    The gateway sends those instead of applying a write whose token is behind
    its clock, so in a write reply this means "refused: you are out of date".
    """
    try:
        return bool(wire.parse(response).get(3))
    except wire.WireError:
        return False


def _printable(raw: bytes, limit: int = 160) -> str:
    text = raw[:limit].decode("utf-8", "replace")
    return "".join(ch if ch.isprintable() else "." for ch in text)


def describe_reply(response: bytes) -> str:
    """A short, secret-free summary of a bundle reply, for error messages.

    The gateway gives no reason when it declines a transaction, so when one
    goes unacknowledged the reply's shape is the only evidence there is.
    """
    if not response:
        return "empty reply"
    try:
        top = wire.parse(response)
    except wire.WireError:
        return f"{len(response)} bytes, not protobuf: {_printable(response)!r}"
    parts = []
    for field in sorted(top):
        values = top[field]
        shown = [
            v if isinstance(v, (int, float)) else _printable(v, 80)
            for v in values[:3]
        ]
        more = f" +{len(values) - 3}" if len(values) > 3 else ""
        parts.append(f"{field}={shown}{more}")
    return f"{len(response)} bytes, fields " + " ".join(parts)


__all__ = [
    "Identity",
    "Plan",
    "acknowledged",
    "describe_reply",
    "measure_label",
    "plan_delete",
    "plan_log",
    "plan_weight",
    "pushed_changes",
    "server_time",
]
