"""Limit the solar inverter when selling sun does not pay.

The result depends only on the readings and on the limit of the last update.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .convert import optional_datetime
from .convert import optional_float
from .grid_signs import sensor_grid_export_w, sensor_grid_to_planner_power

if TYPE_CHECKING:
    from .decision_engine import EngineSettings


# Raise a limited inverter by this much at a time.
_RELEASE_STEP_W = 100.0


def _result(
    target: float | None,
    reason: str,
    *,
    low_export_since: datetime | None = None,
    alarm: str | None = None,
) -> dict[str, Any]:
    return {
        "inverter_derating_target": None if target is None else int(target),
        "inverter_derating_reason": reason,
        "inverter_derating_alarm": alarm is not None,
        "inverter_derating_alarm_reason": alarm or "No derating alarm",
        "inverter_derating_unreached_since": low_export_since,
    }


class InverterDeratingCalculator:
    """Compute the recommended inverter derating target in Watts.

    The grid power sensor convention is: negative = import, positive = export.
    """

    def __init__(self, settings: "EngineSettings") -> None:
        self._settings = settings
        self._maximum = float(settings.max_inverter_power)

    def _within_inverter(self, watts: float) -> float:
        return max(0.0, min(self._maximum, watts))

    def calculate(self, data: dict[str, Any]) -> dict[str, Any]:
        """Calculate a recommended inverter derating target in Watts."""
        # Derating is only for export that is not wanted. While the site imports,
        # also when it is paid to, the export band leaves the inverter unrestricted.
        if data.get("feedin_solar", False):
            return _result(self._maximum, "Feed-in allowed - set inverter to max power")

        soc = optional_float((data.get("battery_analysis") or {}).get("average_soc"))
        bypass_soc = self._settings.inverter_derating_soc_bypass_threshold
        low_soc = (
            f"Battery SOC {soc:.0f}% < {bypass_soc:.0f}%"
            if soc is not None and soc < bypass_soc
            else None
        )
        solar = optional_float(data.get("solar_production"))
        if solar is not None:
            solar = max(0.0, solar)
        meter = optional_float(data.get("grid_power"))
        if solar is None or meter is None:
            return self._without_readings(data, solar, low_soc)
        return self._from_operating_point(data, solar, meter, soc, low_soc)

    def _without_readings(
        self, data: dict[str, Any], solar: float | None, low_soc: str | None
    ) -> dict[str, Any]:
        """Return a careful cap from the house load: the meter or the sun is missing."""
        if low_soc:
            return _result(
                self._maximum,
                f"{low_soc} and grid/solar telemetry is incomplete - "
                "keep inverter unrestricted",
            )
        house = optional_float(data.get("house_consumption"))
        if house is None:
            return _result(
                None,
                "House consumption unavailable - "
                "cannot calculate inverter target fallback",
            )
        limit = self._settings.inverter_export_limit
        cap = max(0.0, house + limit)
        words = f"house {house:.0f}W + export target {limit}W"
        if solar is not None and solar <= cap:
            reason = (
                f"Available solar {solar:.0f}W is already below {words} - "
                "keep publishing the stable fallback cap"
            )
        else:
            reason = f"Feed-in blocked with incomplete telemetry - fallback to {words}"
        return _result(min(self._maximum, cap), reason)

    def _from_operating_point(
        self,
        data: dict[str, Any],
        solar: float,
        meter: float,
        soc: float | None,
        low_soc: str | None,
    ) -> dict[str, Any]:
        """Hold the export inside a band around the configured export target."""
        limit = self._settings.inverter_export_limit
        deadband = float(self._settings.inverter_export_deadband)
        low, high = max(0.0, limit - deadband), limit + deadband
        wait = self._settings.inverter_derating_unused_release_minutes
        now = (
            optional_datetime(data.get("inverter_derating_evaluated_at"))
            or dt_util.utcnow()
        )
        cap = optional_float(data.get("previous_inverter_derating_target"))
        if cap is not None:
            cap = self._within_inverter(cap)
        limited = cap is not None and cap < self._maximum

        # The coordinator provides all grid readings from the last three minutes.
        # Their average decides, so a short P1 meter fluctuation cannot abruptly
        # curtail solar. Without them: the average of the last two readings.
        export = sensor_grid_export_w(meter)
        history = [
            sensor_grid_export_w(power)
            for sample in data.get("inverter_derating_grid_power_history") or []
            if isinstance(sample, dict)
            and (power := optional_float(sample.get("grid_power"))) is not None
        ]
        if history:
            average = sum(history) / len(history)
            above = average > high
        else:
            before = optional_float(data.get("previous_grid_power"))
            before = export if before is None else sensor_grid_export_w(before)
            average = (export + before) / 2.0
            above = export > high or average > high
        below = average < low

        # Raising the cap is allowed at or below the upper edge of the band, so that
        # the timer survives short visits to the band.
        low_since = None
        if limited and not above:
            low_since = optional_datetime(
                data.get("previous_inverter_derating_unreached_since")
            )
        if limited and below and low_since is None:
            low_since = now
        release = (
            limited
            and not above
            and low_since is not None
            and now - low_since >= timedelta(minutes=wait)
        )
        raised = self._within_inverter(
            (solar if cap is None else cap) + _RELEASE_STEP_W
        )
        raised_since = now if raised < self._maximum else None

        if low_soc and not above:
            label = "3-minute average export" if history else "averaged export"
            return _result(
                self._maximum,
                f"{low_soc} and {label} {average:.0f}W is within the low-SOC tolerance"
                " - keep inverter unrestricted so solar can charge the battery",
            )
        if not below:
            if above:
                return self._reduce(
                    solar, meter, soc, low_soc, export, average, bool(history), cap
                )
            if release:
                return _result(
                    raised,
                    "Feed-in blocked and averaged export has stayed at or below the "
                    f"{low:.0f}-{high:.0f}W control band for {wait} minutes - raise the "
                    f"inverter cap cautiously from {cap:.0f}W to {raised:.0f}W",
                    low_export_since=raised_since,
                )
            return _result(
                solar if cap is None else cap,
                f"Feed-in blocked and averaged export {average:.0f}W is within the "
                f"{low:.0f}-{high:.0f}W band - hold the current derating target steady",
                low_export_since=low_since,
            )

        house = optional_float(data.get("house_consumption"))
        if house is not None and house > solar:
            needed = min(self._maximum, max(0.0, house + limit))
            if cap is None or needed > cap:
                return _result(
                    needed,
                    f"Feed-in blocked, but house consumption {house:.0f}W already "
                    f"exceeds current solar {solar:.0f}W - recalculate the inverter cap "
                    f"immediately to house {house:.0f}W + export target {limit}W",
                )
        imported = sensor_grid_to_planner_power(meter)
        if imported > 0:
            needed = self._within_inverter(solar + imported + limit)
            if cap is None or needed > cap:
                return _result(
                    needed,
                    f"Feed-in blocked, but the site is already importing "
                    f"{imported:.0f}W while solar is capped at {solar:.0f}W - "
                    "recalculate the inverter cap immediately toward current solar + "
                    f"grid import + export target ({int(needed)}W)",
                )
        if release:
            return _result(
                raised,
                f"Feed-in blocked and averaged export stayed low at {average:.0f}W < "
                f"{low:.0f}W for {wait} minutes - raise the inverter cap cautiously "
                f"from {cap:.0f}W to {raised:.0f}W instead of jumping back to max power",
                low_export_since=raised_since,
            )
        only = (
            f"Feed-in blocked but averaged export is only {average:.0f}W < {low:.0f}W"
        )
        if limited:
            return _result(
                cap,
                f"{only} - hold the current derating target {cap:.0f}W steady until low "
                f"export has remained stable for {wait} minutes before increasing it",
                low_export_since=low_since,
            )
        return _result(
            raised,
            f"{only} - reopen inverter gradually toward the export target instead of "
            "jumping straight to max power",
        )

    def _reduce(
        self,
        solar: float,
        meter: float,
        soc: float | None,
        low_soc: str | None,
        export: float,
        average: float,
        averaged: bool,
        cap: float | None,
    ) -> dict[str, Any]:
        """Lower the cap: too much is exported."""
        limit = self._settings.inverter_export_limit
        high = limit + float(self._settings.inverter_export_deadband)
        # The average decides *whether* to curtail; the present operating
        # point decides *how far*.  Subtracting the average would cut
        # again for export that earlier cuts already removed and wind
        # the inverter down to zero until the window has drained.
        target = solar + sensor_grid_to_planner_power(meter) + limit
        holding = export <= high and cap is not None
        if holding:
            # Already corrected: wait for the average, never reopen here.
            target = min(target, cap)
        largest = max(export, average)
        if averaged:
            words = (
                f"3-minute average export is {average:.0f}W "
                f"(current export {export:.0f}W)"
            )
            still = f"{words} is still above the limit"
        else:
            words = f"export is {largest:.0f}W"
            still = f"export is still {largest:.0f}W"
        action = (
            "export is already corrected, hold the cap until the average follows"
            if holding
            else f"reduce from current solar {solar:.0f}W toward {limit}W export"
        )
        alarm = None
        if low_soc:
            bypass_soc = self._settings.inverter_derating_soc_bypass_threshold
            alarm = (
                f"Battery SOC {soc:.0f}% is below the {bypass_soc:.0f}% bypass "
                f"threshold, but {still}. Derating was forced to protect the grid "
                "target."
            )
        return _result(
            self._within_inverter(target),
            f"Feed-in blocked and {words} > {high:.0f}W - {action}",
            alarm=alarm,
        )
