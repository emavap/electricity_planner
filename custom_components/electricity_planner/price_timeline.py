"""Published prices as lists of slots, for buying and for selling.

Every price in a list is what is really paid or received.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import (
    CONF_FEEDIN_ADJUSTMENT_MULTIPLIER,
    CONF_FEEDIN_ADJUSTMENT_OFFSET,
    DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER,
    DEFAULT_FEEDIN_ADJUSTMENT_OFFSET,
    PRICE_INTERVAL_LOOKBACK_HOURS,
    PRICE_INTERVAL_MINUTES,
    PRICE_VALUE_MAX_EUR_MWH,
    PRICE_VALUE_MIN_EUR_MWH,
)
from .helpers import (
    PriceInterval,
    apply_price_adjustment,
    extract_price_from_interval,
    parse_datetime_cached,
)
from .prices import BuyPrice

if TYPE_CHECKING:
    from .coordinator import ElectricityPlannerCoordinator

_LOGGER = logging.getLogger(__name__)


def _moment(interval: dict[str, Any], key: str) -> datetime | None:
    parsed = parse_datetime_cached(interval[key]) if interval.get(key) else None
    return None if parsed is None else dt_util.as_utc(parsed)


def _slots(price_map: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return the slots of the first area."""
    area = next(iter(price_map.values()), None) if price_map else None
    return area if isinstance(area, list) else []


class PriceTimelineBuilder:
    """Build price timelines and select export slots."""

    def __init__(self, coordinator: "ElectricityPlannerCoordinator") -> None:
        self._coordinator = coordinator
        self._kept: dict[tuple[Any, ...], Any] | None = None

    def parse_intervals(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        now: datetime,
        price_fn: Callable[[dict[str, Any], float, datetime], float | None],
    ) -> list[PriceInterval]:
        """Build a chronological price timeline using a pluggable price function.

        The *price_fn* callback receives ``(interval, raw_price_kwh, start_utc)``
        and must return the final €/kWh price to record, or ``None`` to skip the
        interval.
        """
        slots: list[tuple[datetime, datetime | None, float]] = []
        for price_map in (prices_today, prices_tomorrow):
            for interval in _slots(price_map):
                try:
                    slot = self._parse(interval, now, price_fn)
                except Exception:
                    _LOGGER.warning("Price slot ignored: %s", interval, exc_info=True)
                    continue
                if slot is not None:
                    slots.append(slot)
        slots.sort(key=lambda item: item[0])

        starts = [slot[0] for slot in slots]
        steps = [b - a for a, b in zip(starts, starts[1:]) if b > a]
        resolution = min(steps, default=timedelta(minutes=PRICE_INTERVAL_MINUTES))

        timeline: list[PriceInterval] = []
        for idx, (start, end, price) in enumerate(slots):
            if end is None:
                # Without an end the slot lasts until the next one.
                end = start + resolution
                if idx + 1 < len(slots) and starts[idx + 1] > start:
                    end = starts[idx + 1]
            timeline.append(PriceInterval(start, end, price))
        return timeline

    @staticmethod
    def _parse(
        interval: dict[str, Any],
        now: datetime,
        price_fn: Callable[[dict[str, Any], float, datetime], float | None],
    ) -> tuple[datetime, datetime | None, float] | None:
        """Return start, end and price of a slot, or None when it does not count."""
        start = _moment(interval, "start")
        if start is None:
            return None
        end = _moment(interval, "end")
        if end is not None and end <= start:
            end = None
        lookback = timedelta(hours=PRICE_INTERVAL_LOOKBACK_HOURS)
        if start < now - lookback if end is None else end <= now:
            return None

        price = extract_price_from_interval(interval)
        if price is None:
            return None
        if not PRICE_VALUE_MIN_EUR_MWH <= price <= PRICE_VALUE_MAX_EUR_MWH:
            _LOGGER.warning(
                "Suspicious price value %.2f €/MWh outside expected range [%d, %d], "
                "skipping interval",
                price,
                PRICE_VALUE_MIN_EUR_MWH,
                PRICE_VALUE_MAX_EUR_MWH,
            )
            return None
        final_price = price_fn(interval, price / 1000, start)
        return None if final_price is None else (start, end, final_price)

    # -- lists of the present update --------------------------------------
    def start_update(self) -> None:
        """Keep every list that is built during one update."""
        self._kept = {}

    def end_update(self) -> None:
        """Forget them: the next update may have other prices."""
        self._kept = None

    def _once(self, key: tuple[Any, ...], build: Callable[[], Any]) -> Any:
        """Build a list once per update.

        Within an update the price lists are the same objects, so their identity
        stands for their contents.
        """
        if self._kept is None:
            return build()
        if key not in self._kept:
            self._kept[key] = build()
        return self._kept[key]

    def purchase(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]] | None,
        current_transport_cost: float | None,
        now: datetime,
    ) -> list[PriceInterval]:
        """Return the slots from now on with the price paid."""
        buy = BuyPrice.from_config(self._coordinator.config)

        def price(_slot: dict[str, Any], raw: float, start: datetime) -> float:
            transport = self._transport(
                transport_lookup, current_transport_cost, start, now
            )
            return buy.all_in(raw, transport)

        key = (
            id(prices_today),
            id(prices_tomorrow),
            id(transport_lookup),
            current_transport_cost,
            now.replace(microsecond=0),
            buy,
        )
        return self._once(
            key, lambda: self.parse_intervals(prices_today, prices_tomorrow, now, price)
        )

    def feed_in(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        now: datetime,
    ) -> list[PriceInterval]:
        """Return the slots from now on with the price for selling."""
        config = self._coordinator.config
        multiplier = config.get(
            CONF_FEEDIN_ADJUSTMENT_MULTIPLIER, DEFAULT_FEEDIN_ADJUSTMENT_MULTIPLIER
        )
        offset = config.get(
            CONF_FEEDIN_ADJUSTMENT_OFFSET, DEFAULT_FEEDIN_ADJUSTMENT_OFFSET
        )

        def price(_slot: dict[str, Any], raw: float, _start: datetime) -> float | None:
            return apply_price_adjustment(raw, multiplier, offset)

        key = (
            id(prices_today),
            id(prices_tomorrow),
            now.replace(microsecond=0),
            multiplier,
            offset,
        )
        return self._once(
            key, lambda: self.parse_intervals(prices_today, prices_tomorrow, now, price)
        )

    def published_slot(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
    ) -> PriceInterval | None:
        """Return the present published slot with its raw price (€/kWh)."""
        if not prices_today and not prices_tomorrow:
            return None
        now = dt_util.utcnow()
        slots = self.parse_intervals(
            prices_today, prices_tomorrow, now, lambda _slot, price, _start: price
        )
        return next((slot for slot in slots if slot.start <= now < slot.end), None)

    def _transport(
        self,
        transport_lookup: list[dict[str, Any]] | None,
        current_cost: float | None,
        start: datetime,
        now: datetime,
    ) -> float:
        """Return the transport cost of a slot; the present one when unknown."""
        cost = self._coordinator._resolve_transport_cost(
            transport_lookup, start, reference_now=now
        )
        if cost is None:
            cost = current_cost
        return 0.0 if cost is None else cost

    def summary(
        self,
        prices_today: dict[str, Any] | None,
        prices_tomorrow: dict[str, Any] | None,
        transport_lookup: list[dict[str, Any]] | None,
        current_transport_cost: float | None,
        now: datetime | None = None,
    ) -> dict[str, float | None] | None:
        """Return the prices of now, next and today, from the published list.

        None when the list does not cover this moment and the price sensors know
        better.
        """
        now = now or dt_util.utcnow()
        buy = BuyPrice.from_config(self._coordinator.config)
        slots: list[dict[str, Any]] = []
        for today, price_map in ((True, prices_today), (False, prices_tomorrow)):
            for interval in _slots(price_map):
                start = _moment(interval, "start")
                price = extract_price_from_interval(interval) if start else None
                if price is None:
                    continue
                transport = self._transport(
                    transport_lookup, current_transport_cost, start, now
                )
                end = _moment(interval, "end")
                slots.append(
                    {
                        "today": today,
                        "start": start,
                        "end": end if end is not None and end > start else None,
                        "raw": price / 1000,
                        "transport": transport,
                        "price": buy.all_in(price / 1000, transport),
                    }
                )
        if not slots:
            return None

        slots.sort(key=lambda slot: slot["start"])
        steps = [
            b["start"] - a["start"]
            for a, b in zip(slots, slots[1:])
            if b["start"] > a["start"]
        ]
        resolution = min(steps, default=timedelta(minutes=PRICE_INTERVAL_MINUTES))
        for slot, following in zip(slots, [*slots[1:], None]):
            if slot["end"] is None:
                slot["end"] = slot["start"] + resolution
                if following and following["start"] > slot["start"]:
                    slot["end"] = following["start"]

        current = next((s for s in slots if s["start"] <= now < s["end"]), None)
        following = next((s for s in slots if s["start"] > now), None)
        of_today = [slot for slot in slots if slot["today"]]
        highest = max(of_today, key=lambda slot: slot["price"], default=None)
        lowest = min(of_today, key=lambda slot: slot["price"], default=None)
        if current is None and (
            (highest is None and following is None)
            or self._coordinator._price_sensor_is_fresh()
        ):
            return None

        named = {
            "current_price": current,
            "highest_price": highest,
            "lowest_price": lowest,
            "next_price": following,
        }
        return {
            **{name: slot and slot["price"] for name, slot in named.items()},
            **{f"raw_{name}": slot and slot["raw"] for name, slot in named.items()},
            "transport_cost": (
                current["transport"] if current else current_transport_cost
            ),
        }

    def select_export_slots(
        self,
        timeline: list[PriceInterval],
        now: datetime,
        required_duration: timedelta,
        minimum_price: float,
        latest_end: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Select the highest-value eligible export slots and derive an arbitrage threshold."""
        if required_duration <= timedelta(0):
            return None

        eligible_slots: list[dict[str, Any]] = []
        current_slot_price: float | None = None

        for start, end, price in timeline:
            if latest_end is not None and start >= latest_end:
                continue
            if latest_end is not None and end > latest_end:
                end = latest_end
            if end <= now or price < minimum_price:
                continue

            segment_start = max(start, now)
            if end <= segment_start:
                continue
            if start <= now < end:
                current_slot_price = price
            eligible_slots.append(
                {
                    "start": segment_start,
                    "end": end,
                    "price": price,
                    "duration": end - segment_start,
                }
            )

        if not eligible_slots:
            return None

        selected_slots: list[dict[str, Any]] = []
        selected_duration = timedelta(0)

        for slot in sorted(
            eligible_slots,
            key=lambda item: (-item["price"], item["start"]),
        ):
            if selected_duration >= required_duration:
                break

            selected_slots.append(slot)
            selected_duration += slot["duration"]

        if not selected_slots:
            return None

        selected_slots.sort(key=lambda item: item["start"])
        selected_prices = [float(slot["price"]) for slot in selected_slots]
        export_price_threshold = min(selected_prices) if selected_prices else None
        total_hours = selected_duration.total_seconds() / 3600
        return {
            "selected_slots": selected_slots,
            "selected_slots_count": len(selected_slots),
            "export_price_threshold": export_price_threshold,
            "current_slot_price": current_slot_price,
            "covers_full_export": selected_duration >= required_duration,
            "selected_duration_hours": round(total_hours, 3),
        }
