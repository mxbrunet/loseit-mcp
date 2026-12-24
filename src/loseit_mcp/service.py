"""The domain layer: every Lose It! operation, over the mobile sync API.

:class:`LoseItService` owns a resolved :class:`~loseit_mcp.auth.Session` and a
:class:`~loseit_mcp.gateway.Gateway`, transparently re-authenticating when the
token expires. Every method returns plain JSON-serializable data so the MCP
and CLI layers can hand results straight to a client.

Reads of the diary come from the account snapshot (:mod:`.snapshot`), writes
go out as transaction bundles (:mod:`.records`), and food search goes to the
public catalog (:mod:`.foods`). See :mod:`.gateway` for how those were found.
"""

from __future__ import annotations

import hashlib
import logging
import random
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Self, TypeVar

import httpx

from . import clock, records
from .auth import Session, resolve_session
from .config import Settings
from .foods import (
    NUTRIENTS,
    SERVING,
    Food,
    Portion,
    Serving,
    decode_catalog_food,
    decode_search_response,
    describe,
    portion_for,
    scaled,
    search_hit,
)
from .gateway import Gateway, LoseItAuthError, LoseItError, device_id_for
from .observability import current_request_id
from .snapshot import MEALS, Snapshot

_T = TypeVar("_T")

logger = logging.getLogger(__name__)

# Cap on how much of an upstream error reaches the log.
_BRIEF_CHARS = 160


def _brief(exc: Exception) -> str:
    """A short, log-safe description of an exception."""
    return f"{type(exc).__name__}: {str(exc)[:_BRIEF_CHARS]}"


def _is_auth_failure(exc: Exception) -> bool:
    """True if ``exc`` means the token is no longer good."""
    return isinstance(exc, LoseItAuthError)


# Gateway statuses that mean "their side hiccupped", worth one more try on a
# read. 429 is deliberately absent: retrying into a rate limit extends it.
_TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})

# One budget covering *both* the auth retry and transient retries. Kept
# together on purpose: nesting one loop inside the other multiplies them, and
# an earlier arrangement could reach four real password logins from a single
# read — a plausible route to tripping Lose It's own account protection.
_READ_ATTEMPTS = 3
_TRANSIENT_BACKOFF = 0.3


def _is_transient_upstream(exc: Exception) -> bool:
    """True if ``exc`` is a hiccup that a retry is likely to clear."""
    if isinstance(exc, httpx.TransportError):
        return True
    return (
        isinstance(exc, LoseItError)
        and not _is_auth_failure(exc)
        and exc.status in _TRANSIENT_STATUSES
    )


# The widest weight-history range a single call may request. Reads come from
# one snapshot now, so this no longer bounds upstream fan-out; it is kept so a
# caller asking for "everything" still gets a deliberate answer.
MAX_HISTORY_SPAN_DAYS = 3660


def _parse_date(value: str | date | None, hours_from_gmt: int | None = None) -> date | None:
    """Accept ``None``, a ``date``, ``'today'``/``'yesterday'``, or ISO ``YYYY-MM-DD``.

    Relative names resolve against the *account's* timezone rather than the
    host's. A server in UTC would otherwise roll over to "tomorrow" while the
    user is still having dinner, silently logging food to the wrong day.
    """
    if value is None or isinstance(value, date):
        return value
    text = value.strip().lower()
    if not text or text == "today":
        return account_today(hours_from_gmt)
    if text == "yesterday":
        return account_today(hours_from_gmt) - timedelta(days=1)
    try:
        # A calendar date carries no time or zone of its own.
        return datetime.strptime(text, "%Y-%m-%d").date()  # noqa: DTZ007
    except ValueError as exc:
        raise ValueError(
            f"Invalid date {value!r}; use YYYY-MM-DD, 'today', or 'yesterday'."
        ) from exc


def account_today(hours_from_gmt: int | None) -> date:
    """Today's date in the account's timezone."""
    if hours_from_gmt is None:
        return date.today()  # noqa: DTZ011
    return datetime.now(tz=timezone(timedelta(hours=hours_from_gmt))).date()


_MEAL_ALIASES = {
    "breakfast": 0,
    "lunch": 1,
    "dinner": 2,
    "supper": 2,
    "snack": 3,
    "snacks": 3,
}


def parse_meal(meal: str) -> int:
    key = (meal or "").strip().lower()
    if key not in _MEAL_ALIASES:
        raise ValueError(f"Unknown meal {meal!r}; use breakfast, lunch, dinner, or snacks.")
    return _MEAL_ALIASES[key]


_FOOD_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _food_uid(food_id: str) -> bytes:
    text = (food_id or "").strip().replace("-", "")
    if not _FOOD_ID_RE.match(text):
        raise ValueError(
            f"Invalid food_id {food_id!r}: expected the 32-character hex id from search_food."
        )
    return bytes.fromhex(text)


def _entry_uid(entry_id: str) -> bytes:
    text = (entry_id or "").strip()
    if not _FOOD_ID_RE.match(text):
        raise ValueError(
            f"Invalid entry_id {entry_id!r}: expected the 32-character hex id from get_diary."
        )
    return bytes.fromhex(text)


# ── Process-wide caches ─────────────────────────────────────────────────


class _FoodCache:
    """Catalog foods seen in search results, by id.

    The catalog has no lookup by id — only search — so ``log_food`` and
    ``describe_food`` find a catalog food by remembering it from the search
    that produced its id. Only public catalog data is held here, never a
    food from someone's own library, so sharing it across tenants is safe.
    """

    def __init__(self, max_entries: int = 5000) -> None:
        self._max = max_entries
        self._foods: OrderedDict[str, Food] = OrderedDict()
        self._lock = threading.Lock()

    def put(self, food: Food) -> None:
        with self._lock:
            self._foods[food.food_id] = food
            self._foods.move_to_end(food.food_id)
            while len(self._foods) > self._max:
                self._foods.popitem(last=False)

    def get(self, food_id: str) -> Food | None:
        with self._lock:
            food = self._foods.get(food_id)
            if food is not None:
                self._foods.move_to_end(food_id)
            return food

    def clear(self) -> None:
        with self._lock:
            self._foods.clear()


class _SnapshotCache:
    """Recently downloaded account snapshots, briefly.

    A snapshot is a few megabytes and takes seconds to build, and the common
    flows read twice in quick succession — ``get_diary`` then
    ``delete_entry``, or a log followed by a check. A short-lived cache makes
    those one download.

    Keyed by a hash of the bearer token, not the user id: the id comes from
    an unverified JWT claim, so keying on it would let a forged token read
    another account's cached diary without Lose It ever being asked. Holding
    the exact token is proof enough, because that token is what fetched it.
    Any write through this process invalidates the account's entry.
    """

    def __init__(self, ttl: float = 30.0, max_entries: int = 4) -> None:
        self._ttl = ttl
        self._max = max_entries
        self._items: OrderedDict[str, tuple[float, int, bytes]] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def get(self, token: str) -> bytes | None:
        with self._lock:
            item = self._items.get(self.key(token))
            if item is None or time.monotonic() - item[0] > self._ttl:
                return None
            return item[2]

    def put(self, token: str, user_id: int, raw: bytes) -> None:
        with self._lock:
            k = self.key(token)
            self._items[k] = (time.monotonic(), user_id, raw)
            self._items.move_to_end(k)
            while len(self._items) > self._max:
                self._items.popitem(last=False)

    def invalidate(self, user_id: int) -> None:
        """Drop every snapshot of an account, whichever token fetched it."""
        with self._lock:
            for k in [k for k, (_, uid, _) in self._items.items() if uid == user_id]:
                del self._items[k]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


FOOD_CACHE = _FoodCache()
SNAPSHOT_CACHE = _SnapshotCache()


class LoseItService:
    """A logged-in Lose It! client with auto-refreshing credentials.

    Instances are safe to share across threads: lifecycle transitions (first
    login, re-authentication, shutdown) are serialized by a lock, and a client
    superseded by re-authentication is closed only once no request is still
    using it — so a re-auth triggered by one caller cannot close a client
    another caller is mid-request on.
    """

    def __init__(self, settings: Settings):
        self._settings = settings
        self._session: Session | None = None
        self._client: Gateway | None = None
        self._lock = threading.RLock()
        self._inflight = 0
        self._retired: list[Gateway] = []
        # Bumped on every successful re-login, so concurrent callers that fail
        # against the same dead session don't each mint a replacement.
        self._generation = 0
        # Optional hook so a caller-managed cache can be refreshed when we mint
        # a new session behind its back. Set by the multi-tenant resolver.
        self.on_reauthenticated: Callable[[Session], None] | None = None

    # ── Lifecycle ───────────────────────────────────────────────────────

    @property
    def session(self) -> Session:
        with self._lock:
            if self._session is None:
                self._session = resolve_session(self._settings)
            return self._session

    @property
    def client(self) -> Gateway:
        with self._lock:
            if self._client is None:
                self._client = self._build_client(self.session)
            return self._client

    def _build_client(self, session: Session) -> Gateway:
        try:
            user_id = int(session.user_id)
        except (TypeError, ValueError) as exc:
            raise LoseItAuthError(
                "The session carries no numeric Lose It user id; log in again."
            ) from exc
        return Gateway(
            token=session.token,
            user_id=user_id,
            device_id=device_id_for(session.email or str(user_id)),
            hours_from_gmt=self._settings.hours_from_gmt,
        )

    def _reauthenticate(self, seen_generation: int | None = None) -> None:
        """Force a fresh login and rebuild the gateway client.

        ``seen_generation`` lets a caller say which session it was using when
        it failed. If someone else has already replaced that session, there is
        nothing to do — re-logging in again would just invalidate the session
        the other caller is about to succeed with.
        """
        with self._lock:
            if seen_generation is not None and seen_generation != self._generation:
                return
            if self._client is not None:
                self._retired.append(self._client)
                self._client = None
            self._session = None
            session = resolve_session(self._settings, force_login=True)
            self._session = session
            self._client = self._build_client(session)
            self._generation += 1
            generation = self._generation
            reclaimed = self._reclaim_retired()

        logger.info("re-authenticated, session generation=%d", generation)

        for client in reclaimed:
            client.close()

        if self.on_reauthenticated is not None:
            self.on_reauthenticated(session)

    def _reclaim_retired(self) -> list[Gateway]:
        """Take ownership of retired clients that are safe to close.

        Caller must hold the lock, and must close the returned clients *after*
        releasing it.
        """
        if self._inflight > 0 or not self._retired:
            return []
        retired, self._retired = self._retired, []
        return retired

    @contextmanager
    def _in_flight(self) -> Iterator[None]:
        """Mark a request as active so no client is closed underneath it."""
        with self._lock:
            self._inflight += 1
        try:
            yield
        finally:
            with self._lock:
                self._inflight -= 1
                reclaimed = self._reclaim_retired()
            for client in reclaimed:
                client.close()

    def _retrying(self, fn: Callable[[], _T]) -> _T:
        """Run ``fn``, retrying once after re-authenticating on auth failure.

        Used for writes. An auth failure is safe to retry because the gateway
        refused the request before applying anything; any other failure is
        not retried, since a write that seemed to fail may have landed.
        """
        generation = self._generation
        try:
            with self._in_flight():
                return fn()
        except Exception as exc:
            if not _is_auth_failure(exc):
                raise
            self._reauthenticate(seen_generation=generation)
            with self._in_flight():
                return fn()

    def _reading(self, fn: Callable[[], _T], *, what: str = "read") -> _T:
        """Run a *read* under one attempt budget covering auth and transient faults."""
        generation = self._generation
        last: Exception | None = None
        relogins = 0
        for attempt in range(1, _READ_ATTEMPTS + 1):
            try:
                with self._in_flight():
                    return fn()
            except Exception as exc:
                last = exc
                final = attempt == _READ_ATTEMPTS
                if _is_auth_failure(exc):
                    # One re-login per read: if it didn't fix it, another won't.
                    if final or relogins:
                        raise
                    relogins += 1
                    logger.info("auth expired during %s, re-authenticating", what)
                    self._reauthenticate(seen_generation=generation)
                    generation = self._generation
                    continue
                if not _is_transient_upstream(exc) or final:
                    if _is_transient_upstream(exc):
                        logger.error(
                            "%s failed after %d attempts: %s", what, attempt, _brief(exc)
                        )
                    raise
                delay = _TRANSIENT_BACKOFF * attempt * random.uniform(0.5, 1.5)
                logger.warning(
                    "transient upstream fault on %s (attempt %d/%d): %s",
                    what,
                    attempt,
                    _READ_ATTEMPTS,
                    _brief(exc),
                )
                time.sleep(delay)
        raise last  # pragma: no cover - the loop always returns or raises

    def close(self) -> None:
        """Shut down, releasing every client this service has built."""
        with self._lock:
            pending = self._retired
            self._retired = []
            if self._client is not None:
                pending.append(self._client)
                self._client = None
        for client in pending:
            client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # ── Dates ───────────────────────────────────────────────────────────

    def _parse(self, value: str | date | None) -> date | None:
        return _parse_date(value, self._settings.hours_from_gmt)

    def _day(self, value: str | date | None) -> date:
        return self._parse(value) or account_today(self._settings.hours_from_gmt)

    # ── Snapshot access ─────────────────────────────────────────────────

    def _snapshot(self, *, fresh: bool = False) -> Snapshot:
        """The account database, from the short-lived cache unless ``fresh``.

        Writes always read fresh: a banner total or entry order computed
        from a copy that predates another device's change would overwrite it.
        """

        def fetch() -> bytes:
            client = self.client
            if not fresh:
                cached = SNAPSHOT_CACHE.get(client.token)
                if cached is not None:
                    return cached
            started = time.monotonic()
            raw = client.snapshot()
            SNAPSHOT_CACHE.put(client.token, client.user_id, raw)
            logger.info(
                "snapshot id=%s bytes=%d elapsed_ms=%d",
                current_request_id() or "-",
                len(raw),
                int((time.monotonic() - started) * 1000),
            )
            return raw

        return Snapshot(self._reading(fetch, what="snapshot"))

    def _post_bundle(self, body: bytes) -> bytes:
        """Post a bundle, learning the gateway's clock from the reply."""
        sent = clock.local_ms()
        response = self.client.post_bundle(body)
        server_ms = records.server_time(response)
        if server_ms is not None:
            before = clock.offset_ms()
            offset = clock.observe(server_ms, sent, clock.local_ms())
            if abs(offset - before) >= 2000:
                logger.warning("gateway clock offset now %+d ms (was %+d)", offset, before)
        return response

    def _sync_clock(self) -> None:
        """Measure the gateway's clock before building a write, unless recent.

        A write's sync token must not be behind the gateway's clock, or it is
        silently refused (see :mod:`.clock`). One small pull measures it.
        """
        if clock.is_fresh():
            return

        def probe() -> None:
            client = self.client
            self._post_bundle(records.pull(client.user_id, clock.local_ms() - 60_000))

        try:
            self._reading(probe, what="clock check")
        except LoseItAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - the write itself will report
            logger.warning("could not measure the gateway clock: %s", _brief(exc))

    def _send(self, plan: records.Plan) -> None:
        """Post a write and confirm the server applied every transaction."""

        def send() -> bytes:
            return self._post_bundle(plan.body)

        try:
            response = self._retrying(send)
        finally:
            SNAPSHOT_CACHE.invalidate(self.client.user_id)
        missing = set(plan.txn_ids) - records.acknowledged(response)
        if missing:
            hint = ""
            if records.pushed_changes(response):
                hint = (
                    "The gateway sent back newer changes instead, which it does when "
                    "the write's sync token is behind its clock: either another device "
                    "changed the account at the same moment, or this host's clock "
                    f"is off (measured offset {clock.offset_ms():+d} ms). "
                )
            raise LoseItError(
                "Lose It accepted the request but did not confirm applying it "
                f"({len(missing)} of {len(plan.txn_ids)} transactions unacknowledged). "
                f"{hint}Check the diary before retrying, to avoid a duplicate. "
                f"Gateway reply: {records.describe_reply(response)}."
            )

    # ── Operations ──────────────────────────────────────────────────────

    def whoami(self) -> dict[str, Any]:
        """Identity of the authenticated account."""
        session = self.session
        return {
            "user_id": session.user_id,
            "user_name": session.user_name,
            "email": session.email,
            "hours_from_gmt": self._settings.hours_from_gmt,
        }

    def check_sync(self) -> None:
        """Prove the token and the gateway work, as cheaply as possible."""

        def probe() -> None:
            client = self.client
            self._post_bundle(records.pull(client.user_id, clock.local_ms() - 60_000))

        self._reading(probe, what="check_sync")

    def search_food(
        self,
        query: str,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        """Search the Lose It! food catalog.

        Every hit carries its nutrition and servings — the catalog returns
        them inline, so there is no per-hit enrichment any more. Hits are
        remembered so their ids can be logged or described afterwards.
        """
        query = (query or "").strip()
        if not query:
            raise ValueError("Search query is empty.")
        started = time.monotonic()
        limit = max(1, min(int(limit), 50))
        raw = self._reading(lambda: self.client.search(query, limit=limit), what="search_food")
        foods = decode_search_response(raw)[:limit]
        for food in foods:
            FOOD_CACHE.put(food)
        logger.info(
            "search_food id=%s hits=%d elapsed_ms=%d",
            current_request_id() or "-",
            len(foods),
            int((time.monotonic() - started) * 1000),
        )
        return [search_hit(f) for f in foods]

    def lookup_barcode(self, barcode: str) -> dict[str, Any] | None:
        """The catalog food for a UPC/EAN barcode, or None if unknown."""
        code = re.sub(r"\D", "", barcode or "")
        if not code:
            raise ValueError("Barcode must contain digits.")
        raw = self._reading(lambda: self.client.barcode(code), what="barcode")
        food = decode_catalog_food(raw) if raw else None
        if food is None:
            return None
        FOOD_CACHE.put(food)
        return describe(food)

    def _resolve_food(self, food_id: str, snapshot: Snapshot | None = None) -> Food:
        """A food by id: from recent search results, else the account library.

        The catalog cannot be queried by id, so a catalog food is known only
        if this process has seen it in a search. The library covers anything
        the account has logged before, so "log what I had last week" works
        even after a restart.
        """
        uid = _food_uid(food_id)
        cached = FOOD_CACHE.get(uid.hex())
        library = (snapshot or self._snapshot()).library_food(uid)
        if cached is not None:
            if library is not None:
                # Catalog nutrition, but keep the library's usage count so the
                # app's "frequent foods" stays right.
                return Food(**{**cached.__dict__, "total_usages": library.total_usages})
            return cached
        if library is not None:
            return library
        raise ValueError(
            f"Unknown food_id {food_id!r}. Food ids from search_food are remembered "
            "for a while after the search; run search_food again and use an id "
            "from its results."
        )

    def describe_food(self, food_id: str) -> dict[str, Any]:
        """Full nutrition detail for a food, by its hex id."""
        uid = _food_uid(food_id)
        cached = FOOD_CACHE.get(uid.hex())
        if cached is not None:
            return describe(cached)
        return describe(self._resolve_food(food_id))

    def get_diary(self, when: str | date | None = None) -> dict[str, Any]:
        """All food log entries for a day, with the day's totals."""
        day = self._day(when)
        snap = self._snapshot()
        try:
            items = [e.to_dict() for e in snap.entries(day)]
            totals = snap.day_totals(day)
        finally:
            snap.close()
        result: dict[str, Any] = {
            "date": day.isoformat(),
            "entry_count": len(items),
            "total_calories": round(sum(i.get("calories") or 0 for i in items), 1),
            "entries": items,
        }
        if totals is not None and totals.budget:
            result["calorie_budget"] = round(totals.budget, 1)
            result["calories_remaining"] = round(totals.budget - result["total_calories"], 1)
        return result

    def log_food(
        self,
        food_id: str,
        meal: str = "snacks",
        servings: float | None = None,
        serving_amount: float | None = None,
        serving_unit: str | None = None,
        when: str | date | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Log a food to a meal.

        Supply either ``servings`` (a multiplier of the food's primary
        serving) or the pair ``serving_amount`` + ``serving_unit`` (e.g.
        ``120`` + ``"g"``). Combining the two, or giving only half of the
        pair, is rejected rather than guessed at.
        """
        if (serving_amount is None) != (serving_unit is None):
            raise ValueError(
                "serving_amount and serving_unit must be supplied together "
                "(e.g. 120 and 'g')."
            )
        if serving_amount is not None and servings is not None:
            raise ValueError(
                "Specify a portion either as servings OR as "
                "serving_amount + serving_unit, not both."
            )
        meal_id = parse_meal(meal)
        day = self._day(when)

        if not dry_run:
            self._sync_clock()
        snap = self._snapshot(fresh=not dry_run)
        try:
            food = self._resolve_food(food_id, snap)
            portion = portion_for(
                food, servings=servings, amount=serving_amount, unit=serving_unit
            )
            totals = scaled(food.nutrients, portion.base_units)
            result = self._log_result("log", food, portion, totals, day, meal_id, dry_run)
            if dry_run:
                return result
            entry_uid = uuid.uuid4().bytes
            plan = records.plan_log(
                user_id=self.client.user_id,
                entry_uid=entry_uid,
                day=day,
                meal=meal_id,
                order=snap.next_order(day, meal_id),
                food=food,
                portion=portion,
                totals=totals,
                day_totals=snap.day_totals(day),
            )
        finally:
            snap.close()
        self._send(plan)
        result["entry_id"] = entry_uid.hex()
        return result

    @staticmethod
    def _log_result(
        action: str,
        food: Food,
        portion: Portion,
        totals: dict[str, float | None],
        day: date,
        meal_id: int,
        dry_run: bool,
    ) -> dict[str, Any]:
        calories = totals.get("calories")
        result: dict[str, Any] = {
            "action": action,
            "dry_run": dry_run,
            "date": day.isoformat(),
            "meal": MEALS[meal_id],
            "food": {"food_id": food.food_id, "name": food.name, "brand": food.brand},
            "amount": round(portion.quantity, 3),
            "unit": portion.unit,
            "servings": round(portion.base_units, 3),
            "calories": None if calories is None else round(calories, 1),
            "nutrients": {k: round(v, 2) for k, v in totals.items() if v is not None},
        }
        if portion.note:
            result["unit_interpreted_as"] = portion.note
        return result

    def log_custom_food(
        self,
        name: str,
        calories: float,
        meal: str = "snacks",
        brand: str = "",
        protein_g: float | None = None,
        carb_g: float | None = None,
        fat_g: float | None = None,
        saturated_fat_g: float | None = None,
        fiber_g: float | None = None,
        sugar_g: float | None = None,
        sodium_mg: float | None = None,
        cholesterol_mg: float | None = None,
        servings: float = 1.0,
        when: str | date | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Log arbitrary nutrition values as a new food in the account library.

        Values are *per serving*; the entry records ``servings`` of them. The
        food joins the library, so it can be found again by id later.
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("A custom food needs a name.")
        if servings is None or servings <= 0:
            raise ValueError("servings must be greater than zero.")
        per_serving = {
            "calories": calories,
            "protein_g": protein_g,
            "carb_g": carb_g,
            "total_fat_g": fat_g,
            "saturated_fat_g": saturated_fat_g,
            "fiber_g": fiber_g,
            "sugar_g": sugar_g,
            "sodium_mg": sodium_mg,
            "cholesterol_mg": cholesterol_mg,
        }
        for label, value in per_serving.items():
            if value is not None and value < 0:
                raise ValueError(f"{label} cannot be negative.")
        assert set(per_serving) == set(NUTRIENTS)
        food = Food(
            food_id=uuid.uuid4().hex,
            name=name,
            brand=(brand or "").strip(),
            category="Food",
            nutrients={k: (None if v is None else float(v)) for k, v in per_serving.items()},
            servings=(Serving(SERVING, 1.0),),
            source="custom",
        )
        meal_id = parse_meal(meal)
        day = self._day(when)
        portion = Portion(SERVING, float(servings), float(servings))
        totals = scaled(food.nutrients, portion.base_units)
        result = self._log_result("log_custom", food, portion, totals, day, meal_id, dry_run)
        if dry_run:
            return result

        self._sync_clock()
        snap = self._snapshot(fresh=True)
        try:
            entry_uid = uuid.uuid4().bytes
            plan = records.plan_log(
                user_id=self.client.user_id,
                entry_uid=entry_uid,
                day=day,
                meal=meal_id,
                order=snap.next_order(day, meal_id),
                food=food,
                portion=portion,
                totals=totals,
                day_totals=snap.day_totals(day),
            )
        finally:
            snap.close()
        self._send(plan)
        result["entry_id"] = entry_uid.hex()
        return result

    def log_weight(
        self,
        weight: float,
        when: str | date | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Record a weigh-in for a day.

        The unit follows the account's display setting (lb or kg); the API
        carries no unit itself. A second weigh-in on the same day replaces the
        first, as it does in the app.
        """
        if not weight or weight <= 0:
            raise ValueError("weight must be greater than zero.")
        day = self._day(when)
        result: dict[str, Any] = {
            "action": "weigh_in",
            "dry_run": dry_run,
            "date": day.isoformat(),
            "weight": round(float(weight), 2),
        }
        if dry_run:
            return result
        self._sync_clock()
        self._send(records.plan_weight(user_id=self.client.user_id, day=day, weight=float(weight)))
        return result

    def get_weight_history(
        self,
        start: str | date | None = None,
        end: str | date | None = None,
        days: int = 30,
    ) -> dict[str, Any]:
        """Return recorded weigh-ins over a date range.

        Defaults to the last ``days`` days ending today. Explicit ``start`` /
        ``end`` override that.
        """
        end_date = self._day(end)
        start_date = self._parse(start) or (end_date - timedelta(days=max(days, 1) - 1))

        if end_date < start_date:
            raise ValueError(
                f"start {start_date.isoformat()} is after end {end_date.isoformat()}."
            )

        span = (end_date - start_date).days + 1
        if span > MAX_HISTORY_SPAN_DAYS:
            raise ValueError(
                f"Requested {span:,} days of weight history "
                f"({start_date.isoformat()} to {end_date.isoformat()}); the maximum "
                f"is {MAX_HISTORY_SPAN_DAYS:,} (about "
                f"{MAX_HISTORY_SPAN_DAYS // 365} years). Narrow start/end and, if "
                "you need more, request it in several ranges."
            )

        snap = self._snapshot()
        try:
            entries = snap.weights(start_date, end_date)
        finally:
            snap.close()

        weights = [e["weight"] for e in entries]
        summary: dict[str, Any] = {
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
            "count": len(entries),
            "entries": entries,
        }
        if weights:
            summary["latest"] = weights[-1]
            summary["min"] = min(weights)
            summary["max"] = max(weights)
            summary["change"] = round(weights[-1] - weights[0], 2)
        return summary

    def delete_entry(
        self,
        entry_id: str,
        when: str | date | None = None,
    ) -> dict[str, Any]:
        """Delete a diary entry by its id, on the given day.

        The entry is looked up in that day's diary first so we delete exactly
        what the caller saw, and the day's calorie banner is decremented to
        match, as the app does.
        """
        uid = _entry_uid(entry_id)
        day = self._day(when)
        self._sync_clock()
        snap = self._snapshot(fresh=True)
        try:
            entry = snap.entry(uid)
            if entry is None or entry.day != day:
                available = [e.entry_id for e in snap.entries(day)]
                raise ValueError(
                    f"No entry {entry_id!r} in the diary for {day.isoformat()}. "
                    f"Entries that day: {available}"
                )
            plan = records.plan_delete(
                user_id=self.client.user_id, entry=entry, day_totals=snap.day_totals(day)
            )
            deleted = entry.to_dict()
        finally:
            snap.close()
        self._send(plan)
        return {"action": "delete", "date": day.isoformat(), "deleted": deleted}
