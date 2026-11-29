"""DataUpdateCoordinator for Villa HVAC.

Phase 0 (read-only): reads the real PdC call signals and per-zone cooling
demand (fancoil fan > 0). Control logic is layered on later platforms.
"""
from __future__ import annotations

from datetime import timedelta
import logging
import math
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONSENSO_CALDO,
    CONSENSO_FREDDO,
    COOL_VALVES,
    FANCOILS,
    TEMP_STALE_AFTER,
    ZONE_TWINS,
    ZONES,
)
from .temperature import TempSource, fuse_temperature

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(seconds=30)


def runtime_step(
    *,
    now_s: float,
    last_ts_s: float | None,
    last_consenso: str | None,
    consenso: str | None,
    runtime_s: float,
    cycles: int,
    poll_s: float,
) -> tuple[float, int]:
    """Pure #6 accumulation step: credit contiguous consenso-on time to run-time
    and count off->on transitions as compressor starts.

    A gap longer than 3x the poll interval is NOT credited (a restart gap / outage
    we didn't observe as one continuous on-window). The first-ever sample
    (last_consenso is None) never counts as a start.
    """
    if last_ts_s is not None and last_consenso == "on":
        delta = now_s - last_ts_s
        if 0 < delta <= 3 * poll_s:
            runtime_s += delta
    # Only a KNOWN off->on is a start: unavailable/unknown->on is a restart or
    # a KNX reconnect mid-block, not a compressor start (v0.75.2 — the count is
    # now a restored TOTAL_INCREASING KPI, so phantom starts would accumulate).
    if consenso == "on" and last_consenso == "off":
        cycles += 1
    return runtime_s, cycles



def _bind_twin_temps(zone_temps: dict) -> None:
    """v0.84.0 twin zones: one room, two thermostats → both read the mean of
    the fresh values (either one alone when the other is missing)."""
    for follower, leader in ZONE_TWINS.items():
        pair = (zone_temps.get(leader), zone_temps.get(follower))
        vals = [t["value"] for t in pair if t and t.get("value") is not None]
        if not vals:
            continue
        mean = round(sum(vals) / len(vals), 1)
        for zid, t in ((leader, pair[0]), (follower, pair[1])):
            zone_temps[zid] = {**(t or {}), "value": mean, "source": "twin_mean"}

class VillaHvacCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls HA state for the HVAC call signals and fancoil demand."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="Villa HVAC",
            update_interval=UPDATE_INTERVAL,
        )
        self.entry = entry
        # #6 KPI: accumulate PdC cooling-compressor run-time (consenso_freddo on)
        # + start count, read-only, every cycle incl. deploy-dark. run-time is the
        # efficiency baseline #9 duty-cycling is judged against. `_runtime_base_s`
        # is seeded from the restored sensor value so the total is monotonic across
        # restarts; cycles are since-restart only (a secondary hint).
        self._runtime_base_s = 0.0
        self.cool_runtime_s = 0.0
        self.cool_cycles = 0
        # v0.71.0: restored base so the compressor-start count is a monotonic
        # total_increasing KPI (HA statistics then give starts per day/hour).
        self._cycles_base = 0
        self._last_kpi_ts = None
        self._last_consenso_kpi: str | None = None
        # v0.98.0: the same KPI pair for the HEATING call (consenso_caldo on) —
        # the binary_sensor has no long-term statistics and the recorder keeps
        # ~7 days, so a month of heating could not be reconstructed (29/11).
        self._heat_runtime_base_s = 0.0
        self.heat_runtime_s = 0.0
        self.heat_cycles = 0
        self._heat_cycles_base = 0
        self._last_heat_kpi_ts = None
        self._last_caldo_kpi: str | None = None

    def seed_heat_runtime_base(self, hours: float) -> None:
        """Seed the accumulated heating run-time from a restored value (hours)."""
        if hours >= 0:
            self._heat_runtime_base_s = hours * 3600.0

    def seed_heat_cycles_base(self, starts: float) -> None:
        """Seed the accumulated heating-call starts from a restored value."""
        if starts >= 0:
            self._heat_cycles_base = int(starts)

    @property
    def heat_starts_total(self) -> int:
        return self._heat_cycles_base + self.heat_cycles

    @property
    def heat_runtime_hours(self) -> float:
        return (self._heat_runtime_base_s + self.heat_runtime_s) / 3600.0

    def _accumulate_heat_runtime(self, consenso: str | None) -> None:
        now_s = dt_util.utcnow().timestamp()
        self.heat_runtime_s, self.heat_cycles = runtime_step(
            now_s=now_s,
            last_ts_s=self._last_heat_kpi_ts,
            last_consenso=self._last_caldo_kpi,
            consenso=consenso,
            runtime_s=self.heat_runtime_s,
            cycles=self.heat_cycles,
            poll_s=UPDATE_INTERVAL.total_seconds(),
        )
        self._last_heat_kpi_ts = now_s
        self._last_caldo_kpi = consenso

    def seed_runtime_base(self, hours: float) -> None:
        """Seed the accumulated run-time from a restored sensor value (hours)."""
        if hours >= 0:
            self._runtime_base_s = hours * 3600.0

    def seed_cycles_base(self, starts: float) -> None:
        """Seed the accumulated compressor starts from a restored sensor value."""
        if starts >= 0:
            self._cycles_base = int(starts)

    @property
    def cool_starts_total(self) -> int:
        return self._cycles_base + self.cool_cycles

    @property
    def cool_runtime_hours(self) -> float:
        return (self._runtime_base_s + self.cool_runtime_s) / 3600.0

    def _accumulate_runtime(self, consenso: str | None) -> None:
        now_s = dt_util.utcnow().timestamp()
        self.cool_runtime_s, self.cool_cycles = runtime_step(
            now_s=now_s,
            last_ts_s=self._last_kpi_ts,
            last_consenso=self._last_consenso_kpi,
            consenso=consenso,
            runtime_s=self.cool_runtime_s,
            cycles=self.cool_cycles,
            poll_s=UPDATE_INTERVAL.total_seconds(),
        )
        self._last_kpi_ts = now_s
        self._last_consenso_kpi = consenso

    def _fan_pct(self, entity_id: str) -> int | None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        # An OFF fan delivers 0% regardless of the % attribute the bus retains
        # (the switch GA and the speed GA are separate objects; proven live
        # 2026-07-02/03) — without this an off zone shows up in cooling_zones.
        if state.state == "off":
            return 0
        try:
            return int(float(state.attributes.get("percentage") or 0))
        except (TypeError, ValueError):
            return 0

    def _bin_state(self, entity_id: str) -> str | None:
        state = self.hass.states.get(entity_id)
        return state.state if state is not None else None

    def _age_s(self, state: State | None) -> float | None:
        if state is None:
            return None
        # KNX temperature objects report cyclically even while the numeric value
        # is unchanged.  HA advances last_reported for those telegrams but leaves
        # last_updated at the time the value/attributes last changed.
        return (dt_util.utcnow() - state.last_reported).total_seconds()

    def _sensor_temp(self, entity_id: str | None) -> tuple[float | None, float | None]:
        """Temperature from a sensor whose state IS the value (e.g. clima_*)."""
        if not entity_id:
            return None, None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None, self._age_s(state)
        try:
            val = float(state.state)
        except (TypeError, ValueError):
            return None, self._age_s(state)
        return (val if math.isfinite(val) else None), self._age_s(state)

    def _climate_temp(self, entity_id: str | None) -> tuple[float | None, float | None]:
        """Temperature from a climate entity's `current_temperature` attribute."""
        if not entity_id:
            return None, None
        state = self.hass.states.get(entity_id)
        if state is None:
            return None, None
        raw = state.attributes.get("current_temperature")
        age = self._age_s(state)
        try:
            val = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None, age
        return (val if (val is not None and math.isfinite(val)) else None), age

    def _zone_temperature(self, zone: dict) -> dict[str, Any]:
        """Fuse a zone's temperature: clima_* primary, climate attr fallback.

        A zone may carry a "stale_after" override (e.g. rack: two slow Tuya
        battery probes behind an averaging helper) — otherwise the global
        TEMP_STALE_AFTER applies.
        """
        primary_val, primary_age = self._sensor_temp(zone.get("temp_sensor"))
        fallback_climate = zone.get("temp_fallback_climate") or zone.get("climate")
        fallback_val, fallback_age = self._climate_temp(fallback_climate)
        stale_after = zone.get("stale_after") or TEMP_STALE_AFTER
        value, source = fuse_temperature(
            [
                TempSource("sensor", primary_val, primary_age),
                TempSource("climate", fallback_val, fallback_age),
            ],
            stale_after.total_seconds(),
        )
        return {
            "value": round(value, 1) if value is not None else None,
            "source": source,
            "sensor_raw": primary_val,
            "climate_raw": fallback_val,
        }

    async def _async_update_data(self) -> dict[str, Any]:
        speeds = {eid: self._fan_pct(eid) for eid in FANCOILS}
        cooling_zones = [eid for eid, pct in speeds.items() if pct and pct > 0]
        zone_temps = {zid: self._zone_temperature(z) for zid, z in ZONES.items()}
        _bind_twin_temps(zone_temps)
        # The REAL per-room demand is the EV FAN valve (ETS-verified), not the
        # fan % (which runs in AUTO regardless). Unavailable valves are skipped.
        valves_open = [
            zid for zid, eid in COOL_VALVES.items() if self._bin_state(eid) == "on"
        ]
        consenso_freddo = self._bin_state(CONSENSO_FREDDO)
        self._accumulate_runtime(consenso_freddo)
        consenso_caldo = self._bin_state(CONSENSO_CALDO)
        self._accumulate_heat_runtime(consenso_caldo)
        return {
            "speeds": speeds,
            "cooling_zones": cooling_zones,
            "cooling_zone_count": len(cooling_zones),
            "valves_open": valves_open,
            "valves_open_count": len(valves_open),
            "consenso_freddo": consenso_freddo,
            "consenso_caldo": consenso_caldo,
            "zone_temps": zone_temps,
            "cool_runtime_hours": self.cool_runtime_hours,
            "cool_cycles": self.cool_cycles,
            "heat_runtime_hours": self.heat_runtime_hours,
            "heat_cycles": self.heat_cycles,
        }
