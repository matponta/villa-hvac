"""Diagnostic sensors for Villa HVAC (Phase 0, read-only)."""
from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import VillaHvacConfigEntry
from .const import (
    GYM_DEHUM_SWITCH,
    ZONE_TWINS,
    HEAT_VALVES,
    CONDOMINIO_BATTERY_POWER,
    CONDOMINIO_BATTERY_SOC,
    CONDOMINIO_GRID_POWER,
    CONDOMINIO_PV_REMAINING,
    OUTDOOR_TEMP,
    OUTDOOR_TEMP_FALLBACK,
    PDC_LOAD_POWER,
    SOLAR_RADIATION,
    UNIT_FANS,
    VMC_GROUPS,
    ZONES,
)
from .controller import (
    return_armed,
    return_date,
    return_daypart,
    return_precond_enabled,
)
from .coordinator import VillaHvacCoordinator
from .supervisor import PlanView, cooling_load, power_lever


def _s_eff_attributes(engine, zone_id: str) -> dict:
    """S_eff diagnostic attributes (STORY_SEFF): the would-be per-facade
    effective irradiance the engine computed this cycle — exposed regardless of
    the feature flag so the geometry is live-validatable before any b-consumer
    switches. Empty when the engine hasn't produced a value for this zone."""
    cached = getattr(engine, "last_s_eff", {}).get(zone_id)
    if cached is None:
        return {}
    value, source, units = cached
    return {
        "s_eff": round(value, 1) if value is not None else None,
        "s_eff_source": source,
        "s_units": units,
    }


def _validity_attributes(thermal, zone_id: str) -> dict:
    """v0.73.0: is the learned model fit to feed control, and if not, why."""
    if thermal is None or not hasattr(thermal, "validity"):
        return {}
    v = thermal.validity(zone_id)
    return {
        "abc_valid": v.abc_valid,
        "k_valid": v.k_valid,
        "skill": round(v.skill, 3) if v.skill is not None else None,
        "validity_reasons": list(v.reasons),
        "has_actuator": thermal.has_actuator(zone_id),
    }


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VillaHvacConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the diagnostic sensor and the per-zone fused temperature sensors."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        CoolingDemandZonesSensor(coordinator, entry),
        CoolingRuntimeSensor(coordinator, entry),
        CoolingStartsSensor(coordinator, entry),
        HeatingRuntimeSensor(coordinator, entry),
        HeatingStartsSensor(coordinator, entry),
        CoolingRuntimeModelSensor(coordinator, entry),
        HvacPlanSensor(coordinator, entry),
        ReturnPlanSensor(coordinator, entry),
        EnergyBiasSensor(coordinator, entry),
        HvacLeversSensor(coordinator, entry),
        HvacSplitSensor(coordinator, entry),
        LivingRoomGovernorSensor(coordinator, entry),
    ]
    entities += [
        ZoneTemperatureSensor(coordinator, entry, zone_id, zone)
        for zone_id, zone in ZONES.items() if zone_id not in ZONE_TWINS
    ]
    # F2: one learned-thermal-model diagnostic per cooling fancoil leader zone.
    entities += [
        HvacModelSensor(coordinator, entry, zone_id, zone)
        for zone_id, zone in ZONES.items()
        if zone.get("climate") and zone.get("emitter") == "fancoil"
    ]
    # v0.71.0 telemetry: per fancoil unit valve duty / strokes / delivered fan,
    # MEASUREMENT so HA long-term statistics keep what the 7-day recorder drops.
    for zone_id in UNIT_FANS:
        entities += [
            UnitValveDutySensor(coordinator, entry, zone_id),
            UnitValveStrokesSensor(coordinator, entry, zone_id),
            UnitFanDeliveredSensor(coordinator, entry, zone_id),
        ]
    # v0.75.0: one "why" sensor per cooled room (fancoil leaders).
    entities += [
        RoomExplainSensor(coordinator, entry, zone_id, zone)
        for zone_id, zone in ZONES.items()
        if zone.get("climate") and zone.get("emitter") == "fancoil"
        and zone.get("fancoils") and not zone.get("follows")
    ]
    # v0.80.0 STORY_WINTER_BRAIN W1: winter radiant model per heated room +
    # the house "time to temperature".
    entities.append(HouseHeatUpSensor(coordinator, entry))
    entities.append(WinterSetbackAdviceSensor(coordinator, entry))
    entities.append(PvHeatSensor(coordinator, entry))
    entities += [
        WinterRoomSensor(coordinator, entry, zone_id, ZONES[zone_id])
        for zone_id in HEAT_VALVES if zone_id not in ZONE_TWINS
    ]
    # v0.86.0 STORY_VMC: per ventilation unit — status/why, heat-recovery
    # efficiency, and the unit's own air temperatures as MEASUREMENT (the Smarty
    # entities have no state_class, so HA kept no long-term statistics).
    for group in VMC_GROUPS:
        entities.append(VmcStatusSensor(coordinator, entry, group))
        entities.append(VmcRecoverySensor(coordinator, entry, group))
        entities += [
            VmcAirTempSensor(coordinator, entry, group, kind, label)
            for kind, label in (
                ("outdoor_air", "aria esterna"),
                ("supply_air", "aria mandata"),
                ("extract_air", "aria ripresa"),
            )
        ]
    # v0.87.0 STORY_CELLAR: the wine cellar on the fan-MIXED reading.
    entities.append(CellarStatusSensor(coordinator, entry))
    entities.append(CellarTempSensor(coordinator, entry))
    entities.append(CellarHumiditySensor(coordinator, entry))
    # v0.90.0 STORY_GYM_DAMP: palestra + bagno palestra damp control.
    entities.append(GymDampSensor(coordinator, entry))
    entities.append(GymDampRhSensor(coordinator, entry))
    entities.append(GymDewPointSensor(coordinator, entry))
    # v0.97.0 STORY_LAUNDRY: laundry drying through the lavanderia vasistas.
    entities.append(LaundrySensor(coordinator, entry))
    # v0.95.0 STORY_VIA_ANTIFURTO: alarm -> Via episode, for debugging.
    entities.append(AlarmAwaySensor(coordinator, entry))
    # v0.96.0 STORY_NIGHT_SCHEDULE: the night band, per room.
    entities.append(NightBandSensor(coordinator, entry))
    async_add_entities(entities)


class NightBandSensor(SensorEntity):
    """v0.96.0: night band — spenta / inattiva / attiva / preriscaldo.
    Attributes: start/end, the alarm used, offset, season and per room the
    pre-heat lead + when it leaves the band (`rooms`). Pushed by the engine
    cycle whenever the view changes."""

    # "Fascia notturna" -> sensor.fascia_notturna
    _attr_has_entity_name = True
    _attr_name = "Fascia notturna"
    _attr_icon = "mdi:weather-night"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _unrecorded_attributes = frozenset({"rooms"})

    def __init__(self, coordinator, entry) -> None:
        self._coordinator = coordinator
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_night_band_status"

    @property
    def _view(self) -> dict:
        band = getattr(self._coordinator, "night_band", None)
        return getattr(band, "view", None) or {}

    async def async_added_to_hass(self) -> None:
        from .nightband import night_band_signal

        self.async_on_remove(async_dispatcher_connect(
            self.hass, night_band_signal(self._entry), self.async_write_ha_state))

    @property
    def native_value(self) -> str | None:
        return self._view.get("status", "spenta")

    @property
    def extra_state_attributes(self) -> dict:
        v = dict(self._view)
        v.pop("status", None)
        return v


class AlarmAwaySensor(SensorEntity):
    """v0.95.0: the alarm->Via episode — spento / in_attesa / scattato /
    annullato / inattivo; attributes armed_since, fire_at, season, delay and
    `reason` (why it does not fire). Pushed by the AlarmAwayController."""

    # "Via da antifurto" -> sensor.via_da_antifurto
    _attr_has_entity_name = True
    _attr_name = "Via da antifurto"
    _attr_icon = "mdi:shield-home-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, coordinator, entry) -> None:
        self._coordinator = coordinator
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_alarm_away_status"

    @property
    def _view(self) -> dict:
        ctl = getattr(self._coordinator, "alarm_away", None)
        return getattr(ctl, "view", None) or {}

    async def async_added_to_hass(self) -> None:
        from .away import alarm_signal

        self.async_on_remove(async_dispatcher_connect(
            self.hass, alarm_signal(self._entry), self.async_write_ha_state))

    @property
    def native_value(self) -> str | None:
        return self._view.get("status", "inattivo")

    @property
    def extra_state_attributes(self) -> dict:
        v = dict(self._view)
        v.pop("status", None)
        for key in ("armed_since", "fire_at"):
            if isinstance(v.get(key), datetime):
                v[key] = dt_util.as_local(v[key]).isoformat()
        return v


class LaundrySensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """v0.97.0: what the laundry controller is doing with the vasistas —
    chiuso / pausa / ricambio / aperto_a_mano / fuori_umido / pioggia /
    stanza_fredda / sensori_ko / vasistas_ignoto / spento."""

    # "Lavanderia asciugatura" -> sensor.lavanderia_asciugatura
    _attr_has_entity_name = True
    _attr_name = "Lavanderia asciugatura"
    _attr_icon = "mdi:tshirt-crew-outline"
    _unrecorded_attributes = frozenset({
        "room_temp", "room_rh", "outdoor_temp", "outdoor_rh", "ah_room",
        "ah_outdoor", "rh_start", "rh_stop", "cold", "raining",
    })

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_laundry_status"

    @property
    def _v(self) -> dict:
        laundry = getattr(self.coordinator, "laundry", None)
        return getattr(laundry, "view", None) or {}

    @property
    def native_value(self) -> str | None:
        return self._v.get("reason")

    @property
    def extra_state_attributes(self) -> dict:
        v = dict(self._v)
        v.pop("reason", None)
        return v


def _gym_view(coordinator) -> dict:
    gym = getattr(coordinator, "gym", None)
    return getattr(gym, "view", None) or {}


class _GymSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """Base for the palestra damp sensors (v0.90.0)."""

    _attr_has_entity_name = True
    _kind = ""

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_gym_damp_{self._kind}"

    @property
    def _v(self) -> dict:
        return _gym_view(self.coordinator)


class GymDampSensor(_GymSensor):
    """State = why the dehumidifier / split do what they do (Italian reason):
    asciutto / deumidifica / split_dry / split_dry+deumidificatore /
    split_occupato / sensore_ripiego / sensori_ko / manuale / disattivo."""

    # "HVAC palestra umidità" -> sensor.hvac_palestra_umidita
    _attr_name = "HVAC palestra umidità"
    _attr_icon = "mdi:water-percent"
    _kind = "status"
    _unrecorded_attributes = frozenset({
        "rh_palestra", "rh_bagno", "rh_fallback", "rh_ctrl", "dewpoint_palestra",
        "dewpoint_bagno", "dewpoint_outdoor", "dehum_power", "stage2_since",
        "blind_since",
    })

    def _conceded(self) -> bool:
        engine = getattr(self.coordinator, "engine", None)
        decisions = getattr(engine, "lever_decisions", None) or {}
        return (decisions.get(power_lever(GYM_DEHUM_SWITCH)) or {}).get("note") == "override"

    @property
    def native_value(self) -> str | None:
        v = self._v
        if v.get("enabled") and self._conceded():
            return "manuale"
        return v.get("reason")

    @property
    def extra_state_attributes(self) -> dict:
        v = dict(self._v)
        v.pop("reason", None)
        split = getattr(self.coordinator, "engine", None)
        heads = (getattr(split, "split_view", None) or {}).get("heads") or {}
        v["split_mode"] = (heads.get("palestra") or {}).get("mode")
        return v


class GymDampRhSensor(_GymSensor):
    """The controlling RH (max of the KNX pair, else the UP Sense) — MEASUREMENT."""

    _attr_name = "Palestra umidità di controllo"
    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0
    _kind = "rh_ctrl"

    @property
    def native_value(self) -> float | None:
        return self._v.get("rh_ctrl")


class GymDewPointSensor(_GymSensor):
    """Palestra dew point (KNX RH + KNX temperature) — MEASUREMENT, so the
    statistics survive the 7-day recorder: RH alone is temperature-confounded."""

    _attr_name = "Palestra punto di rugiada"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _kind = "dewpoint"

    @property
    def native_value(self) -> float | None:
        return self._v.get("dewpoint_palestra")


def _cellar_view(coordinator) -> dict:
    split = getattr(coordinator, "split", None)
    return getattr(split, "cellar_view", None) or {}


class _CellarSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """Base for the wine-cellar sensors (v0.87.0)."""

    _attr_has_entity_name = True
    _kind = ""
    _label = ""

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_name = f"Cantina vini {self._label}"
        self._attr_unique_id = f"{entry.entry_id}_cellar_{self._kind}"

    @property
    def _v(self) -> dict:
        return _cellar_view(self.coordinator)


class CellarStatusSensor(_CellarSensor):
    """ok / calda / fredda / umida / secca / sconosciuta + the season window,
    what the split is told and why."""

    _attr_icon = "mdi:glass-wine"
    _kind = "status"
    _label = "stato"
    _unrecorded_attributes = frozenset({
        "temp", "humidity", "raw_temp", "raw_humidity", "sample_at",
    })

    @property
    def native_value(self) -> str | None:
        return self._v.get("status")

    @property
    def extra_state_attributes(self) -> dict:
        v = dict(self._v)
        v.pop("status", None)
        return v


class CellarTempSensor(_CellarSensor):
    """Cellar temperature on mixed air (fan running) — MEASUREMENT."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _kind = "temp"
    _label = "temperatura"

    @property
    def native_value(self) -> float | None:
        return self._v.get("temp")


class CellarHumiditySensor(_CellarSensor):
    """Cellar relative humidity on mixed air — MEASUREMENT."""

    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0
    _kind = "humidity"
    _label = "umidità"

    @property
    def native_value(self) -> float | None:
        return self._v.get("humidity")


def _vmc_view(coordinator, group: str) -> dict:
    vmc = getattr(coordinator, "vmc", None)
    return (getattr(vmc, "view", None) or {}).get(group) or {}


class _VmcSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """Base for the per-ventilation-unit sensors (v0.86.0)."""

    _attr_has_entity_name = True
    _kind = ""
    _label = ""

    def __init__(self, coordinator, entry, group: str) -> None:
        super().__init__(coordinator)
        self._group = group
        self._attr_name = f"{VMC_GROUPS[group]['name']} {self._label}"
        self._attr_unique_id = f"{entry.entry_id}_vmc_{group}_{self._kind}"

    @property
    def _v(self) -> dict:
        return _vmc_view(self.coordinator, self._group)


class VmcStatusSensor(_VmcSensor):
    """Why the unit runs as it does: base / deumidifica / lavaggio_silenzioso /
    umido_fuori / ... plus the full humidity + recovery picture."""

    _attr_icon = "mdi:hvac"
    _kind = "status"
    _label = "stato"
    # the readings already have their own MEASUREMENT sensors: don't write a
    # recorder row every time a temperature ticks
    _unrecorded_attributes = frozenset({
        "outdoor_air", "supply_air", "extract_air", "recovery_efficiency",
        "fan_pct", "room_ah", "outdoor_ah", "rooms_rh",
    })

    @property
    def native_value(self) -> str | None:
        return self._v.get("reason")

    @property
    def extra_state_attributes(self) -> dict:
        v = dict(self._v)
        v.pop("reason", None)
        eff = v.get("recovery_efficiency")
        if eff is not None:
            v["recovery_efficiency"] = round(eff, 2)
        return v


class VmcRecoverySensor(_VmcSensor):
    """Heat-recovery temperature efficiency (supply-out)/(extract-out), %."""

    _attr_icon = "mdi:heat-wave"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0
    _kind = "recovery"
    _label = "recupero calore"

    @property
    def native_value(self) -> int | None:
        eff = self._v.get("recovery_efficiency")
        return round(eff * 100.0) if eff is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "bypass": self._v.get("bypass"),
            "outdoor_probe_trusted": self._v.get("outdoor_probe_trusted"),
        }


class VmcAirTempSensor(_VmcSensor):
    """The unit's own air temperature, held across Smarty blips (MEASUREMENT)."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator, entry, group: str, kind: str, label: str) -> None:
        self._kind = kind
        self._label = label
        super().__init__(coordinator, entry, group)

    @property
    def native_value(self) -> float | None:
        return self._v.get(self._kind)


def _winter_view(coordinator) -> dict:
    engine = getattr(coordinator, "engine", None)
    return getattr(engine, "winter_view", None) or {}


class WinterRoomSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """v0.80.0: the room's radiant model (winter). State = minutes until the
    room reaches its comfort target with the floor heating (0 = already there,
    unknown = unreachable/no data). Attributes: learned a / k_h / lag + counts."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:heating-coil"
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator, entry, zone_id: str, zone: dict) -> None:
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._attr_name = f"{zone['name']} inverno"
        self._attr_unique_id = f"{entry.entry_id}_winter_{zone_id}"

    @property
    def native_value(self) -> float | None:
        v = _winter_view(self.coordinator).get(self._zone_id)
        if not v or v.get("recovery_min") is None:
            return None
        return round(v["recovery_min"])

    @property
    def extra_state_attributes(self) -> dict:
        v = dict(_winter_view(self.coordinator).get(self._zone_id) or {})
        v.pop("name", None)
        return v


class HouseHeatUpSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """v0.80.0: "tempo per portare in temperatura la casa" — minutes until the
    SLOWEST heated room reaches its comfort target from where it is now (winter
    radiant model; rooms window-paused / disabled are left out)."""

    _attr_has_entity_name = True
    _attr_name = "Tempo riscaldamento"
    _attr_icon = "mdi:home-clock"
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_house_heat_up"

    def _rooms(self) -> list[tuple[str, dict]]:
        return [
            (z, v) for z, v in _winter_view(self.coordinator).items()
            if v.get("enabled")
        ]

    @property
    def native_value(self) -> float | None:
        mins = [v["recovery_min"] for _, v in self._rooms()
                if v.get("recovery_min") is not None]
        return round(max(mins)) if mins else None

    @property
    def extra_state_attributes(self) -> dict:
        rooms = self._rooms()
        known = [(z, v) for z, v in rooms if v.get("recovery_min") is not None]
        slowest = max(known, key=lambda zv: zv[1]["recovery_min"], default=None)
        return {
            "slowest_room": slowest[1]["name"] if slowest else None,
            "rooms": {
                v["name"]: (None if v.get("recovery_min") is None
                            else round(v["recovery_min"]))
                for _, v in rooms
            },
            "unknown_rooms": [v["name"] for _, v in rooms
                              if v.get("recovery_min") is None],
            "model_confidence": round(
                sum(v["confidence"] for _, v in rooms) / len(rooms), 2
            ) if rooms else None,
        }


class WinterSetbackAdviceSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """v0.81.0 W2 "quanto posso abbassare": for the return ETA set on the
    return-date + daypart entities — state = how far the house actually drops
    below Casa (°C) holding the deepest allowed setback, while still having every
    heated room back at its target by the ETA; attributes = when the pre-heat
    starts, per-room lowest temperature, degree-hours saved. With switch.return_precond + return_armed it is also
    EXECUTED (W3); otherwise advisory."""

    _attr_has_entity_name = True
    _attr_name = "Riduzione consigliata"
    _attr_icon = "mdi:thermometer-chevron-down"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1
    _unrecorded_attributes = frozenset({"rooms"})

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_winter_setback_advice"

    @property
    def _advice(self):
        return getattr(getattr(self.coordinator, "engine", None), "winter_advice", None)

    @property
    def native_value(self) -> float | None:
        a = self._advice
        return a.drop if a is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        a = self._advice
        if a is None:
            return {"reason": "nessun rientro impostato (data + fascia) o non inverno"}
        engine = getattr(self.coordinator, "engine", None)
        ar = getattr(engine, "away_return", None)
        return {
            "eta": a.eta.isoformat(),
            # v0.85.0: what the thermostats get (held, quantised) vs the
            # deepest the plan would allow.
            "setback_depth_applied": (
                ar.written_depth if getattr(ar, "written_depth", None) is not None
                else a.setpoint_depth
            ),
            "setback_depth_max": a.depth,
            "hours_away": a.hours,
            "outdoor_used": a.outdoor,
            "preheat_start": dt_util.as_local(a.start).isoformat(),
            # v0.89.0: `preheat_start` is the live optimum start; this is the
            # coast-then-recover prediction it replaced.
            "preheat_start_planned": (
                dt_util.as_local(a.planned_start).isoformat()
                if a.planned_start is not None else None
            ),
            "preheat_hold_until": (
                dt_util.as_local(ar.hold_until).isoformat()
                if getattr(ar, "hold_until", None) is not None else None
            ),
            "limiting_room": a.limiting_room,
            "preheat_start_capped": a.capped,
            "key_rooms": [p.name for p in a.rooms if p.key],
            "saved_degree_hours": a.saved_dh,
            "executing": getattr(ar, "decision", None),
            "rooms": [
                {"room": p.name, "target": p.target, "setback": p.setback,
                 "start": dt_util.as_local(p.start).isoformat(),
                 "temp_at_start": p.temp_at_start,
                 "saved_dh": p.saved_dh, "key": p.key,
                 "plannable": p.plannable}
                for p in a.rooms
            ],
        }


class PvHeatSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """v0.81.0 W4: PV heating status (active / idle / off) + why + rooms."""

    _attr_has_entity_name = True
    _attr_name = "Riscaldamento FV"
    _attr_icon = "mdi:solar-power-variant"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_pv_heat_status"

    @property
    def _ctrl(self):
        engine = getattr(self.coordinator, "engine", None)
        for c in getattr(engine, "controllers", ()):
            if type(c).__name__ == "PvHeatController":
                return c
        return None

    @property
    def native_value(self) -> str | None:
        c = self._ctrl
        if c is None:
            return None
        if c.state.reason == "off":
            return "off"
        return "active" if c.state.active else "idle"

    @property
    def extra_state_attributes(self) -> dict:
        c = self._ctrl
        if c is None:
            return {}
        return {
            "reason": c.state.reason,
            "since": c.state.since.isoformat() if c.state.since else None,
            "rooms_heating": list(c.rooms),
            "battery_soc": _num_state(self.hass, CONDOMINIO_BATTERY_SOC),
            "grid_power_w": _num_state(self.hass, CONDOMINIO_GRID_POWER),
            "battery_power_w": _num_state(self.hass, CONDOMINIO_BATTERY_POWER),
        }


class RoomExplainSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """v0.75.0: who is driving this room, toward what, and what the valve and
    fan are actually doing — state code + an Italian `explanation`."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:comment-question-outline"
    # The sentence and live numbers change every cycle: keep them out of the
    # recorder (the telemetry sensors carry the numbers in long-term stats);
    # the STATE (who drives the room) is what history should keep.
    _unrecorded_attributes = frozenset({
        "explanation", "temperature", "setpoint", "setpoint_target",
        "valve_open", "valve_duty_1h", "valve_strokes_1h", "fan_delivered",
        "model_reasons", "manual_levers",
    })

    def __init__(self, coordinator, entry, zone_id: str, zone: dict) -> None:
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._attr_name = f"{zone['name']} stato HVAC"
        self._attr_unique_id = f"{entry.entry_id}_{zone_id}_explain"

    @property
    def _explain(self):
        engine = getattr(self.coordinator, "engine", None)
        return engine.explain(self._zone_id) if engine is not None else None

    @property
    def native_value(self) -> str | None:
        e = self._explain
        return e.state if e is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        e = self._explain
        if e is None:
            return {}
        return {**e.attributes, "explanation": e.sentence}


def _unit(coordinator, zone_id: str):
    engine = getattr(coordinator, "engine", None)
    telemetry = getattr(engine, "telemetry", None)
    return telemetry.get(zone_id) if telemetry is not None else None


class _UnitTelemetrySensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """Base for the per-unit telemetry sensors (v0.71.0)."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _kind = ""
    _label = ""

    def __init__(self, coordinator, entry, zone_id: str) -> None:
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._attr_name = f"{ZONES[zone_id]['name']} {self._label}"
        self._attr_unique_id = f"{entry.entry_id}_{zone_id}_{self._kind}"

    @property
    def _t(self):
        return _unit(self.coordinator, self._zone_id)


class UnitValveDutySensor(_UnitTelemetrySensor):
    """% of the last 60 min this unit's EV FAN valve was OPEN (time-weighted)."""

    _attr_icon = "mdi:valve"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 0
    _unrecorded_attributes = frozenset({"observed_minutes"})
    _kind = "valve_duty"
    _label = "valve duty"

    @property
    def native_value(self) -> int | None:
        t = self._t
        if t is None or t.valve_duty is None:
            return None
        # whole % — a 0.1 % step would write a recorder row every cycle
        return round(t.valve_duty * 100.0)

    @property
    def extra_state_attributes(self) -> dict:
        t = self._t
        return {
            "valve_open": t.valve_open if t else None,
            "window_minutes": 60,
            "observed_minutes": round(t.observed_s / 60.0, 1) if t else 0.0,
        }


class UnitValveStrokesSensor(_UnitTelemetrySensor):
    """CLOSED→OPEN valve edges in the last 60 min (bang-bang / chatter)."""

    _attr_icon = "mdi:swap-vertical"
    _attr_native_unit_of_measurement = "strokes/h"
    _kind = "valve_strokes"
    _label = "valve strokes"

    @property
    def native_value(self) -> int | None:
        t = self._t
        if t is None or t.observed_s <= 0:
            return None
        return t.valve_strokes


class UnitFanDeliveredSensor(_UnitTelemetrySensor):
    """Airflow actually delivered by the fan (0 when its ON/OFF object is OFF)."""

    _attr_icon = "mdi:fan"
    _attr_native_unit_of_measurement = PERCENTAGE
    _kind = "fan_delivered"
    _label = "fan delivered"

    @property
    def native_value(self) -> int | None:
        t = self._t
        return t.fan_delivered if t is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        t = self._t
        engine = getattr(self.coordinator, "engine", None)
        fan = UNIT_FANS[self._zone_id]
        owners = getattr(engine, "fan_owners", {}) or {}
        if t is None:
            mode = None
        elif t.fan_delivered == 0 and t.manuale_on is False:
            mode = "off"
        elif t.manuale_on:
            mode = "manual"
        elif t.manuale_on is False:
            mode = "auto"
        else:
            mode = None
        return {
            "fan": fan,
            "mode": mode,
            "manuale_on": t.manuale_on if t else None,
            "owner": owners.get(fan, "knx_auto" if mode == "auto" else None),
        }


class LivingRoomGovernorSensor(
    CoordinatorEntity[VillaHvacCoordinator], SensorEntity
):
    """Italian explanation surface for the living-room steady governor."""

    _attr_has_entity_name = True
    _attr_name = "HVAC room living room"
    _attr_icon = "mdi:sofa-outline"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_hvac_room_living_room"

    @property
    def _view(self) -> dict:
        governor = getattr(self.coordinator, "governor", None)
        return getattr(governor, "view", {})

    @property
    def native_value(self) -> str:
        return str(self._view.get("state", "NATIVE")).lower()

    def _sentence(self) -> str:
        view = self._view
        state = view.get("state", "NATIVE")
        target = view.get("target")
        actual = view.get("actual")
        fan = view.get("proposed_fan")
        context = view.get("house_context", "-")
        reason = view.get("reason") or "nessuna azione"
        duty = view.get("valve_duty")
        duty_text = f"{duty * 100:.0f}%" if isinstance(duty, (int, float)) else "-"
        return (
            f"Salotto {state.lower()}: obiettivo {target if target is not None else '-'} °C, "
            f"reale {actual if actual is not None else '-'} °C, "
            f"ventola proposta {fan if fan is not None else '-'}%, "
            f"valvola {duty_text} negli ultimi 45 minuti, contesto {context}; {reason}"
        )

    @property
    def extra_state_attributes(self) -> dict:
        view = dict(self._view)
        next_eval = view.get("next_evaluation")
        if isinstance(next_eval, datetime):
            view["next_evaluation"] = next_eval.isoformat()
        view["explanation"] = self._sentence()
        return view


def _num_state(hass: HomeAssistant, entity_id: str) -> float | None:
    s = hass.states.get(entity_id)
    if s is None or s.state in ("unavailable", "unknown"):
        return None
    try:
        return float(s.state)
    except (TypeError, ValueError):
        return None


class CoolingDemandZonesSensor(
    CoordinatorEntity[VillaHvacCoordinator], SensorEntity
):
    """Number of fancoil units currently calling for cooling (EV FAN valve OPEN).

    v0.71.0: was "fancoil fan > 0", which is NOT demand (fans run in AUTO with
    the valve closed); the fan count is kept as the `fans_running` attribute."""

    _attr_has_entity_name = True
    _attr_name = "Cooling demand zones"
    _attr_icon = "mdi:snowflake-thermometer"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "zones"

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_cooling_demand_zones"

    @property
    def native_value(self) -> int | None:
        return self.coordinator.data.get("valves_open_count")

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        return {
            "zones": data.get("valves_open"),
            "fans_running": data.get("cooling_zones"),
            "consenso_freddo": data.get("consenso_freddo"),
            "consenso_caldo": data.get("consenso_caldo"),
        }


class CoolingRuntimeSensor(CoordinatorEntity[VillaHvacCoordinator], RestoreSensor):
    """#6 KPI: accumulated PdC cooling-compressor run-time (consenso_freddo on).

    The efficiency baseline #9 duty-cycling is judged against: fewer/longer runs
    = better. total_increasing so HA statistics derive per-day/week run-hours;
    restored across restarts so the total stays monotonic. `cycles` (compressor
    starts) is since-restart only — a secondary short-cycling hint.
    """

    _attr_has_entity_name = True
    _attr_name = "Cooling compressor runtime"
    _attr_icon = "mdi:timer-cog-outline"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_suggested_display_precision = 2

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_cooling_runtime"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            try:
                self.coordinator.seed_runtime_base(float(last.native_value))
            except (TypeError, ValueError):
                pass

    @property
    def native_value(self) -> float:
        return round(self.coordinator.cool_runtime_hours, 3)

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        return {
            "compressor_calling": data.get("consenso_freddo"),
            "cooling_zones_now": data.get("cooling_zone_count"),
            "cycles_since_restart": self.coordinator.cool_cycles,
        }


class CoolingStartsSensor(CoordinatorEntity[VillaHvacCoordinator], RestoreSensor):
    """v0.71.0 KPI: compressor starts (consenso_freddo off→on), restored across
    restarts so it is a monotonic total — HA statistics give starts/day, the
    short-cycling signal #9 is judged against (fewer, longer runs = better)."""

    _attr_has_entity_name = True
    _attr_name = "Cooling compressor starts"
    _attr_icon = "mdi:counter"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "starts"

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_cooling_starts"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            try:
                self.coordinator.seed_cycles_base(float(last.native_value))
            except (TypeError, ValueError):
                pass

    @property
    def native_value(self) -> int:
        return self.coordinator.cool_starts_total


class HeatingRuntimeSensor(CoordinatorEntity[VillaHvacCoordinator], RestoreSensor):
    """v0.98.0 KPI: accumulated HEATING-call run-time (consenso_caldo on).

    Same accumulator as the cooling one. total_increasing + restored, so HA
    long-term statistics keep hours/day for the whole season (the binary_sensor
    itself only has ~7 days of recorder history)."""

    _attr_has_entity_name = True
    _attr_name = "Heating call runtime"
    _attr_icon = "mdi:timer-cog-outline"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_suggested_display_precision = 2

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_heating_runtime"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            try:
                self.coordinator.seed_heat_runtime_base(float(last.native_value))
            except (TypeError, ValueError):
                pass

    @property
    def native_value(self) -> float:
        return round(self.coordinator.heat_runtime_hours, 3)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "heating_calling": self.coordinator.data.get("consenso_caldo"),
            "cycles_since_restart": self.coordinator.heat_cycles,
        }


class HeatingStartsSensor(CoordinatorEntity[VillaHvacCoordinator], RestoreSensor):
    """v0.98.0 KPI: heating-call starts (consenso_caldo off→on), restored so it
    is a monotonic total — HA statistics give starts/day."""

    _attr_has_entity_name = True
    _attr_name = "Heating call starts"
    _attr_icon = "mdi:counter"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "starts"

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_heating_starts"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            try:
                self.coordinator.seed_heat_cycles_base(float(last.native_value))
            except (TypeError, ValueError):
                pass

    @property
    def native_value(self) -> int:
        return self.coordinator.heat_starts_total


class CoolingRuntimeModelSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """v0.73.0 house-level model: expected compressor run-hours for TODAY's
    weather so far (β0·day_fraction + β1·CDH + β2·solar), fitted on occupied
    summer days. Attributes carry the fit, today's actuals, the last closed day
    with its residual, and the mean EXCESS run-hours of recovery days (the first
    present day after a Via/Vacanza) — the measured cost of a deep setback."""

    _attr_has_entity_name = True
    _attr_name = "Cooling runtime model"
    _attr_icon = "mdi:chart-timeline-variant"
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _unrecorded_attributes = frozenset({
        "recent_days", "today_actual_h", "today_cdh", "today_solar_kwh",
    })

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_cooling_runtime_model"

    @property
    def _model(self):
        engine = getattr(self.coordinator, "engine", None)
        return getattr(engine, "house_model", None)

    @property
    def native_value(self) -> float | None:
        m = self._model
        fit = m.fit() if m is not None else None
        if fit is None or m.today is None:
            return None
        frac = min(1.0, m.today.observed_s / 86400.0)
        return round(fit.predict(m.today.cdh, m.today.solar_kwh, frac), 1)

    @property
    def extra_state_attributes(self) -> dict:
        m = self._model
        if m is None:
            return {}
        fit = m.fit()
        last = m.rows[-1] if m.rows else None
        attrs: dict = {
            "fit_days": fit.n if fit else 0,
            "r2": round(fit.r2, 3) if fit else None,
            "beta_base_h": round(fit.beta[0], 3) if fit else None,
            "beta_per_cdh": round(fit.beta[1], 4) if fit else None,
            "beta_per_solar_kwh": round(fit.beta[2], 4) if fit else None,
            "today_actual_h": round(m.today.runtime_h, 2) if m.today else None,
            "today_cdh": round(m.today.cdh, 1) if m.today else None,
            "today_solar_kwh": round(m.today.solar_kwh, 2) if m.today else None,
            "recovery_excess_h": (
                round(x, 2) if (x := m.recovery_excess(fit)) is not None else None
            ),
            "recent_days": [
                {
                    "day": r.day, "runtime_h": r.runtime_h, "cdh": r.cdh,
                    "solar_kwh": r.solar_kwh, "absent": r.absent,
                    "recovery": r.recovery,
                    "predicted_h": round(fit.predict(r.cdh, r.solar_kwh), 2)
                    if fit else None,
                }
                for r in m.rows[-14:]
            ],
        }
        if last is not None:
            attrs["last_day"] = last.day
            attrs["last_day_actual_h"] = last.runtime_h
            if fit is not None:
                attrs["last_day_residual_h"] = round(
                    last.runtime_h - fit.predict(last.cdh, last.solar_kwh), 2
                )
        return attrs


class ZoneTemperatureSensor(
    CoordinatorEntity[VillaHvacCoordinator], SensorEntity
):
    """Fused current temperature for a zone (#1).

    Thermostat-primary: reads the zone's `sensor.clima_*` twin, falling back to
    the climate's `current_temperature` when the primary is missing or stale.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        coordinator: VillaHvacCoordinator,
        entry: VillaHvacConfigEntry,
        zone_id: str,
        zone: dict,
    ) -> None:
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._attr_name = f"{zone['name']} temperature"
        self._attr_unique_id = f"{entry.entry_id}_{zone_id}_temperature"

    @property
    def _zone_data(self) -> dict:
        return (self.coordinator.data.get("zone_temps") or {}).get(self._zone_id) or {}

    @property
    def native_value(self) -> float | None:
        return self._zone_data.get("value")

    @property
    def available(self) -> bool:
        return super().available and self._zone_data.get("value") is not None

    @property
    def extra_state_attributes(self) -> dict:
        data = self._zone_data
        return {
            "source": data.get("source"),
            "sensor_raw": data.get("sensor_raw"),
            "climate_raw": data.get("climate_raw"),
        }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _minutes(value: timedelta | None) -> float | None:
    return round(value.total_seconds() / 60, 1) if value is not None else None


def _center_schedule_attr(sched) -> dict | None:
    """Serialize the F4c unified band-center reference schedule for the sensor
    (PLAN-ONLY). None when no schedule was built this cycle."""
    if sched is None:
        return None
    return {
        "created_at": _iso(sched.created_at),
        "horizon_minutes": _minutes(sched.horizon),
        "solar_domain": sched.solar_domain,
        "house_blocco": sched.house_blocco,
        "house_run_minutes": _minutes(sched.house_run),
        "house_rest_minutes": _minutes(sched.house_rest),
        "return_lead_minutes": _minutes(sched.return_lead),
        "zones": {
            zid: {
                "eligible": zs.eligible,
                "precool_depth": zs.precool_depth,
                "precool_start_min": zs.precool_start_min,
                "points": [
                    {"min": p.minute, "center": p.center, "source": p.source}
                    for p in zs.points
                ],
            }
            for zid, zs in sched.zones.items()
        },
    }


# Icon per plan regime (the sensor state) — keeps the dashboard chip legible.
_PLAN_ICONS = {
    "pre_cool": "mdi:snowflake-alert",
    "peak_run": "mdi:weather-sunny-alert",
    "duty_rest": "mdi:pause-circle-outline",
    "cooling": "mdi:snowflake",
    "free_cool": "mdi:weather-windy",
    "heating": "mdi:fire",
    "idle": "mdi:hvac",
}


class HvacPlanSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """The organism's next-12h PLAN (#11), projected from the engine each cycle.

    State = the current regime (pre_cool / peak_run / duty_rest / cooling /
    free_cool / heating / idle). Attributes carry the forecast curve + peak, the
    duty run/rest windows, per-zone planned setpoints, and the shading covers, so
    a dashboard timeline card can render the 12h intent. Computed even while the
    supervisor is deploy-dark, so the plan is visible before actuation lights up.
    """

    _attr_has_entity_name = True
    _attr_name = "HVAC plan"
    # Recorder-exclude the heavy, every-30s attributes so they don't bloat the DB
    # (the 12h per-room trajectories + the forecast curve + per-zone lists).
    _unrecorded_attributes = frozenset(
        {"room_plans", "forecast", "zones", "covers_closing", "per_zone",
         "center_compositions", "center_schedule", "feature_graph"}
    )

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_hvac_plan"

    @property
    def _plan(self) -> PlanView | None:
        engine = getattr(self.coordinator, "engine", None)
        return engine.plan_view if engine is not None else None

    @property
    def native_value(self) -> str | None:
        plan = self._plan
        return plan.summary if plan is not None else None

    @property
    def icon(self) -> str:
        plan = self._plan
        return _PLAN_ICONS.get(plan.summary if plan else "", "mdi:calendar-clock")

    @property
    def extra_state_attributes(self) -> dict:
        plan = self._plan
        if plan is None:
            return {}
        engine = getattr(self.coordinator, "engine", None)
        peak_at = None
        if plan.peak_eta is not None:
            peak_at = _iso(dt_util.utcnow() + plan.peak_eta)
        rest_starts = None
        if plan.stint_start is not None and plan.stint_cap is not None:
            rest_starts = _iso(plan.stint_start + plan.stint_cap)
        return {
            "supervisor_on": bool(getattr(engine, "enabled", False)),
            "stale_temp_leaders": list(getattr(engine, "stale_temp_leaders", [])),
            "regime": plan.regime,
            "g_house": plan.g_house,
            "k_house": plan.k_house,
            "load_ratio": plan.load_ratio,
            "solar_model": plan.solar_model,
            "solar_domain": plan.solar_domain,
            "center_compositions": plan.center_compositions,
            "center_schedule": _center_schedule_attr(plan.center_schedule),
            "season": plan.season,
            "house_mode": plan.house_mode,
            "cooling": plan.cooling,
            "free_cool": plan.free_cool,
            "windows_open": list(plan.windows_open),
            "precool": plan.precool,
            "at_peak": plan.at_peak,
            "forecast_peak": plan.forecast_peak,
            "peak_eta_minutes": _minutes(plan.peak_eta),
            "peak_at": peak_at,
            "house_setpoint": plan.house_setpoint,
            "effective_setpoint": plan.effective_setpoint,
            "precool_setpoint": plan.precool_setpoint,
            "duty_enabled": plan.duty_enabled,
            "in_cooloff": plan.in_cooloff,
            "cooloff_until": _iso(plan.cooloff_until),
            "stint_start": _iso(plan.stint_start),
            "stint_elapsed_minutes": _minutes(plan.stint_elapsed),
            "stint_cap_minutes": _minutes(plan.stint_cap),
            "rest_starts": rest_starts,
            "blocco": plan.blocco,
            "blocco_desired": plan.blocco_desired,
            "covers_closing": list(plan.covers_closing),
            "feature_graph": [
                {
                    "feature": f.feature,
                    "enabled": f.enabled,
                    "active": f.active,
                    "inert_reason": f.inert_reason,
                }
                for f in plan.feature_graph
            ],
            "forecast": [
                {"datetime": _iso(when), "temperature": temp}
                for when, temp in plan.forecast
            ],
            "room_plans": [
                {
                    "zone": tr.zone_id,
                    "precool_depth": tr.precool_depth,
                    "precool_start_min": tr.precool_start_min,
                    "peak_breach": tr.peak_breach,
                    "max_temp": tr.max_temp,
                    "points": [
                        {"min": p.minute, "temp": p.temp, "setpoint": p.setpoint,
                         "fan": p.fan, "phase": p.phase, "saturated": p.saturated}
                        for p in tr.points
                    ],
                }
                for tr in plan.room_trajectories
            ],
            "zones": [
                {
                    "zone": z.zone_id,
                    "name": z.name,
                    "temperature": z.temp,
                    "target": z.target,
                    "demand": z.demand,
                    "enabled": z.enabled,
                    "paused": z.paused,
                }
                for z in plan.zones
            ],
        }


class HvacModelSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """F2 diagnostic: the learned per-room thermal model.

    State = the current heat-gain rate G (°C/h) from the blended model; attributes
    expose the learned {a,b,c,k} and the confidences so you can watch each room's
    model converge before it ever feeds control.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:chart-bell-curve-cumulative"
    _attr_native_unit_of_measurement = "°C/h"
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        coordinator: VillaHvacCoordinator,
        entry: VillaHvacConfigEntry,
        zone_id: str,
        zone: dict,
    ) -> None:
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._attr_name = f"{zone['name']} model"
        self._attr_unique_id = f"{entry.entry_id}_hvac_model_{zone_id}"

    @property
    def _model(self):
        engine = getattr(self.coordinator, "engine", None)
        thermal = getattr(engine, "thermal", None)
        return thermal.model_for(self._zone_id) if thermal is not None else None

    @property
    def _temp(self) -> float | None:
        return (self.coordinator.data.get("zone_temps") or {}).get(self._zone_id, {}).get("value")

    @property
    def native_value(self) -> float | None:
        m = self._model
        if m is None:
            return None
        outdoor = _num_state(self.hass, OUTDOOR_TEMP)
        if outdoor is None:
            outdoor = _num_state(self.hass, OUTDOOR_TEMP_FALLBACK)
        # STORY_SEFF §6 row 11: G is computed with the SAME solar value control
        # consumes (the zone's control-facing S_eff; == GHI while the flag is
        # dark) — the sensor state and the live fan sizing must never disagree.
        engine = getattr(self.coordinator, "engine", None)
        solar = getattr(engine, "last_s_eff_active", {}).get(self._zone_id)
        if solar is None:
            solar = _num_state(self.hass, SOLAR_RADIATION)
        return round(
            cooling_load(self._temp, outdoor, solar, a=m.a, b=m.b, c=m.c),
            3,
        )

    @property
    def extra_state_attributes(self) -> dict:
        m = self._model
        if m is None:
            return {}
        engine = getattr(self.coordinator, "engine", None)
        thermal = getattr(engine, "thermal", None)
        abc_conf, k_conf = thermal.confidence(self._zone_id) if thermal else (0.0, 0.0)
        return {
            "a_outdoor": round(m.a, 5),
            "b_solar": round(m.b, 6),
            "c_base": round(m.c, 4),
            "k_capacity": round(m.k, 4),
            "abc_confidence": round(abc_conf, 3),
            "k_confidence": round(k_conf, 3),
            "passive_updates": m.n,
            "capacity_updates": m.n_k,
            # D1: solar excitation of b + whether the planner may trust this room.
            "solar_excitation": round(thermal.solar_excitation(self._zone_id), 1)
            if thermal else 0.0,
            "abc_identified": thermal.abc_identified(self._zone_id) if thermal else False,
            "planner_eligible": thermal.planner_eligible(self._zone_id)
            if thermal else False,
            **_validity_attributes(thermal, self._zone_id),
            **_s_eff_attributes(engine, self._zone_id),
        }


class ReturnPlanSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """#8 diagnostic: the return-home state (off / waiting / precond) + the plan.

    State = the AwayReturnController's decision (or `off`). Attributes expose the
    armed ETA, the computed lead time, and the pre-cond window start, so a
    dashboard module can show "Via — in attesa, pre-cond alle HH:MM".
    """

    _attr_has_entity_name = True
    _attr_name = "Return plan"
    _attr_icon = "mdi:home-clock-outline"

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_return_plan"

    @property
    def _ctrl(self):
        engine = getattr(self.coordinator, "engine", None)
        return getattr(engine, "away_return", None)

    @property
    def native_value(self) -> str:
        ctrl = self._ctrl
        return (ctrl.decision if ctrl and ctrl.decision else "off")

    @property
    def extra_state_attributes(self) -> dict:
        ctrl = self._ctrl
        rdate = return_date(self.hass, self._entry)
        lead_min = (
            round(ctrl.lead.total_seconds() / 60) if ctrl and ctrl.lead else None
        )
        eta = ctrl.eta if ctrl else None
        window_start = (
            (eta - ctrl.lead) if (eta is not None and ctrl and ctrl.lead) else None
        )
        return {
            "opt_in": return_precond_enabled(self.hass, self._entry),
            "armed": return_armed(self.hass, self._entry),
            "return_date": rdate.isoformat() if rdate else None,
            "daypart": return_daypart(self.hass, self._entry),
            "eta": eta.isoformat() if eta else None,
            "lead_minutes": lead_min,
            "precond_starts": window_start.isoformat() if window_start else None,
        }


class EnergyBiasSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """PV/energy-aware pre-cool diagnostic (F4c-lite).

    State = the current decision (bank / coast / hold / off). Attributes expose the
    effectiveness ranking, the daily solar-vs-consumption balance, the chosen floor,
    and the live Condominio energy signals (PdC load, battery SoC/power, grid) so a
    dashboard can show why the organism is banking or deferring right now.
    """

    _attr_has_entity_name = True
    _attr_name = "Energy bias"
    _attr_icon = "mdi:solar-power-variant"

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_energy_bias"

    @property
    def _decision(self):
        engine = getattr(self.coordinator, "engine", None)
        return getattr(engine, "_pv_decision", None)

    @property
    def native_value(self) -> str:
        d = self._decision
        return d.mode if d is not None else "off"

    @property
    def extra_state_attributes(self) -> dict:
        d = self._decision
        return {
            "solar_rich": d.solar_rich if d else None,
            "eff_now": round(d.eff_now, 3) if d else None,
            "eff_peak": round(d.eff_peak, 3) if d else None,
            "floor": d.floor if d else None,
            "reason": d.reason if d else None,
            "pv_kwh_remaining": _num_state(self.hass, CONDOMINIO_PV_REMAINING),
            "pdc_load_w": _num_state(self.hass, PDC_LOAD_POWER),
            "battery_soc": _num_state(self.hass, CONDOMINIO_BATTERY_SOC),
            "battery_power_w": _num_state(self.hass, CONDOMINIO_BATTERY_POWER),
            "grid_power_w": _num_state(self.hass, CONDOMINIO_GRID_POWER),
        }


# Reconcile notes that mean the engine has stepped OFF a lever it wants to drive —
# a human (or a lossy bus) is holding it. The sensor state counts these so a
# dashboard/alert can flag "the supervisor isn't in control of N levers".
_HELD_NOTES = frozenset({"override", "manual-hold"})


class HvacLeversSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """B2 diagnostic: the reconcile decision log (per-lever write arbiter state).

    State = how many levers are currently conceded to a manual override this cycle
    (0 = the supervisor is fully in control). Attributes expose, per lever, the
    reconcile note (write / reassert / reassert-hold / satisfied / transient /
    manual-hold / override / released), what we wanted vs what we read, the
    re-assert count, and any override-backoff expiry — the #1 documented robustness
    risk (manual override on a lossy KNX bus) made observable. Empty while the
    master switch is off (nothing actuates, so there are no decisions).
    """

    _attr_has_entity_name = True
    _attr_name = "HVAC levers"
    _attr_icon = "mdi:tune-vertical"
    _attr_native_unit_of_measurement = "levers"
    _unrecorded_attributes = frozenset({"levers"})

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_hvac_levers"

    @property
    def _decisions(self) -> dict[str, dict]:
        engine = getattr(self.coordinator, "engine", None)
        return dict(getattr(engine, "lever_decisions", {}) or {})

    @property
    def native_value(self) -> int:
        return sum(
            1 for d in self._decisions.values() if d.get("note") in _HELD_NOTES
        )

    @property
    def extra_state_attributes(self) -> dict:
        decisions = self._decisions
        levers = {
            lever: {
                "note": d.get("note"),
                "desired": d.get("desired"),
                "current": d.get("current"),
                "written": d.get("written"),
                "attempts": d.get("attempts"),
                "override_until": _iso(d.get("override_until")),
                "wrote": d.get("wrote"),
            }
            for lever, d in decisions.items()
        }
        return {
            "active_levers": len(decisions),
            "held": sorted(
                lever for lever, d in decisions.items()
                if d.get("note") in _HELD_NOTES
            ),
            "levers": levers,
        }


class HvacSplitSensor(CoordinatorEntity[VillaHvacCoordinator], SensorEntity):
    """#6 diagnostic: the split-AC trio's live observe view.

    State = the group's live refrigerant direction (`cool` / `heat` / `off` /
    `conflict`). `conflict` means a physically-unsatisfiable heat↔cool mix across
    the shared compressor — the Zennio KLIC-DD bus cannot flag this itself, so this
    sensor is the only place it surfaces. Attributes carry `enabled` (the opt-in),
    and per-head mode/setpoint/temperature/fan_mode. Computed every cycle, even
    while deploy-dark (P0 is observe-only — nothing actuates).
    """

    _attr_has_entity_name = True
    # "HVAC split" -> sensor.hvac_split, matching the hvac_* diagnostic family
    # (hvac_plan / hvac_levers / hvac_model_*) and distinct from switch.split_ac.
    _attr_name = "HVAC split"
    _attr_icon = "mdi:air-conditioner"
    _unrecorded_attributes = frozenset({"heads"})

    def __init__(
        self, coordinator: VillaHvacCoordinator, entry: VillaHvacConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_hvac_split"

    @property
    def _view(self) -> dict:
        engine = getattr(self.coordinator, "engine", None)
        return getattr(engine, "split_view", None) or {}

    @property
    def native_value(self) -> str | None:
        return self._view.get("direction")

    @property
    def extra_state_attributes(self) -> dict:
        view = self._view
        return {
            "enabled": view.get("enabled"),
            "conflict": view.get("conflict"),
            "group": view.get("group"),
            "heads": view.get("heads"),
        }
