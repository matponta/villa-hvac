"""Supervisor engine — the Home-Assistant-facing half of the organism (Phase A).

Builds the per-cycle `HouseState`, runs the priority policy stack, and applies
the merged result through the pure write-arbiter (`supervisor.reconcile`), one
lever at a time, idempotently. The control discipline itself is in
`supervisor.py` (pure, unit-tested); this module is the I/O shell: read state,
call services, gate on the master enable switch, and the fail-safe.

A2 wires the skeleton: the loop runs each coordinator tick but ships with an
empty policy list (no actuation) behind a master switch that defaults OFF
(deploy-dark). Policies are migrated in onto this loop in A3/A4.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
import logging
import math

from homeassistant.components.climate import (
    ATTR_CURRENT_TEMPERATURE,
    ATTR_FAN_MODE,
    ATTR_HVAC_MODE,
    ATTR_PRESET_MODE,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_FAN_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_PRESET_MODE,
    SERVICE_SET_TEMPERATURE,
)
from homeassistant.components.cover import (
    ATTR_CURRENT_POSITION,
    ATTR_POSITION,
    DOMAIN as COVER_DOMAIN,
    SERVICE_CLOSE_COVER,
    SERVICE_SET_COVER_POSITION,
)
from homeassistant.components.fan import (
    ATTR_PERCENTAGE,
    DOMAIN as FAN_DOMAIN,
    SERVICE_SET_PERCENTAGE,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_CLOSED,
    STATE_OFF,
    STATE_ON,
    STATE_OPEN,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CELLAR_FAN,
    CELLAR_ZONE,
    GYM_DEHUM_POWER,
    GYM_DOOR,
    GYM_DEHUM_SWITCH,
    GYM_RH_BAGNO,
    GYM_RH_FALLBACK,
    GYM_RH_PALESTRA,
    GYM_RH_STALE_MIN,
    GYM_UP_STALE,
    GYM_TEMP,
    OUTDOOR_DEWPOINT,
    CONDOMINIO_BATTERY_CAPACITY,
    CONDOMINIO_BATTERY_POWER,
    DEFAULT_RETURN_DAYPART_HOURS,
    DEFAULT_WINTER_SETBACK_FLOOR,
    DEFAULT_WINTER_RETURN_MAX_LEAD,
    DEFAULT_WINTER_SETBACK_MAX,
    OPT_WINTER_SETBACK_FLOOR,
    OPT_WINTER_RETURN_MAX_LEAD,
    OPT_WINTER_SETBACK_MAX,
    CONDOMINIO_BATTERY_SOC,
    CONDOMINIO_GRID_POWER,
    CONDOMINIO_PV_REMAINING,
    CONSENSO_BLOCCO,
    COOL_CAPACITY,
    COOL_GAIN_BASE,
    COOL_GAIN_OUTDOOR,
    COOL_GAIN_SOLAR,
    CLEAR_SKY_GHI,
    COOL_PULLDOWN,
    COOL_PULLDOWN_HOURS,
    COOL_RUN_FAN_FLOOR,
    FORECASTSOLAR_GHI_FACTOR,
    FORECASTSOLAR_POWER,
    GUARD_MANUALE_SWITCHES,
    PV_BIAS_MIN_DWELL,
    COOL_VALVES,
    HEAT_VALVES,
    FORECAST_REFRESH,
    HOUSE_MODE_AWAY,
    HOUSE_MODE_VACATION,
    NIGHT_GUARD_FAN_PCT,
    PLAN_SIM_DOWNSAMPLE_MIN,
    PLAN_SIM_STEP_MIN,
    REGIME_K_CONF_MIN,
    SCHEDULE_MAX_AGE,
    SEASON_SUMMER,
    SEASON_WINTER,
    OPT_WEATHER_ENTITY,
    OUTDOOR_TEMP,
    OUTDOOR_TEMP_FALLBACK,
    PRESET_AUTO,
    PRESET_BUILDING_PROTECTION,
    PRESET_CONTROLLABLE_EMITTERS,
    RUN_FAN_OFF_WARN_CYCLES,
    SHADE_POSITION_TOLERANCE,
    SHADING_ORIENTATIONS,
    SHADING_SKIP_AREAS,
    SOLAR_RADIATION,
    SPLIT_GROUP,
    STALE_TEMP_CYCLES,
    STRANDED_FAN_CYCLES,
    UNIT_FANS,
    WEATHER_ENTITY_DEFAULT,
    WINDOW_OPEN_STATES,
    WINDOWS_FREE_COOL_DWELL,
    ZONES,
    DEAD_FANCOILS,
    ZONE_TWINS,
    settings_zone,
)
from .controller import (
    auto_setback_enabled,
    comfort_floor,
    current_house_mode,
    current_house_setpoint,
    current_season,
    duty_cycle_enabled,
    fan_min,
    fan_pacing_enabled,
    p1_guard_enabled,
    rack_guard_enabled,
    steady_pacing_enabled,
    paced_living_room_enabled,
    free_air_enabled,
    free_cool_enabled,
    is_zone_disabled,
    mode_offset,
    pv_bias_enabled,
    setpoint_offset,
    winter_eco_offset,
    return_date,
    return_daypart,
    pv_heat_enabled,
    zone_pv_heat,
    zone_return_key,
    zone_economy,
    shade_blocked,
    shade_position,
    split_ac_enabled,
    cellar_settings,
    cellar_split_enabled,
    gym_damp_enabled,
    gym_settings,
    supervisor_enabled,
    unified_planner_enabled,
    windows_free_cool_enabled,
    demand_shedding_enabled,
    mass_maintenance_enabled,
    sleeping,
)
from .policies import (
    CoolingController,
    ThermalEstimator,
)
from .returnhome import AwayReturnController
from .supervisor_config import SupervisorConfig
from .supervisor.fan_actuator import FanLive, FanUnit, resolve_fan_units
from .supervisor.house_model import HouseRuntimeModel
from .supervisor.explain import LiveClimate, RoomExplain, explain_room
from .supervisor.mass import DemandShedController, apply_mass_maintenance
from .supervisor.telemetry import HouseTelemetry
from .supervisor.returnhome import return_eta
from .supervisor.winter_model import WinterModel
from .supervisor.winter_plan import (
    WinterAdvice,
    WinterRoom,
    outdoor_estimate,
    winter_setback_advice,
)
from .supervisor.winter_model import recovery_minutes as winter_recovery_minutes
from .supervisor import (
    BLOCCO_LEVER,
    CoverInfo,
    DEFAULT_MIN_REASSERT_INTERVAL,
    DEFAULT_SETPOINT_TOLERANCE,
    DutyState,
    HouseState,
    LeverState,
    PlanView,
    RunPlan,
    ZoneSnapshot,
    RoomParams,
    _is_cooling_leader,
    _is_free_cooling,
    annotate_centers,
    build_feature_graph,
    build_plan,
    build_room_plans,
    fan_lever,
    house_load_index,
    merge_desired,
    merge_desired_owned,
    preset_lever,
    plan_center_schedule,
    plan_run,
    reconcile,
    select_regime,
    SPLIT_COOL_MODES,
    SPLIT_HEAT_MODE,
    SPLIT_ROLE_STORAGE,
    fan_mode_lever,
    hvac_mode_lever,
    power_lever,
    split_members,
    split_mode_conflict,
    temperature_lever,
    solar_curve_v2,
    _forecast_temp_at,
    cooling_effectiveness,
    energy_precool_decision,
    SEFF_SOURCE_GHI,
    SEFF_UNITS_GHI,
    _solar_at,
    units_tag,
    zone_apertures,
    zone_effective_solar,
    zone_solar_curves,
)

_LOGGER = logging.getLogger(__name__)

# Astral ships with HA core; hoisted to module top so the solar forecast doesn't
# re-import every solar-enabled cycle. Guarded so a (theoretical) missing astral
# degrades to the flat-solar fallback instead of breaking integration setup.
try:
    from astral import Observer as _AstralObserver
    from astral.sun import azimuth as _sun_azimuth
    from astral.sun import elevation as _sun_elevation
except ImportError:  # pragma: no cover - astral is a hard HA-core dependency
    _AstralObserver = None
    _sun_azimuth = None
    _sun_elevation = None

# Fail-safe waits at most this long for an in-flight cycle to finish before
# releasing anyway — a redundant write beats a block stranded behind a wedged
# cycle (the hand-back must never hang on the cooling-block release).
_FAILSAFE_LOCK_TIMEOUT = 5.0

# C5: bound every lever service call so one wedged KNX write can't stall the whole
# cycle (a KNX write normally lands sub-second; on timeout we log + move on and the
# reconcile re-asserts next cycle). Kept above _FAILSAFE_LOCK_TIMEOUT so the
# fail-safe still pre-empts a hang by releasing without the lock.
LEVER_CALL_TIMEOUT = 10.0


WINTER_AIRING_SETTLE = timedelta(minutes=60)


def _opt(options, key: str, default: float) -> float:
    """A numeric option (finite) or its default."""
    try:
        val = float(options.get(key, default))
    except (TypeError, ValueError):
        return default
    return val if math.isfinite(val) else default


def _num(hass: HomeAssistant, entity_id: str) -> float | None:
    """Read a sensor whose state is a number (None if missing/non-numeric).

    Rejects NaN/inf: a sensor reporting 'nan' would otherwise poison every
    comparison (NaN compares False, so at-peak / free-cool guards silently
    disable) and 'inf' would pin at-peak on forever."""
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unavailable", "unknown"):
        return None
    try:
        val = float(state.state)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _fresh_num(hass: HomeAssistant, entity_id: str, max_age_s: float = 1800) -> float | None:
    state = hass.states.get(entity_id)
    value = _num(hass, entity_id)
    if state is None or value is None:
        return None
    if (dt_util.utcnow() - state.last_reported).total_seconds() > max_age_s:
        return None
    return value


def _finite(value) -> float | None:
    """Coerce an attribute value to a finite float (None if missing/non-numeric/
    NaN/inf) — the isfinite-ingest convention for climate attributes."""
    try:
        val = float(value)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _outdoor_temp(hass: HomeAssistant) -> float | None:
    """Ecowitt outdoor temp, falling back to the PdC's own probe."""
    val = _num(hass, OUTDOOR_TEMP)
    return val if val is not None else _num(hass, OUTDOOR_TEMP_FALLBACK)


def _output_name(source) -> str:
    """Provenance label for a controller instance or a policy function."""
    return getattr(source, "__name__", None) or type(source).__name__


def _manuale_switch(fan_entity: str) -> str:
    """Manuale switch for a fancoil fan (verified: fan.fancoil_X -> switch.fancoil_X_manuale)."""
    return "switch." + fan_entity.removeprefix("fan.") + "_manuale"


def _attr_float(state, attr: str) -> float | None:
    """A state attribute coerced to float, None on anything non-numeric — the
    S_eff geometry math must degrade to the "fallback" source on a garbage
    sun.sun attribute, never crash the cycle (isfinite-ingest convention)."""
    if state is None:
        return None
    try:
        return float(state.attributes.get(attr))
    except (TypeError, ValueError):
        return None


def _cover_position(hass: HomeAssistant, entity_id: str) -> int | None:
    """Live cover position (0 = down, 100 = open); closed/open states map to
    0/100 for covers without position support; None when unknown. Mirrors the
    engine's cover-lever read so the shading policy's never-raise min() and the
    reconcile compare the same value."""
    s = hass.states.get(entity_id)
    if s is None:
        return None
    pos = s.attributes.get(ATTR_CURRENT_POSITION)
    if pos is not None:
        try:
            return int(float(pos))
        except (TypeError, ValueError):
            return None
    if s.state == STATE_CLOSED:
        return 0
    if s.state == STATE_OPEN:
        return 100
    return None


def _forecast_cloud_at(cloud: list, when) -> float | None:
    """The cloud fraction at/before `when` from the cached (when, cloud) list."""
    best = None
    for w, c in cloud:
        if w <= when:
            best = c
        else:
            break
    return best


class RoomModelStore:
    """Durable per-room learned thermal models (F2). The first Store the
    integration owns. Best-effort: load/save swallow errors so a corrupt or
    unwritable file can never block setup or the fail-safe."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store = Store(hass, 1, "villa_hvac_room_models")

    async def async_load(self) -> dict:
        try:
            return (await self._store.async_load()) or {}
        except Exception:  # noqa: BLE001 - corrupt store must fall back to priors
            _LOGGER.warning("Could not load room-model store; seeding priors", exc_info=True)
            return {}

    async def async_save(self, data: dict) -> None:
        await self._store.async_save(data)


class HouseModelStore(RoomModelStore):
    """v0.73.0: durable house-level runtime model (own file, best-effort)."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store = Store(hass, 1, "villa_hvac_house_model")


def _make_run_plan(
    cfg: SupervisorConfig, forecast, now, outdoor: float | None
) -> RunPlan:
    """Build the #9 forecast run-plan from the cached forecast + parsed config.

    Shared by `build_house_state` (which keeps only `.precool`) and the #11 plan
    view (which surfaces the full plan), so both reason over the same horizon.
    """
    return plan_run(
        list(forecast),
        now,
        outdoor,
        peak_threshold=cfg.duty_peak_outdoor,
        lookahead=cfg.lookahead,
        margin=cfg.precool_margin,
    )


def shadeable_covers(hass: HomeAssistant) -> tuple[CoverInfo, ...]:
    """Resolve shadeable covers from the registries (#6) — not hardcoded.

    Per cover: zone = entity.area_id else device.area_id; orientation =
    (entity.labels ∪ device.labels) ∩ {north,east,south,west}; floor =
    area.floor_id. Covers with no area / an unassigned area (the orphan
    `cover.tapparella`) or no orientation label are skipped.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)
    covers: list[CoverInfo] = []
    for entity in ent_reg.entities.values():
        if entity.domain != "cover":
            continue
        labels = set(entity.labels or ())
        area_id = entity.area_id
        if entity.device_id and (device := dev_reg.async_get(entity.device_id)):
            labels |= set(device.labels or ())
            if area_id is None:
                area_id = device.area_id
        if not area_id or area_id in SHADING_SKIP_AREAS:
            continue
        orientation = next((lbl for lbl in labels if lbl in SHADING_ORIENTATIONS), None)
        if orientation is None:
            continue
        area = area_reg.async_get_area(area_id)
        covers.append(
            CoverInfo(
                entity_id=entity.entity_id,
                orientation=orientation,
                zone=area_id,
                floor=area.floor_id if area else None,
            )
        )
    return tuple(covers)


def shadeable_zones(hass: HomeAssistant) -> dict[str, str]:
    """Distinct rooms (area_id -> friendly name) that own a shadeable cover (#6).

    The per-room shade-position number + shade-block switch entities are created
    one per zone returned here; the engine keys their lookups by the same zone.
    """
    area_reg = ar.async_get(hass)
    zones: dict[str, str] = {}
    for cover in shadeable_covers(hass):
        if not cover.zone or cover.zone in zones:
            continue
        area = area_reg.async_get_area(cover.zone)
        zones[cover.zone] = area.name if area else cover.zone
    return zones


def _is_controllable_zone(zone: dict) -> bool:
    """A zone #2a drives: owns a KNX thermostat with a preset emitter."""
    return bool(zone.get("climate")) and zone.get("emitter") in PRESET_CONTROLLABLE_EMITTERS


def _zone_setpoint_offset(
    hass: HomeAssistant, entry: ConfigEntry, zone_id: str, zone: dict,
    season: str, eco_offset: float,
) -> float:
    """Per-room trim (°C) stacked on the house base.

    SUMMER: fancoil zones only (unchanged — the cooling paths read it).
    WINTER (v0.77.0): every thermostat zone, radiant included, plus the room's
    Economy offset when its switch is on. Only #2a consumes it in winter.
    """
    if season == SEASON_WINTER:
        if not _is_controllable_zone(zone):
            return 0.0
        offset = setpoint_offset(hass, entry, zone_id)
        if zone_economy(hass, entry, zone_id):
            offset += eco_offset
        return offset
    return setpoint_offset(hass, entry, zone_id) if zone.get("emitter") == "fancoil" else 0.0


def build_house_state(
    hass: HomeAssistant, entry: ConfigEntry, coordinator, forecast=(),
    base_covers: "tuple[CoverInfo, ...] | None" = None,
) -> HouseState:
    """Assemble one unified snapshot of the house for the policy stack.

    `forecast` is the cached hourly forecast (list of (datetime, temp)); the
    engine refreshes it out-of-band and passes it in so this stays sync + pure.
    `base_covers` is the cover set resolved from the registries — the engine
    caches it (invalidated on a registry update) to avoid a full-registry scan
    every cycle; None resolves it inline (used by tests).
    """
    data = coordinator.data or {}
    zone_temps = data.get("zone_temps") or {}
    window = getattr(coordinator, "window", None)
    # Copy: we may union free-air zones below and must not mutate window.paused.
    paused = set(window.paused) if window is not None else set()
    season = current_season(hass, entry)
    # #3: a manual free-air / windows-open flag pauses the cooled fancoil zones
    # house-wide (same mechanism as a #4 window contact opening) so the AC doesn't
    # fight the open air. Released by turning the switch back off.
    # v0.76.0: SUMMER only — the switch is restored across restarts, and left on
    # into winter it held the 7 fancoil-labelled thermostats (which drive the
    # radiant floor in heat mode) in building_protection: no heating.
    if season == SEASON_SUMMER and free_air_enabled(hass, entry):
        paused |= {zid for zid, z in ZONES.items() if z.get("emitter") == "fancoil"}
    # F2: the learned thermal model (blended prior->learned) for each leader.
    thermal = getattr(getattr(coordinator, "engine", None), "thermal", None)
    # C3: parse + clamp every option ONCE for this cycle (kills the scattered
    # float(entry.options.get(...)) sites below); the clean config half the planner
    # reads, stored on the HouseState.
    cfg = SupervisorConfig.from_options(entry.options)

    # Hoisted once for the HouseState below.
    mode = current_house_mode(hass, entry)
    # v0.77.0: the season's own slider (winter reads house_setpoint_winter).
    house_setpoint = current_house_setpoint(hass, entry, season)
    eco_offset = winter_eco_offset(entry)
    house_offset = mode_offset(hass, entry, mode)

    # #6: enrich each shadeable cover with its room's shade target + block flag
    # + the live position (the shading policy's never-raise min() reads it).
    # Hoisted above the zone loop: the S_eff feed needs the enriched positions.
    resolved_covers = base_covers if base_covers is not None else shadeable_covers(hass)
    covers = tuple(
        replace(
            c,
            target_position=shade_position(hass, entry, c.zone) if c.zone else None,
            blocked=shade_blocked(hass, entry, c.zone) if c.zone else False,
            current_position=_cover_position(hass, c.entity_id),
        )
        for c in resolved_covers
    )
    sun = hass.states.get("sun.sun")
    sun_az = _attr_float(sun, "azimuth")
    sun_el = _attr_float(sun, "elevation")
    ghi = _num(hass, SOLAR_RADIATION)
    apertures_by_zone = zone_apertures(covers)
    # S_eff diagnostics: the would-be facade values are computed for every
    # leader EVERY cycle (deploy-dark style — visible on the model sensor
    # before the flag lights consumers up); the SNAPSHOT carries them only when
    # the flag is on, else the GHI identity (byte-identical to the GHI era).
    last_s_eff: dict[str, tuple[float | None, str, str]] = {}
    # ...and the CONTROL-FACING value per leader (== the snapshot's s_eff): the
    # model sensor's G must be computed with the same S control consumes.
    last_s_eff_active: dict[str, float | None] = {}

    zones: dict[str, ZoneSnapshot] = {}
    for zone_id, zone in ZONES.items():
        valve = COOL_VALVES.get(zone_id)
        demand: bool | None = None
        if valve is not None and (vs := hass.states.get(valve)) is not None:
            if vs.state in (STATE_ON, STATE_OFF):
                demand = vs.state == STATE_ON
        heat_demand: bool | None = None
        hv = HEAT_VALVES.get(zone_id)
        if hv is not None and (hs := hass.states.get(hv)) is not None:
            if hs.state in (STATE_ON, STATE_OFF):
                heat_demand = hs.state == STATE_ON
        fancoils = zone.get("fancoils") or []
        fancoil = fancoils[0] if fancoils else None
        # manuale switch: explicit in ZONES (bedrooms) else derived from the fan
        # entity (verified naming: fan.fancoil_X -> switch.fancoil_X_manuale).
        manuale = zone.get("manuale_switch") or (
            _manuale_switch(fancoil) if fancoil else None
        )
        emitter = zone.get("emitter")
        # F2b: current commanded fan % + whether ANY unit's manuale is on (held).
        fan_pct: int | None = None
        manuale_on = False
        if emitter == "fancoil" and fancoils:
            fs = hass.states.get(fancoils[0])
            if fs is not None:
                # An OFF fan delivers 0% regardless of the retained % attribute
                # (same blindness as the engine's fan-lever read): feeding the
                # retained % into the F2 capacity learner would credit cooling
                # effort that never happened. unavailable/unknown stays None.
                if fs.state == STATE_OFF:
                    fan_pct = 0
                elif fs.state == STATE_ON:
                    try:
                        fan_pct = int(float(fs.attributes.get(ATTR_PERCENTAGE)))
                    except (TypeError, ValueError):
                        fan_pct = None
            for f in fancoils:
                ms = hass.states.get(_manuale_switch(f))
                if ms is not None and ms.state == STATE_ON:
                    manuale_on = True
                    break
        is_leader = bool(
            zone.get("climate") and emitter == "fancoil"
            and fancoils and not zone.get("follows")
        )
        # S_eff (STORY_SEFF): compute the facade value for every leader
        # (diagnostics), feed the snapshot only when the flag is on.
        z_s_eff: float | None = ghi
        z_src = SEFF_SOURCE_GHI
        z_units = SEFF_UNITS_GHI
        if is_leader:
            aps = apertures_by_zone.get(zone_id, ())
            facade_val, facade_src = zone_effective_solar(ghi, sun_el, sun_az, aps)
            facade_units = units_tag(aps)
            last_s_eff[zone_id] = (facade_val, facade_src, facade_units)
            if cfg.seff_enabled:
                z_s_eff, z_src, z_units = facade_val, facade_src, facade_units
            last_s_eff_active[zone_id] = z_s_eff
        # F2: blended thermal model for cooling-fancoil leaders (None otherwise).
        m_a = m_b = m_c = m_k = m_conf = m_kconf = None
        m_eligible = False
        if thermal is not None and is_leader:
            # S_eff units seam (STORY_SEFF §4.2): runs EVERY cycle, before the
            # params feed control — never behind the learning gate or the
            # observe path's data-availability early-returns.
            thermal.ensure_units(zone_id, z_units)
            m = thermal.model_for(zone_id)
            abc_conf, k_conf = thermal.confidence(zone_id)
            m_a, m_b, m_c, m_k = m.a, m.b, m.c, m.k
            m_conf, m_kconf = min(abc_conf, k_conf), k_conf
            m_eligible = thermal.planner_eligible(zone_id)  # D1: planner gate
        # Split-AC trio (#6): resolve the head entity + read its live state
        # (observe-only in P0). palestra carries an explicit `split_climate`
        # alongside its radiant `climate`; cantina/garage ARE the split (their
        # `climate` is the aircon, emitter=="split_ac").
        ac_group = zone.get("ac_group")
        split_climate = split_mode = split_fan_mode = split_role = None
        split_setpoint = split_temp = None
        if ac_group is not None:
            split_role = zone.get("split_role")
            split_climate = zone.get("split_climate") or (
                zone.get("climate") if emitter == "split_ac" else None
            )
            ss = hass.states.get(split_climate) if split_climate else None
            if ss is not None:
                split_mode = ss.state
                split_fan_mode = ss.attributes.get(ATTR_FAN_MODE)
                split_setpoint = _finite(ss.attributes.get(ATTR_TEMPERATURE))
                split_temp = _finite(ss.attributes.get(ATTR_CURRENT_TEMPERATURE))
        # EP occupancy (for #6 palestra comfort + future occupancy features).
        occupied: bool | None = None
        ep_occ = zone.get("ep_occ")
        if ep_occ and (occ_s := hass.states.get(ep_occ)) is not None:
            if occ_s.state in (STATE_ON, STATE_OFF):
                occupied = occ_s.state == STATE_ON
        # RH for #6 cantina humidity handling (None if no sensor / stale -> the
        # split control law falls back to temp-only).
        humidity: float | None = None
        hum_sensor = zone.get("humidity_sensor")
        if hum_sensor and (hum_s := hass.states.get(hum_sensor)) is not None:
            if hum_s.state not in ("unavailable", "unknown"):
                humidity = _finite(hum_s.state)
        zones[zone_id] = ZoneSnapshot(
            zone_id=zone_id,
            name=zone["name"],
            climate=zone.get("climate"),
            emitter=emitter,
            temp=(zone_temps.get(zone_id) or {}).get("value"),
            demand=demand,
            heat_demand=heat_demand,
            enabled=not is_zone_disabled(hass, entry, zone_id),
            paused=zone_id in paused,
            bedroom=bool(zone.get("bedroom")),
            fan_min=fan_min(hass, entry, zone_id) if emitter == "fancoil" else 0,
            # v0.84.0 twin zones: the follower uses the leader's trim/Economy.
            setpoint_offset=_zone_setpoint_offset(
                hass, entry, settings_zone(zone_id), ZONES[settings_zone(zone_id)],
                season, eco_offset,
            ),
            fancoil=fancoil,
            manuale=manuale,
            follows=zone.get("follows"),
            # every fancoil this leader drives, paired with its manuale switch
            # (living_room owns Salotto + Cucina) — #3 v2 capacity control.
            fancoil_units=tuple((f, _manuale_switch(f)) for f in fancoils),
            model_a=m_a, model_b=m_b, model_c=m_c, model_k=m_k,
            model_confidence=m_conf, model_k_confidence=m_kconf,
            model_planner_eligible=m_eligible,
            fan_pct=fan_pct, manuale_on=manuale_on,
            s_eff=z_s_eff, s_eff_source=z_src, s_eff_units=z_units,
            ac_group=ac_group,
            split_climate=split_climate,
            split_role=split_role,
            split_mode=split_mode,
            split_setpoint=split_setpoint,
            split_fan_mode=split_fan_mode,
            split_temp=split_temp,
            occupied=occupied,
            humidity=humidity,
        )

    # Publish the per-leader diagnostic + control-facing S_eff (model sensor).
    eng = getattr(coordinator, "engine", None)
    if eng is not None:
        eng.last_s_eff = last_s_eff
        eng.last_s_eff_active = last_s_eff_active

    blocco_state = hass.states.get(CONSENSO_BLOCCO)
    cellar_fan = hass.states.get(CELLAR_FAN)
    cellar = cellar_settings(hass, entry)
    gym = gym_settings(hass, entry)
    gym_plug = hass.states.get(GYM_DEHUM_SWITCH)
    # #2b night_active is DERIVED (C1): sleeping + Auto-setback on + not
    # auto-woken. Computed here (not from a NightController.active flag) so it's
    # consistent with what NightSilenceController computes THIS cycle (no
    # transition lag) and so a reboot while sleeping re-silences with no
    # startup-resync branch. v0.96.0: "sleeping" is the HA helper
    # (input_boolean.notte), no longer house_mode == Notte.
    night = getattr(coordinator, "night", None)
    setback_on = auto_setback_enabled(hass, entry)
    is_sleeping = sleeping(hass, entry)
    # v0.76.0: SUMMER only. Camere silenziose is a fancoil-noise feature; in winter
    # the bedrooms heat through the radiant floor and silencing (manuale on + fan
    # 0 each night, one-shot fan-on each morning) was pure bus churn. A season
    # flip mid-night lands in the controller's release path (full hand-back).
    night_active = (
        season == SEASON_SUMMER
        and is_sleeping and setback_on
        and not getattr(night, "woken", False)
    )
    now = dt_util.utcnow()
    outdoor = _outdoor_temp(hass)
    # v0.96.0 night band: per-room trim while the room is in the clock band
    # (Casa only); rides on ZoneSnapshot.night_trim into every mode target.
    band = getattr(coordinator, "night_band", None)
    if band is not None:
        trims = band.step(
            hass, entry, now=now, season=season, mode=mode,
            auto_setback=setback_on, house_setpoint=house_setpoint,
            zones=zones, outdoor=outdoor, forecast=forecast,
            winter=getattr(eng, "winter", None),
        )
        if trims:
            zones = {
                zid: replace(z, night_trim=trims[zid]) if zid in trims else z
                for zid, z in zones.items()
            }
    # Windows → free-cool inference (v0.56.0, owner rule 2): enough window
    # CONTACTS open + outdoor meaningfully cooler than the house indoor mean →
    # the house is being aired deliberately; `_is_free_cooling` ORs the verdict
    # in, so the whole #5 coast stack follows (BP, band yield, #2b fan-only).
    # Contacts only (binary_sensor `window` keys — the bathroom vasistas covers
    # are not "airing the house" signals); unavailable (dead BLE battery)
    # counts as CLOSED, never a false coast.
    windows_open = tuple(
        zid for zid, zone in ZONES.items()
        if (w := zone.get("window")) and w.startswith("binary_sensor.")
        and (ws := hass.states.get(w)) is not None
        and ws.state in WINDOW_OPEN_STATES
    )
    leader_temps = [
        z.temp for z in zones.values()
        # #10-disabled zones are long-term parked (often hot) — they are not
        # "the house" for the airing verdict and would skew the mean.
        if _is_cooling_leader(z) and z.enabled and z.temp is not None
    ]
    indoor_mean = sum(leader_temps) / len(leader_temps) if leader_temps else None
    windows_fc_raw = (
        windows_free_cool_enabled(hass, entry)
        and season == SEASON_SUMMER
        and len(windows_open) >= cfg.windows_free_cool_count
        and outdoor is not None
        and indoor_mean is not None
        and outdoor <= indoor_mean - cfg.windows_free_cool_margin
    )
    # ENTRY DWELL (adversarial review): the raw conditions must hold for
    # WINDOWS_FREE_COOL_DWELL before the house-wide coast engages — a 30 s
    # kitchen-door transit that momentarily makes the count must never slam
    # every zone to BP and cycle the compressor. Exit is immediate (resuming
    # cooling is the safe direction). The anchor lives on the engine so the
    # dwell survives across cycles; None engine (bare tests) = no dwell.
    windows_free_cool = False
    if eng is not None:
        if windows_fc_raw:
            if eng.windows_fc_since is None:
                eng.windows_fc_since = now
            windows_free_cool = now - eng.windows_fc_since >= WINDOWS_FREE_COOL_DWELL
        else:
            eng.windows_fc_since = None
    else:
        windows_free_cool = windows_fc_raw
    plan = _make_run_plan(cfg, forecast, now, outdoor)
    rack_controller = getattr(coordinator, "rack", None)
    rack_state = getattr(rack_controller, "state", None)
    p1_controller = getattr(coordinator, "p1_guard", None)
    p1_state = getattr(p1_controller, "state", None)
    return HouseState(
        now=now,
        zones=zones,
        covers=covers,
        sun_azimuth=sun_az,
        sun_elevation=sun_el,
        shading_enabled=cfg.shading_enabled,
        shading_solar_threshold=cfg.shading_solar,
        shading_default_position=cfg.shading_default_position,
        shading_proportional=cfg.shading_proportional,
        band_width=cfg.band_width,
        band_slam=cfg.band_slam,
        model_learning_enabled=cfg.model_learning_enabled,
        rack_guard_enabled=rack_guard_enabled(hass, entry),
        rack_temp_threshold=cfg.rack_temp_threshold,
        rack_temp_release=cfg.rack_temp_release,
        rack_guard_active=bool(getattr(rack_state, "active", False)),
        rack_guard_escalated=bool(getattr(rack_state, "escalated", False)),
        p1_guard_enabled=p1_guard_enabled(hass, entry),
        p1_guard_threshold=cfg.p1_guard_threshold,
        mass_maintenance_enabled=mass_maintenance_enabled(hass, entry),
        demand_shedding_enabled=demand_shedding_enabled(hass, entry),
        config_shed_max_callers=cfg.shed_max_callers,
        p1_guard_active=bool(getattr(p1_state, "active", False)),
        duty_enabled=duty_cycle_enabled(hass, entry),
        duty_max_stint=cfg.duty_max_stint,
        duty_cooloff=cfg.duty_cooloff,
        duty_comfort_max=cfg.duty_comfort_max,
        comfort_floor=comfort_floor(hass, entry, house_setpoint),
        duty_peak_outdoor=cfg.duty_peak_outdoor,
        precool=plan.precool,
        precool_offset=cfg.precool_offset,
        night_active=night_active,
        sleeping=is_sleeping,
        fan_pacing_enabled=fan_pacing_enabled(hass, entry),
        steady_pacing_enabled=steady_pacing_enabled(hass, entry),
        paced_living_room=paced_living_room_enabled(hass, entry),
        kitchen_ep_temp=_fresh_num(
            hass, ZONES["kitchen"]["ep_temp"], max_age_s=1800
        ),
        kitchen_ep_fresh=_fresh_num(
            hass, ZONES["kitchen"]["ep_temp"], max_age_s=1800
        ) is not None,
        season=season,
        house_mode=mode,
        auto_setback=setback_on,
        house_setpoint=house_setpoint,
        mode_offset=house_offset,
        # v0.53.0: the free-cool enable is an opt-in switch (was an options toggle).
        free_cool_enabled=free_cool_enabled(hass, entry),
        free_cool_threshold=cfg.free_cool_outdoor,
        windows_open=windows_open,
        windows_free_cool=windows_free_cool,
        outdoor_temp=outdoor,
        solar=ghi,
        config=cfg,
        consenso_freddo=data.get("consenso_freddo"),
        consenso_caldo=data.get("consenso_caldo"),
        pv_heat_enabled=pv_heat_enabled(hass, entry),
        pv_heat_zones=frozenset(
            z for z in HEAT_VALVES if zone_pv_heat(hass, entry, settings_zone(z))
        ),
        condo_soc=_num(hass, CONDOMINIO_BATTERY_SOC),
        condo_grid_w=_num(hass, CONDOMINIO_GRID_POWER),
        condo_battery_w=_num(hass, CONDOMINIO_BATTERY_POWER),
        condo_pv_remaining_kwh=_num(hass, CONDOMINIO_PV_REMAINING),
        condo_battery_kwh=_num(hass, CONDOMINIO_BATTERY_CAPACITY),
        blocco=blocco_state.state if blocco_state is not None else None,
        split_enabled=split_ac_enabled(hass, entry),
        split_cantina_setpoint=cellar["cellar_setpoint_summer"],
        split_palestra_setpoint=cfg.split_palestra_setpoint,
        split_min_on=cfg.split_min_on,
        split_min_off=cfg.split_min_off,
        split_rh_ceiling=cellar["cellar_rh_ceiling"],
        split_rh_floor=cellar["cellar_rh_floor"],
        cellar_winter_setpoint=cellar["cellar_setpoint_winter"],
        cellar_fan_minutes=int(cellar["cellar_fan_minutes"]),
        cellar_fan_on=(
            cellar_fan.state == STATE_ON
            if cellar_fan is not None and cellar_fan.state in (STATE_ON, STATE_OFF)
            else None
        ),
        cellar_fan_since=cellar_fan.last_changed if cellar_fan is not None else None,
        cellar_temp=_num(hass, ZONES[CELLAR_ZONE].get("ep_temp")),
        cellar_split_enabled=cellar_split_enabled(hass, entry),
        gym_enabled=gym_damp_enabled(hass, entry),
        gym_rh_palestra=_fresh_num(hass, GYM_RH_PALESTRA, GYM_RH_STALE_MIN.total_seconds()),
        gym_rh_bagno=_fresh_num(hass, GYM_RH_BAGNO, GYM_RH_STALE_MIN.total_seconds()),
        gym_rh_fallback=_fresh_num(hass, GYM_RH_FALLBACK, GYM_UP_STALE.total_seconds()),
        gym_temp=_num(hass, GYM_TEMP),
        gym_dewpoint_outdoor=_num(hass, OUTDOOR_DEWPOINT),
        gym_dehum_on=(
            gym_plug.state == STATE_ON
            if gym_plug is not None and gym_plug.state in (STATE_ON, STATE_OFF)
            else None
        ),
        gym_dehum_power=_num(hass, GYM_DEHUM_POWER),
        gym_rh_ceiling=gym["gym_rh_ceiling"],
        # a release at/above the ceiling would never stop: keep it 1 % below
        gym_rh_release=min(gym["gym_rh_release"], gym["gym_rh_ceiling"] - 1.0),
        gym_dehum_min_on=timedelta(minutes=gym["gym_dehum_min_on"]),
        gym_dehum_min_off=timedelta(minutes=gym["gym_dehum_min_off"]),
        gym_stage2_delay=timedelta(minutes=gym["gym_stage2_delay"]),
        gym_door_open=_door_open(hass.states.get(GYM_DOOR)),
        gym_split_rh_closed=gym["gym_split_rh_closed"],
        gym_split_rh_open=gym["gym_split_rh_open"],
    )


def _door_open(state) -> bool | None:
    """v0.92.0: a door contact read as open/closed (None = unknown)."""
    if state is None or state.state not in (STATE_ON, STATE_OFF):
        return None
    return state.state == STATE_ON


class WinterModelStore(RoomModelStore):
    """v0.80.0: durable winter radiant models (own file, best-effort)."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store = Store(hass, 1, "villa_hvac_winter_models")


class SupervisorEngine:
    """Runs the policy stack each coordinator tick and applies the result.

    `policies` is the ordered (HIGH→LOW priority) list of callables
    `(HouseState) -> dict[lever_key, value]`. A2 ships an empty list; the
    existing controllers keep running until they are migrated onto this loop.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator,
        policies=None,
        controllers=None,
        model_store: "RoomModelStore | None" = None,
        house_store: "HouseModelStore | None" = None,
        winter_store: "WinterModelStore | None" = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        # `policies` are PURE (functions of HouseState); `controllers` are the
        # stateful ones (#9 duty, #3 pacing) whose internal timers advance only
        # when we actuate. The plan view (#11) runs the pure policies only, so
        # building it never advances those timers — safe to compute while dark.
        self.policies = list(policies or [])
        self.controllers = list(controllers or [])
        # Tier-1 M1: the ONE cooling organism (regime coalescing + duty BLOCCO +
        # band slam/fan, folded). The #11 plan view reads its .duty read-only.
        self._cooling = next(
            (c for c in self.controllers if isinstance(c, CoolingController)), None
        )
        # F2: the online thermal-model OBSERVER. NOT a merge controller — it never
        # actuates; the engine ticks it every cycle (even deploy-dark) so passive
        # params converge before actuation lights up.
        self.thermal = ThermalEstimator()
        # v0.71.0 telemetry OBSERVER: rolling per-unit valve duty / strokes /
        # delivered fan, fed every cycle (even deploy-dark) and exposed as
        # MEASUREMENT sensors so HA long-term statistics keep them.
        self.telemetry = HouseTelemetry()
        # v0.73.0 house-level runtime model (run-hours/day vs CDH + solar),
        # persisted in its own HouseModelStore (outside the pinned fail-safe).
        self.house_model = HouseRuntimeModel()
        # v0.74.0 mass maintenance: peak-coast latch (hysteresis across cycles).
        self._mass_coasting = False
        # v0.75.0 explain surface: the last fully-annotated state + the shed
        # controller (if present) whose per-room reason the sensors quote.
        self._last_state: HouseState | None = None
        self._shed = next(
            (c for c in self.controllers if isinstance(c, DemandShedController)), None
        )
        # S_eff diagnostics: per-leader (value, source, units_tag) computed every
        # build_house_state (deploy-dark style) — the model sensor exposes it so
        # the geometry can be validated live before any consumer switches.
        self.last_s_eff: dict[str, tuple[float | None, str, str]] = {}
        # The control-facing value per leader (== the snapshot's s_eff).
        self.last_s_eff_active: dict[str, float | None] = {}
        # #8: overrides the effective house mode while Via+armed (deep setback ->
        # pre-cond ramp). Applied to the state before policies run. Holds the latch.
        self.away_return = AwayReturnController(
            store=Store(hass, 1, "villa_hvac_return"))
        self._model_store = model_store
        self._house_store = house_store
        # v0.80.0 STORY_WINTER_BRAIN W1: radiant observer (winter-only learning,
        # never actuates) + the per-room view the winter sensors read.
        self.winter = WinterModel()
        self._winter_store = winter_store
        self.winter_view: dict[str, dict] = {}
        self.winter_advice: WinterAdvice | None = None
        self._winter_aired: dict[str, datetime] = {}   # zone -> last paused cycle
        self._model_saved_ts = None
        self._lever_states: dict[str, LeverState] = {}
        # B2: last reconcile decision per lever this cycle (diagnostic only, surfaced
        # by sensor.hvac_levers) — the reconcile `note` + desired/current/attempts,
        # computed then discarded before this. Rebuilt each actuating cycle.
        self._lever_decisions: dict[str, dict] = {}
        self._unsub = None
        # C5: shadeable covers resolved once from the registries and cached, so we
        # don't scan the entire entity registry every 30 s cycle. Invalidated on a
        # registry-updated event (the resolution keys off entity/device labels +
        # area/floor, which only change via the registries).
        self._covers_cache: tuple[CoverInfo, ...] | None = None
        self._reg_unsubs: list = []
        # B4 diagnostic: consecutive cycles a controlled cooling leader has had no
        # fused temperature (it silently drops out of band control).
        self._stale_temp: dict[str, int] = {}
        # Watchdog: consecutive actuating cycles a fan lever is commanded >0%
        # while the fan reads OFF (delivered 0) — the KNX interlock keeps that
        # zone's valve closed, so it is not cooling despite a RUN command.
        self._fan_off: dict[str, int] = {}
        # Self-heal watchdog: consecutive actuating cycles a cooled leader we are
        # NOT managing (manuale off) has read its fan OFF + valve CLOSED while
        # above its own thermostat setpoint — a fan KNX AUTO won't restart
        # (dead-fan-at-wake). Keyed by fan lever.
        self._stranded_fan: dict[str, int] = {}
        # Fans the supervisor itself switched OFF this session (a #2b silence / a
        # band REST). The fail-safe re-arms these after releasing manuale, so
        # "fans -> AUTO" hands back a LIVE fan, not a dead switch object (KNX AUTO
        # will not restart one). In-memory: live reads are gone on the unload path.
        self._fans_turned_off: set[str] = set()
        # v0.72.0 fan actuator: who drives each fan this cycle (controller /
        # policy name, "knx_auto", "manual", or the actuator's own re-arm) + a
        # per-fan diagnostic note; the last merged desired map + lever owners.
        self.fan_owners: dict[str, str | None] = {}
        self.fan_notes: dict[str, str] = {}
        self.fan_deferred: tuple[str, ...] = ()
        self._rearm_logged: set[str] = set()
        self.last_desired: dict = {}
        self.last_owners: dict[str, str] = {}
        # R1 loud fallback: leaders already warned about reaching an actuating
        # pass with no resolved band center (annotate_centers lost/misordered).
        self._unresolved_center: set[str] = set()
        # One lock serialises every cycle (a scheduled tick + an awaited
        # request_run can otherwise interleave over the shared lever/forecast/
        # controller state). `_stopped` short-circuits any pass that is scheduled
        # or in-flight across teardown, so a late task can't re-actuate after the
        # fail-safe has handed the villa back.
        self._lock = asyncio.Lock()
        self._stopped = False
        # A hand-back (`async_fail_safe`) bumps `_epoch`; a cycle captures the epoch
        # before it queues on the lock and aborts if it changed while waiting. This
        # closes the re-slam window that `_stopped` alone misses on the master-OFF
        # path (engine stays alive, so `_stopped` is never set — but a cycle queued
        # with actuate=True could still re-block/re-slam AFTER the release, and with
        # the master now off nothing would ever clear it → a stranded block).
        self._epoch = 0
        self._forecast: list[tuple] = []
        self._cloud: list[tuple] = []
        self._forecast_ts = None
        self._plan_view: PlanView | None = None
        # #6 split-AC trio observe view (refreshed each cycle, even deploy-dark).
        self._split_view: dict | None = None
        # PV/energy-aware pre-cool: last decision (diagnostic) + min-dwell anchor.
        self._pv_decision = None
        self._pv_since = None
        # Windows→free-cool entry-dwell anchor (v0.55.0): first cycle the raw
        # airing conditions held; the verdict engages only after the dwell.
        self.windows_fc_since = None
        # F4c Phase 6: the cached unified band-center reference schedule. Recomputed
        # at the forecast cadence (or on a mode change), read forward by the fast
        # loop — a SLOW-moving reference, NOT recomputed every 30 s tick.
        self._center_schedule_cache = None
        self._schedule_ts = None
        self._schedule_mode = None

    def start(self) -> None:
        self._unsub = self.coordinator.async_add_listener(self._on_update)
        # Invalidate the shadeable-cover cache whenever the entity / device / area
        # registries change (a cover's area, orientation label or floor moving).
        self._reg_unsubs = [
            self.hass.bus.async_listen(event, self._invalidate_covers)
            for event in (
                er.EVENT_ENTITY_REGISTRY_UPDATED,
                dr.EVENT_DEVICE_REGISTRY_UPDATED,
                ar.EVENT_AREA_REGISTRY_UPDATED,
            )
        ]

    def stop(self) -> None:
        self._stopped = True
        if self._unsub:
            self._unsub()
            self._unsub = None
        for unsub in self._reg_unsubs:
            unsub()
        self._reg_unsubs = []

    @callback
    def _invalidate_covers(self, _event=None) -> None:
        self._covers_cache = None

    def _resolve_covers(self) -> tuple[CoverInfo, ...]:
        """Cached shadeable-cover resolution (see `_invalidate_covers`)."""
        if self._covers_cache is None:
            self._covers_cache = shadeable_covers(self.hass)
        return self._covers_cache

    # -- enable gate ----------------------------------------------------------
    @property
    def enabled(self) -> bool:
        """True only when the master switch is explicitly on (deploy-dark)."""
        return supervisor_enabled(self.hass, self.entry)

    @property
    def plan_view(self) -> PlanView | None:
        """The latest #11 plan projection (refreshed each cycle, even dark)."""
        return self._plan_view

    @property
    def split_view(self) -> dict | None:
        """The latest #6 split-AC trio observe view (refreshed each cycle, dark)."""
        return self._split_view

    @property
    def lever_decisions(self) -> dict[str, dict]:
        """B2: the last reconcile decision per lever this actuating cycle (empty
        while deploy-dark, since nothing actuates). Surfaced by sensor.hvac_levers."""
        return self._lever_decisions

    @property
    def stale_temp_leaders(self) -> list[str]:
        """B4: cooling leaders whose fused temp has been None for >= STALE_TEMP_CYCLES
        cycles (silently out of band control). Surfaced on sensor.hvac_plan."""
        return sorted(
            zid for zid, n in self._stale_temp.items() if n >= STALE_TEMP_CYCLES
        )

    def _track_stale_temp(self, state: HouseState) -> None:
        """B4 diagnostic: count consecutive cycles a CONTROLLED cooling leader has no
        fused temp, and WARN once when it crosses STALE_TEMP_CYCLES. A temp-less
        leader silently drops out of band control (band_step yields with no center),
        which is otherwise invisible. Runs every cycle, incl. deploy-dark."""
        for z in state.zones.values():
            controlled = (
                _is_cooling_leader(z) and z.enabled and not z.paused
                and not (z.bedroom and state.night_active)
            )
            if not controlled or z.temp is not None:
                self._stale_temp.pop(z.zone_id, None)
                continue
            n = self._stale_temp.get(z.zone_id, 0) + 1
            self._stale_temp[z.zone_id] = n
            if n == STALE_TEMP_CYCLES:  # log once, on the crossing
                _LOGGER.warning(
                    "Cooling leader %s has had no fused temperature for %d cycles — "
                    "it is not under band control until a reading returns",
                    z.zone_id, n,
                )

    # -- main loop ------------------------------------------------------------
    @callback
    def _on_update(self) -> None:
        # Always tick: the plan view (#11) is computed every cycle, even while
        # deploy-dark, so the dashboard can show the organism's intent before we
        # light up actuation. Actuation itself stays gated on the master switch.
        # Skip if a cycle is already running (the lock serialises anyway; this
        # just avoids piling redundant ticks). Use a config-entry background task
        # so HA cancels it on unload — a late tick must not re-actuate after the
        # fail-safe.
        if self._stopped or self._lock.locked():
            return
        self.entry.async_create_background_task(
            self.hass, self._tick(), "villa_hvac_supervisor_tick"
        )

    async def request_run(self) -> None:
        """Run a supervisor pass immediately (event-driven responsiveness).

        Lets event sources — a window opening, a mode change, a zone toggle —
        get an instant pass instead of waiting for the 30 s tick, while the
        engine stays the single writer. No-op while disabled or stopped; if a
        cycle is in flight this queues on the lock rather than being dropped, so
        the event is always honoured (and never interleaves).
        """
        if self.enabled and not self._stopped:
            await self._run()

    async def _tick(self) -> None:
        """Periodic pass: refresh the plan always, actuate only when enabled."""
        await self._cycle(actuate=self.enabled)

    async def _run(self) -> None:
        """Force an actuating pass (event-driven + tests). Also refreshes plan."""
        await self._cycle(actuate=True)

    async def _cycle(self, *, actuate: bool) -> None:
        if self._stopped:
            return
        epoch = self._epoch  # captured before we queue on the lock
        await self._lock.acquire()
        try:
            # Re-check after acquiring: the engine may have stopped, OR a fail-safe
            # hand-back may have run, while we were queued behind another pass — a
            # post-teardown / post-hand-back cycle must not actuate (else it could
            # re-block BLOCCO after the release; on master-OFF nothing would clear it).
            if self._stopped or epoch != self._epoch:
                return
            await self._maybe_refresh_forecast()
            state = build_house_state(
                self.hass, self.entry, self.coordinator,
                forecast=self._forecast, base_covers=self._resolve_covers(),
            )
            self._track_stale_temp(state)
            # F2: learn the per-room model EVERY cycle, even deploy-dark (the
            # observer never actuates; passive params converge before go-live).
            # Observe the RAW state (before the #8 mode override, which only
            # changes intended presets/setpoints, not the measured conditions).
            self.thermal.observe(state)
            self._observe_winter(state)
            self._observe_telemetry(state)
            self.house_model.observe(
                now_s=state.now.timestamp(),
                local_day=dt_util.as_local(state.now).date().isoformat(),
                consenso_on=(
                    state.consenso_freddo == STATE_ON
                    if state.consenso_freddo in (STATE_ON, STATE_OFF) else None
                ),
                outdoor=state.outdoor_temp, ghi=state.solar,
                absent=state.house_mode in (HOUSE_MODE_AWAY, HOUSE_MODE_VACATION),
                summer=state.season == SEASON_SUMMER,
            )
            await self._maybe_persist_model()
            # #8: override the effective house mode while Via+armed (deep setback
            # -> pre-cond ramp). Both the plan view and actuation see it; the latch
            # only advances on an actuating pass.
            # v0.81.0 W2: the winter setback advice (also feeds #8 in winter).
            self.winter_advice = self._winter_advice(state)
            state = self.away_return.apply(
                state, self.hass, self.entry, commit=actuate,
                winter_advice=self.winter_advice,
            )
            # v0.74.0 mass maintenance: AFTER the #8 override (an armed return
            # already rewrote Via), BEFORE anything reads mode_offset.
            cfg = state.config
            state, self._mass_coasting, _phase = apply_mass_maintenance(
                state, self._mass_coasting,
                mild=cfg.mass_via_offset if cfg is not None else 2.0,
                peak=cfg.duty_peak_outdoor if cfg is not None else 30.0,
            )
            # PV/energy-aware daily pre-cool (F4c-lite): sets pv_mode/floor on the
            # state so the band controller banks in efficient hours / defers in the
            # evening. Stateless (decides from forecasts) — safe for the plan view too.
            state = self._pv_bias_apply(state)
            # F4c Phase 6: attach the cached unified reference schedule + the
            # planner-drive gate to the state, so BOTH the plan view and the
            # FanBandController see the same slow-moving reference.
            state = self._maybe_refresh_schedule(state)
            # R1: resolve the ONE per-leader band center onto the snapshots.
            # ORDER IS LOAD-BEARING — this must run AFTER the #8 mode override
            # (which rewrites house_mode/mode_offset and therefore the base
            # center), AFTER _pv_bias_apply (which attaches pv_mode/pv_floor),
            # and AFTER the schedule attach above. A wrong slot silently loses
            # PV/planner/precool in the resolution (no failure, just a warmer
            # house) — pinned by tests/test_resolve_center.py.
            state = annotate_centers(state, max_age=SCHEDULE_MAX_AGE)
            self._last_state = state
            # Pure policies first — used both for the plan view and (merged with
            # the stateful controllers) for actuation.
            pure_outputs = [policy(state) for policy in self.policies]
            self._plan_view = self._build_plan_view(state, pure_outputs)
            self._split_view = self._build_split_view(state)
            if actuate:
                self._check_unresolved_centers(state)
                # Tier-1 M1: the regime/duty/band composition (BLOCCO precedence,
                # phase_override handoff, duty-always-advances) now lives INSIDE
                # CoolingController.__call__ — no more load-bearing list-ordering
                # here. Controllers first: the #3 band setpoint must win over
                # house_mode for the cooling zones it actively manages; it already
                # yields (no opinion) on disabled/paused/free-cool zones, so the
                # higher-priority preset policies still own those.
                ctrl_outputs = [c(state) for c in self.controllers]
                if state.season == SEASON_WINTER:
                    # v0.79.0: in winter the fancoils are held OFF on purpose
                    # (WinterFancoilController) — no summer dead-fan re-arm is
                    # owed, so the fail-safe must not turn them on at unload.
                    self._fans_turned_off.clear()
                desired, owners = merge_desired_owned([
                    *zip(map(_output_name, self.controllers), ctrl_outputs),
                    *zip(map(_output_name, self.policies), pure_outputs),
                ])
                # v0.72.0: the fancoil-unit invariants (re-arm / write order /
                # provenance) applied ONCE, between the merge and the reconcile.
                desired, owners = self._resolve_fan_units(state, desired, owners)
                self.last_desired, self.last_owners = desired, owners
                for lever, target in desired.items():
                    # Bail the moment teardown begins (stop()) OR a fail-safe
                    # hand-back invalidates this cycle mid-loop (epoch bump): a
                    # wedged KNX write (LEVER_CALL_TIMEOUT 10 s) can outlive the
                    # fail-safe's bounded lock wait (_FAILSAFE_LOCK_TIMEOUT 5 s),
                    # and the resuming loop must never chase the hand-back with
                    # more lever writes — on master-off nothing would ever clear
                    # a re-asserted block. Behavior-identical in normal operation
                    # (the epoch only moves on a hand-back).
                    if self._stopped or epoch != self._epoch:
                        break
                    await self._reconcile_lever(lever, target, state)
                # B2: drop decisions for levers no longer opined on (so the
                # diagnostic reflects only this cycle's active levers).
                self._lever_decisions = {
                    k: v for k, v in self._lever_decisions.items() if k in desired
                }
                # The fan-off watchdog counts one CONTINUOUS commanded-on episode:
                # a lever that left the merge (zone released/disabled/season flip)
                # must forget its count, or a later episode resumes past the
                # threshold and the == crossing never fires again (disarmed).
                self._fan_off = {
                    k: v for k, v in self._fan_off.items() if k in desired
                }
                # Self-heal a fan stranded OFF (dead-fan-at-wake class): revive a
                # cooled leader KNX AUTO won't restart. Same stopped/epoch bail as
                # the reconcile loop — a hand-back must not be chased by a revive.
                if not self._stopped and epoch == self._epoch:
                    await self._stranded_fan_watchdog(state)
            else:
                # v0.87.0: read-only observers (the wine cellar's mixed-air
                # reading) stay live while deploy-dark.
                for c in self.controllers:
                    if (observe := getattr(c, "observe_dark", None)) is not None:
                        observe(state)
                # No actuating pass -> no episode continuity either (master-off /
                # deploy-dark gaps would otherwise freeze a stale count).
                self._fan_off.clear()
                self._stranded_fan.clear()
                # Deploy-dark: surface the pure intent + who would drive each
                # fan (no controllers ran, nothing is injected or written).
                desired, owners = merge_desired_owned(
                    list(zip(map(_output_name, self.policies), pure_outputs))
                )
                res = resolve_fan_units(
                    desired, owners, self._fan_units(state), self._fan_live(),
                    frozenset(), rearm_pct=NIGHT_GUARD_FAN_PCT,
                )
                self.last_desired, self.last_owners = res.desired, res.owners
                self.fan_owners, self.fan_notes = res.unit_owner, res.notes
                self.fan_deferred = ()
        finally:
            self._lock.release()

    def explain(self, zone_id: str) -> RoomExplain | None:
        """v0.75.0: who drives this room, toward what, and what the hardware
        is doing — folded from the last cycle (works deploy-dark too)."""
        state = self._last_state
        if state is None or zone_id not in state.zones:
            return None
        z = state.zones[zone_id]
        cs = self.hass.states.get(z.climate) if z.climate else None
        live = LiveClimate(
            setpoint=_finite(cs.attributes.get(ATTR_TEMPERATURE)) if cs else None,
            preset=cs.attributes.get(ATTR_PRESET_MODE) if cs else None,
        )
        fan = z.fancoil_units[0][0] if z.fancoil_units else None
        shed_reason = None
        if self._shed is not None:
            st = self._shed.state
            if zone_id in st.shed_since:
                shed_reason = st.last_reason.get(zone_id)
        return explain_room(
            z, state, live=live, desired=self.last_desired, owners=self.last_owners,
            decisions=self._lever_decisions,
            fan_owner=self.fan_owners.get(fan) if fan else None,
            fan_note=self.fan_notes.get(fan) if fan else None,
            telemetry=self.telemetry.get(zone_id),
            validity=self.thermal.validity(zone_id),
            shed_reason=shed_reason, enabled=self.enabled,
        )

    def _fan_units(self, state: HouseState, desired: dict | None = None) -> list[FanUnit]:
        """Every fancoil unit once (leaders first, so the open-space kitchen
        unit is attributed to living_room). A unit defers its re-arm while ANY
        zone it serves is paused (#4 / free-air), the house is free-cooling, the
        house is in a deep setback (mode_offset None: Vacanza / #8 waiting), the
        serving thermostat is (going to) building_protection — the same gates
        the stranded-fan watchdog carries — or the fan is known dead."""
        desired = desired or {}
        free = (
            _is_free_cooling(state) or state.mode_offset is None
            # v0.76.0: no fancoil re-arm in heat mode (radiant heats; a fan
            # would only blow air). Deferred, not dropped: it re-arms in summer.
            or state.season == SEASON_WINTER
        )
        paused_by_fan: dict[str, bool] = {}
        owner_zone: dict[str, str] = {}
        zones = sorted(state.zones.values(), key=lambda z: z.follows is not None)
        for z in zones:
            for fan, _manuale in z.fancoil_units:
                owner_zone.setdefault(fan, z.zone_id)
                leader = state.zones.get(z.follows) if z.follows else z
                climate = leader.climate if leader is not None else None
                preset = None
                if climate:
                    preset = desired.get(preset_lever(climate))
                    if preset is None and (cs := self.hass.states.get(climate)):
                        preset = cs.attributes.get(ATTR_PRESET_MODE)
                paused_by_fan[fan] = (
                    paused_by_fan.get(fan, False) or z.paused
                    or preset == PRESET_BUILDING_PROTECTION
                    or fan in DEAD_FANCOILS
                )
        units: list[FanUnit] = []
        for z in zones:
            for fan, manuale in z.fancoil_units:
                if owner_zone.get(fan) != z.zone_id:
                    continue
                units.append(FanUnit(
                    zone_id=z.zone_id, fan=fan, manuale=manuale,
                    defer_rearm=free or paused_by_fan.get(fan, False),
                ))
        return units

    def _fan_live(self) -> dict[str, FanLive]:
        live: dict[str, FanLive] = {}
        for fan in UNIT_FANS.values():
            fs = self.hass.states.get(fan)
            ms = self.hass.states.get(_manuale_switch(fan))
            live[fan] = FanLive(
                fan_on=(fs.state == STATE_ON) if fs is not None
                and fs.state in (STATE_ON, STATE_OFF) else None,
                manuale_on=(ms.state == STATE_ON) if ms is not None
                and ms.state in (STATE_ON, STATE_OFF) else None,
            )
        return live

    def _resolve_fan_units(
        self, state: HouseState, desired: dict, owners: dict
    ) -> tuple[dict, dict]:
        held = frozenset(
            lever for lever, ls in self._lever_states.items()
            if ls.override_until is not None and state.now < ls.override_until
        )
        res = resolve_fan_units(
            desired, owners, self._fan_units(state, desired), self._fan_live(),
            frozenset(self._fans_turned_off), rearm_pct=NIGHT_GUARD_FAN_PCT,
            held=held,
        )
        # I1: a fan leaves the re-arm set only on a CONFIRMED live ON read.
        self._fans_turned_off -= res.confirmed_alive
        self._rearm_logged &= self._fans_turned_off
        for fan in res.rearmed:
            if fan in self._rearm_logged:
                continue          # once per episode, not every 30 s
            self._rearm_logged.add(fan)
            _LOGGER.info(
                "Fan %s: re-arming (the supervisor switched it off and no longer "
                "holds it; KNX AUTO will not restart it on its own)", fan,
            )
        self.fan_owners, self.fan_notes = res.unit_owner, res.notes
        self.fan_deferred = res.deferred
        return res.desired, res.owners

    def _observe_telemetry(self, state: HouseState) -> None:
        """Feed the per-unit telemetry windows (read-only, every cycle)."""
        units: dict[str, tuple[bool | None, int | None, bool | None]] = {}
        for zone_id, fan in UNIT_FANS.items():
            z = state.zones.get(zone_id)
            delivered = self._read_current(fan_lever(fan))
            try:
                delivered = int(float(delivered)) if delivered is not None else None
            except (TypeError, ValueError):
                delivered = None
            ms = self.hass.states.get(_manuale_switch(fan))
            manuale = (
                ms.state == STATE_ON
                if ms is not None and ms.state in (STATE_ON, STATE_OFF)
                else None
            )
            units[zone_id] = (z.demand if z is not None else None, delivered, manuale)
        self.telemetry.observe(state.now, units)

    async def _maybe_persist_model(self) -> None:
        """Persist the learned models at most once per FORECAST_REFRESH; best-effort."""
        if self._model_store is None:
            return
        now = dt_util.utcnow()
        if self._model_saved_ts is not None and now - self._model_saved_ts < FORECAST_REFRESH:
            return
        self._model_saved_ts = now
        try:
            await self._model_store.async_save(self.thermal.dump())
        except Exception:  # noqa: BLE001 - persistence is best-effort, never fatal
            _LOGGER.debug("Room-model persist failed", exc_info=True)
        await self.async_persist_house_model()

    async def async_persist_house_model(self) -> None:
        """v0.73.0: persist the house runtime model (own Store, best-effort;
        also run on unload — deliberately OUTSIDE the SHA-pinned fail-safe).
        v0.80.0: the winter radiant model rides the same best-effort hook."""
        if self._winter_store is not None:
            try:
                await self._winter_store.async_save(self.winter.dump())
            except Exception:  # noqa: BLE001 - persistence is best-effort
                _LOGGER.debug("Winter-model persist failed", exc_info=True)
        if self._house_store is None:
            return
        try:
            await self._house_store.async_save(self.house_model.dump())
        except Exception:  # noqa: BLE001 - persistence is best-effort, never fatal
            _LOGGER.debug("House-model persist failed", exc_info=True)

    def _winter_advice(self, state: HouseState) -> "WinterAdvice | None":
        """v0.81.0 W2 "quanto posso abbassare": for the return ETA (the #8 date +
        daypart, armed or not) the deepest uniform setback that still recovers
        every heated room by the ETA, and when to start. Winter only; pure."""
        if state.season != SEASON_WINTER or state.house_setpoint is None:
            return None
        eta = return_eta(
            return_date(self.hass, self.entry), return_daypart(self.hass, self.entry),
            DEFAULT_RETURN_DAYPART_HOURS, dt_util.as_local(state.now),
        )
        if eta is None:
            return None
        rooms = [
            WinterRoom(
                zone=z.zone_id, name=z.name, temp=z.temp,
                target=round(state.house_setpoint + z.setpoint_offset, 1),
                params=self.winter.get(z.zone_id),
                key=zone_return_key(self.hass, self.entry, z.zone_id),
            )
            for z in state.zones.values()
            if z.zone_id in HEAT_VALVES and z.enabled and not z.paused
            and z.temp is not None and z.zone_id not in ZONE_TWINS
        ]
        opts = self.entry.options
        floor = _opt(opts, OPT_WINTER_SETBACK_FLOOR, DEFAULT_WINTER_SETBACK_FLOOR)
        max_depth = _opt(opts, OPT_WINTER_SETBACK_MAX, DEFAULT_WINTER_SETBACK_MAX)
        outdoor = outdoor_estimate(self._forecast, state.now, eta, state.outdoor_temp)
        via = mode_offset(self.hass, self.entry, HOUSE_MODE_AWAY)
        return winter_setback_advice(
            rooms, now=state.now, eta=eta, outdoor=outdoor,
            floor=floor, max_depth=max_depth,
            min_depth=-via if via is not None and via < 0 else 0.0,
            max_lead=timedelta(hours=_opt(
                opts, OPT_WINTER_RETURN_MAX_LEAD, DEFAULT_WINTER_RETURN_MAX_LEAD)),
        )

    def _observe_winter(self, state: HouseState) -> None:
        """v0.80.0 W1: learn the radiant model + publish the per-room winter view
        (recovery minutes to the room's comfort target). Winter only; read-only."""
        if state.season != SEASON_WINTER:
            self.winter_view = {}
            return
        views: dict[str, dict] = {}
        for z in state.zones.values():
            # v0.84.0: a twin follower is the leader's room — learnt once.
            if z.zone_id not in HEAT_VALVES or z.zone_id in ZONE_TWINS:
                continue
            # v0.82.0: an aired room is not the radiant envelope — while a window
            # pause is on and for WINTER_AIRING_SETTLE after it the room air is
            # recovering from the window, not from the floor (a 5-min "lag" was
            # learned from exactly that). A None temp breaks the window.
            if z.paused:
                self._winter_aired[z.zone_id] = state.now
            aired = self._winter_aired.get(z.zone_id)
            settling = aired is not None and state.now - aired < WINTER_AIRING_SETTLE
            self.winter.observe(
                z.zone_id, now=state.now,
                temp=None if (z.paused or settling) else z.temp,
                outdoor=state.outdoor_temp, valve=z.heat_demand, solar=state.solar,
            )
            p = self.winter.get(z.zone_id)
            target = (
                round(state.house_setpoint + z.setpoint_offset, 1)
                if state.house_setpoint is not None else None
            )
            views[z.zone_id] = {
                "name": z.name,
                "temp": z.temp,
                "target": target,
                "valve": z.heat_demand,
                "enabled": z.enabled and not z.paused,
                "recovery_min": winter_recovery_minutes(
                    z.temp, target, state.outdoor_temp, p
                ),
                "a": round(p.a, 4), "k_h": round(p.k_h, 3),
                "lag_min": round(p.lag_min, 1),
                "n_a": p.n_a, "n_k": p.n_k, "n_lag": p.n_lag,
                "confidence": round(p.confidence(), 2),
            }
        self.winter_view = views

    def _build_split_view(self, state: HouseState) -> dict:
        """Project the split-AC trio's live state into a read-only observe view (#6).

        Pure projection from the snapshot (no writes, no controller), so it is safe
        every cycle even while deploy-dark. Reports each head's live mode/setpoint/
        temperature, the group's live refrigerant direction, and whether the heads
        are in a physically-unsatisfiable heat↔cool mix — which the Zennio KLIC-DD
        bus cannot itself flag. P0 has no controller, so this is observe-only.
        """
        members = split_members(state)
        heads = {
            z.zone_id: {
                "name": z.name,
                "entity": z.split_climate,
                "role": z.split_role,
                "mode": z.split_mode,
                "setpoint": z.split_setpoint,
                "temp": z.split_temp,
                "humidity": z.humidity,
                "fan_mode": z.split_fan_mode,
            }
            for z in members
        }
        modes = {(z.split_mode or "").lower() for z in members}
        conflict = split_mode_conflict(members)
        if conflict:
            direction = "conflict"
        elif SPLIT_HEAT_MODE in modes:
            direction = "heat"
        elif any(m in SPLIT_COOL_MODES for m in modes):
            direction = "cool"
        else:
            direction = "off"
        return {
            "enabled": split_ac_enabled(self.hass, self.entry),
            "group": SPLIT_GROUP,
            "direction": direction,
            "conflict": conflict,
            "heads": heads,
        }

    def _build_plan_view(self, state: HouseState, pure_outputs) -> PlanView:
        """Project the current state into the #11 plan view (read-only).

        Reuses the already-computed pure-policy outputs (preset/setpoint/cover
        opinions) and the live DutyState; never runs the stateful controllers,
        so it has no side effects and is safe to compute while deploy-dark.
        """
        cfg = state.config
        desired = merge_desired(pure_outputs)
        run_plan = _make_run_plan(cfg, self._forecast, state.now, state.outdoor_temp)
        duty_state = self._cooling.duty if self._cooling else DutyState()
        plan = build_plan(
            state, run_plan, desired, duty_state,
            list(self._forecast), cfg.lookahead,
        )
        # F3a: classify the house regime read-only (pure; deploy-dark safe). On
        # priors the ratio is mis-scaled, so it's trusted only for converged-k
        # zones; PEAK still keys off at_peak alone.
        load = house_load_index(
            state,
            default_a=COOL_GAIN_OUTDOOR, default_b=COOL_GAIN_SOLAR,
            default_c=COOL_GAIN_BASE, default_capacity=COOL_CAPACITY,
            k_conf_min=REGIME_K_CONF_MIN,
        )
        regime = select_regime(
            load, at_peak=plan.at_peak, free_cool=plan.free_cool,
            peak_ratio=cfg.regime_peak_ratio, medium_ratio=cfg.regime_medium_ratio,
        )
        # F3b: per-room 12h forward simulation + pre-cool (pure, plan-only).
        solar_curve, solar_model, elevations, azimuths = self._solar_forecast(state)
        solar_by_zone = self._zone_solar_curves(state, solar_curve, elevations, azimuths)
        trajectories = build_room_plans(
            state, self._room_params(state), list(self._forecast),
            solar_curve, cfg.lookahead,
            dt_min=PLAN_SIM_STEP_MIN, downsample_min=PLAN_SIM_DOWNSAMPLE_MIN,
            max_precool_depth=cfg.precool_max_depth,
            solar_by_zone=solar_by_zone,
        )
        # R4 (Tier-1): per-optimizer {enabled, active, inert_reason}. Enables come
        # from the switch/config reads (some need hass); active/reason are pure over
        # state+plan. Runs every cycle incl. deploy-dark so the graph is populated
        # before go-live (master off -> enabled features read "supervisor off").
        feature_graph = build_feature_graph(
            state, replace(plan, regime=regime),
            master_on=self.enabled,
            enabled={
                "rack_guard": state.rack_guard_enabled,
                "p1_guard": state.p1_guard_enabled,
                "steady_pacing": (
                    state.steady_pacing_enabled and state.paced_living_room
                ),
                "duty_cycle": state.duty_enabled,
                "precool": state.duty_enabled,
                "free_cool": state.free_cool_enabled,
                "windows_free_cool": windows_free_cool_enabled(self.hass, self.entry),
                "free_air": free_air_enabled(self.hass, self.entry),
                "pv_bias": (
                    pv_bias_enabled(self.hass, self.entry)
                    and state.fan_pacing_enabled
                ),
                "unified_planner": state.unified_planner_enabled,
                "shading": state.shading_enabled,
                "night": state.auto_setback,
            },
        )
        # F4c: surface the CACHED unified reference schedule (already attached to
        # the state by _maybe_refresh_schedule) — the same one the band controller
        # reads, so the sensor and the drive path never disagree.
        return replace(
            plan, regime=regime, g_house=load.g_house, k_house=load.k_house,
            load_ratio=load.load_ratio, room_trajectories=trajectories,
            solar_model=solar_model,
            solar_domain="seff" if solar_by_zone else "ghi",
            center_compositions=self._center_compositions(state),
            center_schedule=state.center_schedule,
            feature_graph=feature_graph,
        )

    def _maybe_refresh_schedule(self, state: HouseState) -> HouseState:
        """F4c Phase 6: keep a SLOW-moving cached reference schedule + attach it (and
        the planner-drive gate) to the state. Recompute at the forecast cadence, on
        an effective-mode change (so a #8 Via->Casa transition re-plans promptly), or
        when we have none yet — NOT every 30 s tick (the fast loop reads it forward
        via CenterSchedule.at). Computed regardless of the switch (for the plan-only
        sensor); the switch only gates whether the band controller USES it."""
        mode_key = (state.house_mode, state.mode_offset)
        due = (
            self._center_schedule_cache is None
            or self._schedule_ts is None
            or state.now - self._schedule_ts >= FORECAST_REFRESH
            or mode_key != self._schedule_mode
        )
        if due:
            solar_curve, solar_model, elevations, azimuths = self._solar_forecast(state)
            self._center_schedule_cache = self._center_schedule(
                state, solar_curve, solar_model,
                self._zone_solar_curves(state, solar_curve, elevations, azimuths),
            )
            self._schedule_ts = state.now
            self._schedule_mode = mode_key
        return replace(
            state,
            center_schedule=self._center_schedule_cache,
            unified_planner_enabled=unified_planner_enabled(self.hass, self.entry),
        )

    def _center_schedule(
        self, state: HouseState, solar_curve, solar_model, solar_by_zone=None
    ):
        """F4c Phase 5: build the unified per-leader band-center reference schedule
        by composing the shipping pure cores (schedule_precool / energy_precool /
        run_rest_durations / return_lead_time). PLAN-ONLY — returned on the plan
        view, consumed by nothing. Best-effort: never breaks the plan view."""
        cfg = state.config
        try:
            # PV shaping needs a REAL solar forecast + a PV-remaining reading;
            # otherwise the reference is just base + #9 pre-cool.
            pv_kwh = _num(self.hass, CONDOMINIO_PV_REMAINING)
            local = dt_util.now()
            frac = max(0.0, (1440 - (local.hour * 60 + local.minute)) / 1440.0)
            pv_active = solar_model != "flat" and pv_kwh is not None
            return plan_center_schedule(
                state, self._room_params(state), list(self._forecast), solar_curve,
                lookahead=cfg.lookahead, max_precool_depth=cfg.precool_max_depth,
                pv_active=pv_active, pv_kwh_remaining=pv_kwh,
                consumption_kwh_remaining=cfg.pv_daily_need_kwh * frac,
                pv_floor_rich=cfg.pv_floor_rich, pv_floor_poor=cfg.pv_floor_poor,
                pv_coast_relax=cfg.pv_coast_relax, pv_eff_fraction=cfg.pv_eff_fraction,
                pv_eff_min=cfg.pv_eff_min,
                eta=getattr(self.away_return, "eta", None),
                return_max_lead=cfg.return_max_lead, return_margin=cfg.return_margin,
                dt_min=PLAN_SIM_STEP_MIN,
                solar_by_zone=solar_by_zone,
            )
        except Exception:  # noqa: BLE001 - plan-only reference must never break the view
            _LOGGER.debug("Center-schedule build failed", exc_info=True)
            return None

    def _center_compositions(self, state: HouseState) -> dict:
        """F4c Phase 1 observability: the resolved band center per eligible cooling
        leader. R1: read from the annotated ZoneSnapshot fields — the SAME
        resolution the FanBandController slams — instead of a second copy of the
        eligibility + compose logic (the drift hazard R1 kills). Visible even
        deploy-dark, so each feature's contribution to the center is inspectable
        before actuation lights up."""
        if state.house_setpoint is None or state.mode_offset is None:
            return {}
        base = state.house_setpoint + state.mode_offset
        return {
            z.zone_id: {
                "center": round(z.resolved_center, 2),
                "base": round(base, 2),
                "source": z.center_source,
                "floored": z.center_floored,
                "planner_driven": z.planner_driven,
            }
            for z in state.zones.values()
            if z.resolved_center is not None
        }

    def _check_unresolved_centers(self, state: HouseState) -> None:
        """R1 loud fallback: an eligible cooling leader reaching an ACTUATING pass
        with no resolved_center means the annotate_centers call in _cycle was lost
        or misordered — the band would silently degrade to the base center (erasing
        a live pre-cool/PV shift without failing anything). WARN once per zone on
        the transition (pattern of _track_stale_temp); a resolved cycle clears it."""
        if state.house_setpoint is None or state.mode_offset is None:
            return
        free = _is_free_cooling(state)
        for z in state.zones.values():
            eligible = (
                _is_cooling_leader(z) and z.enabled and not z.paused and not free
                and not (z.bedroom and state.night_active)
            )
            if not eligible or z.resolved_center is not None:
                self._unresolved_center.discard(z.zone_id)
                continue
            if z.zone_id not in self._unresolved_center:
                self._unresolved_center.add(z.zone_id)
                _LOGGER.warning(
                    "Cooling leader %s reached an actuating pass with no resolved "
                    "band center — annotate_centers is missing/misordered in "
                    "_cycle; band control is degrading to the base center",
                    z.zone_id,
                )

    def _room_params(self, state: HouseState) -> dict[str, RoomParams]:
        """Per-leader RoomParams from the blended model on each ZoneSnapshot (prior
        until a room converges) — the same model the controller uses."""
        out: dict[str, RoomParams] = {}
        for z in state.zones.values():
            if not (z.climate and z.emitter == "fancoil" and z.fancoil_units and not z.follows):
                continue
            out[z.zone_id] = RoomParams(
                a=z.model_a if z.model_a is not None else COOL_GAIN_OUTDOOR,
                b=z.model_b if z.model_b is not None else COOL_GAIN_SOLAR,
                c=z.model_c if z.model_c is not None else COOL_GAIN_BASE,
                k=z.model_k if (z.model_k and z.model_k > 0) else COOL_CAPACITY,
                pulldown=COOL_PULLDOWN, fan_min=z.fan_min,
                # mirror the live RUN-fan sizing law so plan == actuation
                pulldown_hours=COOL_PULLDOWN_HOURS,
                run_floor=COOL_RUN_FAN_FLOOR,
                peak_outdoor=state.duty_peak_outdoor,
            )
        return out

    def _nowcast_actual(self, state: HouseState) -> float | None:
        """Live GHI anchor for the solar curve: the gw3000a pyranometer, else the
        Forecast.Solar PV power scaled to a GHI-equivalent (fallback only)."""
        if state.solar is not None:
            return state.solar
        pv = _num(self.hass, FORECASTSOLAR_POWER)
        return pv * FORECASTSOLAR_GHI_FACTOR if pv is not None else None

    def _solar_forecast(
        self, state: HouseState
    ) -> tuple[list[float], str, list[float], list[float]]:
        """Per-step solar estimate over the lookahead + a model marker + the
        per-step sun track (elevations, azimuths — STORY_SEFF §5, feeds the
        per-zone S_eff projection; empty lists on every flat path).

        F4a-v2 (opt-in OPT_SOLAR_FORECAST): sun elevation (astral) × clear-sky ×
        forecast cloud, then NOWCAST-ANCHORED to the live gw3000a (the regional
        cloud is unreliable here). Marker: `nowcast` when anchored, `forecast`
        when only the shape was available, `flat` (current solar) when disabled."""
        n = int(state.config.lookahead.total_seconds() / 60 // PLAN_SIM_STEP_MIN) + 1
        if not state.config.solar_forecast_enabled:
            cur = state.solar if state.solar is not None else 0.0
            return [cur] * n, "flat", [], []
        if _AstralObserver is None:  # astral unavailable -> flat fallback
            cur = state.solar if state.solar is not None else 0.0
            return [cur] * n, "flat", [], []
        try:
            obs = _AstralObserver(
                latitude=self.hass.config.latitude,
                longitude=self.hass.config.longitude,
                elevation=self.hass.config.elevation or 0.0,
            )
            elevations: list[float] = []
            azimuths: list[float] = []
            clouds: list[float | None] = []
            for i in range(n):
                when = state.now + timedelta(minutes=i * PLAN_SIM_STEP_MIN)
                elevations.append(_sun_elevation(obs, when))
                azimuths.append(_sun_azimuth(obs, when))
                clouds.append(_forecast_cloud_at(self._cloud, when))
            curve, anchored = solar_curve_v2(
                elevations=elevations, clouds=clouds, clear_sky_ghi=CLEAR_SKY_GHI,
                actual_now=self._nowcast_actual(state),
            )
            return curve, ("nowcast" if anchored else "forecast"), elevations, azimuths
        except Exception:  # noqa: BLE001 - solar estimate is best-effort -> fall back
            _LOGGER.debug("Solar forecast failed; using flat prior", exc_info=True)
            cur = state.solar if state.solar is not None else 0.0
            return [cur] * n, "flat", [], []

    def _zone_solar_curves(
        self, state: HouseState, solar_curve: list[float],
        elevations: list[float], azimuths: list[float],
    ) -> dict[str, list[float]]:
        """Per-zone S_eff curves over the planner horizon (STORY_SEFF §1.4).

        Geometry mode projects the sun track through each facade zone's current
        apertures; flat mode (empty track) propagates each zone's LIVE
        s_eff/GHI ratio so the plan never silently sims on the house curve
        while actuation runs on S_eff. Empty while the flag is dark — every
        consumer then .get-falls-back to the house curve, matching the dark
        GHI-identity actuation."""
        cfg = state.config
        if cfg is None or not cfg.seff_enabled:
            return {}
        apertures = zone_apertures(state.covers)
        if not apertures:
            return {}
        live_ratio: dict[str, float] = {}
        ghi = state.solar
        if ghi is not None and ghi > 0:
            for zid, cached in self.last_s_eff.items():
                if cached[0] is not None:
                    live_ratio[zid] = cached[0] / ghi
        return zone_solar_curves(
            solar_curve, elevations, azimuths, apertures, live_ratio
        )

    def _pv_bias_apply(self, state: HouseState) -> HouseState:
        """PV/energy-aware daily pre-cool (F4c-lite). Rank the next lookahead hours by
        cooling effectiveness (model × temp/solar forecast), overlay the daily
        solar-vs-consumption balance, and set pv_mode/floor so the band controller
        banks coolth in the efficient hours and defers in the hot evening. Works ONLY
        through the band center → requires fan_pacing; summer only; no BLOCCO/duty
        coupling. Best-effort: any failure yields no PV opinion.

        NOTE: keep pv_bias and regime coalescing (OPT_REGIME_ENABLED) from being on
        together for now — the coordinator decides RUN/REST off the BASE center while
        the band applies the PV-shifted one, so their composition is unverified."""
        self._pv_decision = None
        # center = the real band center (setpoint + mode_offset); the effectiveness
        # must be evaluated there, not at the bare setpoint. mode_offset is None in
        # Vacanza / return-waiting -> yield (cooling is building_protection anyway).
        if not (
            pv_bias_enabled(self.hass, self.entry)
            and fan_pacing_enabled(self.hass, self.entry)
            and state.season == SEASON_SUMMER
            and state.house_setpoint is not None
            and state.mode_offset is not None
        ):
            self._pv_since = None
            return state
        try:
            # The effectiveness ranking's solar dimension needs a REAL forecast curve;
            # the flat prior (OPT_SOLAR_FORECAST off) collapses the peak-defer shape.
            solar_curve, solar_marker, elevations, azimuths = self._solar_forecast(state)
            if not solar_curve or solar_marker == "flat":
                self._pv_since = None
                return state
            # STORY_SEFF §6 row 9: per-zone effectiveness averaged over the
            # leaders, each on its OWN S_eff curve — averaging b's with mixed
            # per-zone units against one GHI curve is exactly the silent mix
            # the consumer table kills. cooling_effectiveness is linear, so
            # with the house curve (dark / no facade zones) the zone mean is
            # numerically the old mean-model answer.
            solar_by_zone = self._zone_solar_curves(
                state, solar_curve, elevations, azimuths
            )
            params = self._room_params(state)
            center = state.house_setpoint + state.mode_offset
            eff: list[float] = []
            for i, s in enumerate(solar_curve):
                when = state.now + timedelta(minutes=i * PLAN_SIM_STEP_MIN)
                t_out = _forecast_temp_at(self._forecast, when)
                if t_out is None:
                    t_out = state.outdoor_temp
                if params:
                    vals = [
                        cooling_effectiveness(
                            center, t_out,
                            _solar_at(solar_by_zone.get(zid), i) if zid in solar_by_zone else s,
                            a=p.a, b=p.b, c=p.c, k=p.k,
                        )
                        for zid, p in params.items()
                    ]
                    eff.append(sum(vals) / len(vals))
                else:
                    eff.append(cooling_effectiveness(
                        center, t_out, s,
                        a=COOL_GAIN_OUTDOOR, b=COOL_GAIN_SOLAR,
                        c=COOL_GAIN_BASE, k=COOL_CAPACITY,
                    ))
            cfg = state.config
            pv_kwh = _num(self.hass, CONDOMINIO_PV_REMAINING)
            local = dt_util.now()  # LOCAL day clock (state.now is UTC)
            frac_remaining = max(0.0, (1440 - (local.hour * 60 + local.minute)) / 1440.0)
            raw = energy_precool_decision(
                effectiveness=eff, now_index=0,
                pv_kwh_remaining=pv_kwh,
                consumption_kwh_remaining=cfg.pv_daily_need_kwh * frac_remaining,
                eff_fraction=cfg.pv_eff_fraction,
                eff_min=cfg.pv_eff_min,
                floor_rich=cfg.pv_floor_rich,
                floor_poor=cfg.pv_floor_poor,
            )
        except Exception:  # noqa: BLE001 - PV bias is best-effort, never break the cycle
            _LOGGER.debug("PV bias failed; no opinion this cycle", exc_info=True)
            self._pv_since = None
            return state
        # Min-dwell anti-thrash: hold the previous decision when the mode would flip
        # before PV_BIAS_MIN_DWELL elapses (a mode flip jumps the center ~2°C >> band,
        # which would slam the valve). state.now is UTC — fine for a duration.
        prev = self._pv_decision if self._pv_since is not None else None
        if (
            prev is not None and prev.mode != raw.mode
            and state.now - self._pv_since < PV_BIAS_MIN_DWELL
        ):
            decision = prev
        else:
            decision = raw
            if self._pv_since is None or (prev is not None and prev.mode != raw.mode):
                self._pv_since = state.now
        self._pv_decision = decision
        return replace(
            state, pv_mode=decision.mode, pv_floor=decision.floor,
            pv_coast_relax=state.config.pv_coast_relax,
        )

    def _track_fan_off(self, lever: str, desired, current) -> None:
        """Watchdog: count consecutive actuating cycles a fan is commanded >0%
        but reads OFF (delivered 0). The reconcile re-asserts on its own; this
        exists because the failure mode is INVISIBLE comfort loss — the valve
        interlock keeps the zone from cooling while every setpoint looks right
        (padronale 2026-07-02/03). WARN once on the crossing; recovery clears."""
        try:
            want_on = desired is not None and float(desired) > 0
        except (TypeError, ValueError):
            want_on = False
        if not want_on or current != 0:
            self._fan_off.pop(lever, None)
            return
        n = self._fan_off.get(lever, 0) + 1
        self._fan_off[lever] = n
        if n == RUN_FAN_OFF_WARN_CYCLES:  # log once, on the crossing
            _LOGGER.warning(
                "Fan %s has been commanded to %s%% but has read OFF for %d "
                "consecutive cycles — its zone is NOT cooling (the KNX fancoil "
                "interlock holds the valve closed while the fan is off)",
                lever.partition(":")[2], desired, n,
            )

    async def _stranded_fan_watchdog(self, state: HouseState) -> None:
        """Self-heal a fan stranded OFF (dead-fan-at-wake class, v0.56.0).

        A KNX fancoil in AUTO does NOT restart a fan whose switch object was
        written OFF (a #2b silence, or a band REST that then handed the zone
        back to AUTO), and the interlock holds that zone's EV valve shut — so
        the room silently never cools while every setpoint reads right
        (padronale 2026-07-12: a dead zone 09:31→16:04, hvac_levers=0
        throughout, invisible). Closes the whole class (window-close restore,
        crash-reboot, any stranding not covered by the #2b / fail-safe re-arms):
        a cooled leader we are NOT band-managing (manuale off) whose fan reads
        OFF and whose valve reads CLOSED, while the room is genuinely above its
        OWN thermostat setpoint, in summer, enabled, un-paused, not
        free-cooling, NOT parked in building_protection, for STRANDED_FAN_CYCLES
        consecutive actuating cycles → one fan turn_on (retried every
        STRANDED_FAN_CYCLES until it takes; KNX AUTO re-drives the % once alive)
        + WARN once per episode.

        Gated on temp > setpoint + tolerance so it can NEVER fight KNX's
        legitimate satisfied-stop: a satisfied room reads temp ≤ setpoint, so the
        counter never accrues. Reuses the _track_fan_off / _stale_temp pattern.
        """
        free = _is_free_cooling(state)
        summer = state.season == SEASON_SUMMER
        # A deliberate DEEP SETBACK (Vacanza, and #8 return-precond's effective-
        # Vacanza WAITING phase) drives building_protection with NO setpoint push
        # (mode_offset is None), so the thermostat's live target stays stale-low
        # while the force-closed BP valve reads exactly like a stranded fan — yet
        # the whole house is MEANT to coast warm. Yield the watchdog entirely
        # there (mirrors _pv_bias_apply / active_cooling_leaders, which all bail
        # when mode_offset is None). Adversarial review 2026-07-12 (MAJOR): else
        # it would spin fans in an empty, deep-setback house every ~5 min forever,
        # invisibly (outside the arbiter) — the exact "fan runs when it shouldn't".
        active_mode = state.mode_offset is not None
        seen: set[str] = set()
        for z in state.zones.values():
            cs = self.hass.states.get(z.climate) if z.climate else None
            # A zone parked in building_protection (any source: #10, #4, #5, or a
            # conceded manual BP with the house still in an active mode) has its
            # valve intentionally shut — never a stranded fan. Belt-and-braces to
            # the mode gate above for any BP source reachable with mode_offset set.
            preset = cs.attributes.get(ATTR_PRESET_MODE) if cs is not None else None
            zone_ok = (
                active_mode
                and _is_cooling_leader(z)
                and z.enabled
                and not z.paused
                and not free
                and summer
                and not (z.bedroom and state.night_active)  # #2b owns it at night
                and not z.manuale_on                        # we are not managing it
                and preset != PRESET_BUILDING_PROTECTION    # BP-parked: valve shut by design
                and z.demand is False                       # valve CLOSED (None -> skip)
                and z.temp is not None
            )
            # setpoint the thermostat is regulating to right now (its live target
            # temperature) — the ground truth for 'is this room calling', not the
            # band center (which may not even drive this zone with fan_pacing off).
            setpoint = (
                _finite(cs.attributes.get(ATTR_TEMPERATURE))
                if (zone_ok and cs is not None) else None
            )
            warm = (
                setpoint is not None
                and z.temp > setpoint + DEFAULT_SETPOINT_TOLERANCE
            )
            for fan, _manuale in z.fancoil_units:
                lever = fan_lever(fan)
                seen.add(lever)
                stranded = warm and self._read_current(lever) == 0
                if not stranded:
                    self._stranded_fan.pop(lever, None)
                    continue
                n = self._stranded_fan.get(lever, 0) + 1
                self._stranded_fan[lever] = n
                if n % STRANDED_FAN_CYCLES != 0:
                    continue  # below threshold / between retries
                if n == STRANDED_FAN_CYCLES:  # once, on the first crossing
                    _LOGGER.warning(
                        "Fan %s reads OFF with its valve CLOSED while %s is %.1f°C, "
                        "above its %.1f°C setpoint, and we are not managing it "
                        "(manuale off) — reviving it (a KNX fancoil in AUTO will "
                        "not restart a fan whose switch object was left off)",
                        fan, z.zone_id, z.temp, setpoint,
                    )
                await self._call(
                    FAN_DOMAIN, SERVICE_TURN_ON,
                    {ATTR_ENTITY_ID: fan, ATTR_PERCENTAGE: NIGHT_GUARD_FAN_PCT},
                )
        # Forget levers no longer in play (season flip / zone released) so a later
        # episode restarts fresh — mirrors the _fan_off episode-continuity prune.
        self._stranded_fan = {k: v for k, v in self._stranded_fan.items() if k in seen}

    async def _reconcile_lever(self, lever: str, target, state: HouseState) -> None:
        current = self._read_current(lever)
        if lever.startswith("fan:"):
            self._track_fan_off(lever, target, current)
        # Cover position is numeric and never lands exactly on the commanded value,
        # so it gets a wider tolerance than a setpoint.
        tolerance = (
            SHADE_POSITION_TOLERANCE
            if lever.startswith("cover:")
            else DEFAULT_SETPOINT_TOLERANCE
        )
        result = reconcile(
            target, current, self._lever_states.get(lever, LeverState()), state.now,
            tolerance=tolerance,
            # The global cooling block must always be releasable/assertable by the
            # engine: never concede it to a phantom "manual" change from bus noise.
            allow_override=lever != BLOCCO_LEVER,
            # v0.94.0: give our write time to echo before a diverged read counts
            # as a re-assert (event bursts used to concede 16 levers in ~85 ms).
            min_reassert_interval=DEFAULT_MIN_REASSERT_INTERVAL,
        )
        self._lever_states[lever] = result.state
        # B2: record the decision + warn on the transition INTO a manual-override
        # concession (the #1 documented robustness risk on this lossy KNX bus —
        # a lever we've handed back to a human until the backoff expires).
        prev = self._lever_decisions.get(lever)
        if result.note == "override" and (prev is None or prev.get("note") != "override"):
            _LOGGER.warning(
                "Lever %s conceded to a manual override until %s "
                "(wanted %s, read %s) — not re-asserting until the backoff expires",
                lever, result.state.override_until, target, current,
            )
        self._lever_decisions[lever] = {
            "note": result.note,
            "desired": target,
            "current": current,
            "written": result.state.written,
            "attempts": result.state.attempts,
            "override_until": result.state.override_until,
            "wrote": result.write,
        }
        if result.write is not None:
            await self._dispatch_write(lever, result.write)

    # -- lever I/O ------------------------------------------------------------
    def _read_current(self, lever: str):
        if lever == BLOCCO_LEVER:
            s = self.hass.states.get(CONSENSO_BLOCCO)
            return s.state if s is not None else None
        kind, _, entity = lever.partition(":")
        s = self.hass.states.get(entity)
        if s is None:
            return None
        if kind == "preset":
            return s.attributes.get(ATTR_PRESET_MODE)
        if kind == "temperature":
            return s.attributes.get(ATTR_TEMPERATURE)
        if kind == "hvac_mode":
            # For a climate the operation mode IS the entity state (off/cool/dry/
            # fan_only/heat/auto), not an attribute. unavailable/unknown falls
            # through to reconcile as transient.
            return s.state
        if kind == "fan_mode":
            # Split fan speed is a STRING enum ON the climate (off/low/medium/
            # high) — distinct from the fancoil `fan:` percentage lever.
            return s.attributes.get(ATTR_FAN_MODE)
        if kind == "fan":
            # Compare on the DELIVERED airflow, not the retained % attribute: an
            # OFF fan still reports the last bus percentage, so a fan silenced
            # overnight read "satisfied" against a RUN command with the same %
            # and was never turned back on — and the KNX fancoil controller
            # holds the EV valve CLOSED while the fan is off, so the zone never
            # cooled (padronale, proven live 2026-07-02/03). OFF delivers 0%;
            # anything not on/off stays None → reconcile treats it as transient.
            if s.state == STATE_OFF:
                return 0
            if s.state == STATE_ON:
                return s.attributes.get(ATTR_PERCENTAGE)
            return None
        if kind in ("fan_power", "power"):
            # v0.79.0: the fan's ON/OFF switch object alone (on / off).
            return s.state if s.state in (STATE_ON, STATE_OFF) else None
        if kind == "cover":
            # position-controlled shading: compare on current_position (0-100).
            pos = s.attributes.get(ATTR_CURRENT_POSITION)
            if pos is not None:
                return pos
            # B4: a cover with no position support reports only open/closed — map
            # it so reconcile can still compare against a numeric target
            # (0 = closed/down, 100 = open). Anything else stays None → transient.
            if s.state == STATE_CLOSED:
                return 0
            if s.state == STATE_OPEN:
                return 100
            return None
        if kind == "switch":
            return s.state  # on / off (e.g. a fancoil manuale switch)
        return None

    async def _dispatch_write(self, lever: str, value) -> None:
        if lever == BLOCCO_LEVER:
            await self._call_switch(CONSENSO_BLOCCO, on=str(value) == STATE_ON)
            return
        kind, _, entity = lever.partition(":")
        if kind == "preset":
            await self._call(
                CLIMATE_DOMAIN, SERVICE_SET_PRESET_MODE,
                {ATTR_ENTITY_ID: entity, ATTR_PRESET_MODE: value},
            )
        elif kind == "temperature":
            await self._call(
                CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE,
                {ATTR_ENTITY_ID: entity, ATTR_TEMPERATURE: float(value)},
            )
        elif kind == "hvac_mode":
            # Split-AC operation mode (off/cool/dry/fan_only/heat/auto);
            # set_hvac_mode('off') is the on/off lever too.
            await self._call(
                CLIMATE_DOMAIN, SERVICE_SET_HVAC_MODE,
                {ATTR_ENTITY_ID: entity, ATTR_HVAC_MODE: value},
            )
        elif kind == "fan_mode":
            await self._call(
                CLIMATE_DOMAIN, SERVICE_SET_FAN_MODE,
                {ATTR_ENTITY_ID: entity, ATTR_FAN_MODE: value},
            )
        elif kind == "power":
            # v0.87.0 plain on/off device (cellar plug fan): no percentage.
            await self._call(
                entity.partition(".")[0],
                SERVICE_TURN_ON if str(value) == STATE_ON else SERVICE_TURN_OFF,
                {ATTR_ENTITY_ID: entity},
            )
        elif kind == "fan_power":
            # v0.79.0 winter fancoils-off. OFF: the winter owner now HOLDS this
            # fan off, so no dead-fan re-arm is owed (the fail-safe must not spin
            # it up on an unload in winter); the summer hand-back is the owner's
            # explicit "on". ON: a live fan for KNX AUTO to drive.
            if str(value) == STATE_OFF:
                self._fans_turned_off.discard(entity)
                await self._call(FAN_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: entity})
            else:
                await self._call(
                    FAN_DOMAIN, SERVICE_TURN_ON,
                    {ATTR_ENTITY_ID: entity, ATTR_PERCENTAGE: NIGHT_GUARD_FAN_PCT},
                )
        elif kind == "fan":
            # Assert the on/off STATE together with the % — set_percentage alone
            # left an off fan off when the bus already held the commanded %
            # (the read-side blindness above), and the KNX valve interlock then
            # kept the zone from cooling. These fans have SEPARATE switch and
            # speed group objects (knx_fancoil_all.yaml: switch 5/0/x, speed
            # 5/4/x; xknx turn_off writes ONLY the switch GA), so a 0-command
            # dispatches BOTH: turn_off asserts the verifiable OFF state, then
            # set_percentage(0) disarms the retained speed so an external ON
            # (wall press) resumes silent, not at the last RUN %.
            pct = int(float(value))
            if pct > 0:
                # v0.72.0: NOT discarded from _fans_turned_off here — the fan
                # actuator drops it only once a live read CONFIRMS it ON, so a
                # dropped KNX telegram cannot lose a fan that still needs re-arm.
                await self._call(
                    FAN_DOMAIN, SERVICE_TURN_ON,
                    {ATTR_ENTITY_ID: entity, ATTR_PERCENTAGE: pct},
                )
            else:
                # Track that WE switched this fan off: KNX AUTO won't restart it,
                # so the fail-safe must re-arm it on hand-back (dead-fan-at-wake).
                self._fans_turned_off.add(entity)
                await self._call(
                    FAN_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: entity}
                )
                await self._call(
                    FAN_DOMAIN, SERVICE_SET_PERCENTAGE,
                    {ATTR_ENTITY_ID: entity, ATTR_PERCENTAGE: 0},
                )
        elif kind == "cover":
            # Numeric target -> drive to that position; legacy "closed" -> close.
            if str(value) == STATE_CLOSED:
                await self._call(
                    COVER_DOMAIN, SERVICE_CLOSE_COVER, {ATTR_ENTITY_ID: entity}
                )
            else:
                await self._call(
                    COVER_DOMAIN, SERVICE_SET_COVER_POSITION,
                    {ATTR_ENTITY_ID: entity, ATTR_POSITION: int(float(value))},
                )
        elif kind == "switch":
            await self._call_switch(entity, on=str(value) == STATE_ON)

    async def _call(self, domain: str, service: str, data: dict) -> None:
        # C5: bound the write so a wedged KNX call can't stall the whole cycle. On
        # timeout the reconcile re-asserts next cycle. wait_for cancels the inner
        # call, so a partial write self-heals on the next pass.
        try:
            await asyncio.wait_for(
                self.hass.services.async_call(domain, service, data, blocking=True),
                LEVER_CALL_TIMEOUT,
            )
        except TimeoutError:
            _LOGGER.warning(
                "Lever write %s.%s (%s) timed out after %ss; moving on",
                domain, service, data.get(ATTR_ENTITY_ID), LEVER_CALL_TIMEOUT,
            )

    async def _call_switch(self, entity_id: str, *, on: bool) -> None:
        await self._call(
            "switch", SERVICE_TURN_ON if on else SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: entity_id},
        )

    # -- forecast (#9 planner) ------------------------------------------------
    def _weather_entity(self) -> str | None:
        """Configured weather entity, else the default, else any weather.*."""
        configured = self.entry.options.get(OPT_WEATHER_ENTITY) or WEATHER_ENTITY_DEFAULT
        if self.hass.states.get(configured) is not None:
            return configured
        for eid in self.hass.states.async_entity_ids("weather"):
            return eid
        return None

    async def _maybe_refresh_forecast(self) -> None:
        """Re-fetch the hourly forecast at most every FORECAST_REFRESH; best-effort."""
        now = dt_util.utcnow()
        if self._forecast_ts is not None and now - self._forecast_ts < FORECAST_REFRESH:
            return
        self._forecast_ts = now  # stamp first so a failure doesn't hammer the service
        entity = self._weather_entity()
        if not entity:
            self._forecast = []
            return
        try:
            resp = await self.hass.services.async_call(
                "weather", "get_forecasts",
                {"type": "hourly", ATTR_ENTITY_ID: entity},
                blocking=True, return_response=True,
            )
        except Exception:  # noqa: BLE001 - forecast is best-effort, never fatal
            _LOGGER.debug("Forecast fetch failed for %s", entity, exc_info=True)
            return
        entries = (resp or {}).get(entity, {}).get("forecast") or []
        parsed: list[tuple] = []
        clouds: list[tuple] = []
        for item in entries:
            temp = item.get("temperature")
            when = dt_util.parse_datetime(item.get("datetime") or "")
            if temp is not None and when is not None:
                try:
                    parsed.append((when, float(temp)))
                except (TypeError, ValueError):
                    continue
                # F4a: capture cloud cover (0-1) for the solar estimate; often absent.
                cc = item.get("cloud_coverage")
                clouds.append((when, float(cc) / 100.0 if cc is not None else None))
        # B4: `_forecast_temp_at` / `_forecast_cloud_at` early-break assuming the
        # lists are time-sorted; the weather integration usually returns them so,
        # but sort defensively so an out-of-order response can't truncate the scan.
        parsed.sort(key=lambda wt: wt[0])
        clouds.sort(key=lambda wc: wc[0])
        self._forecast = parsed
        self._cloud = clouds

    # -- fail-safe ------------------------------------------------------------
    async def _release_blocco(self) -> None:
        """Raw UNCONDITIONAL release of the central cooling block. The caller
        holds self._lock. Never gates on the read — a transient
        `unavailable`/`unknown` KNX value (the lossy-bus ambiguity `reconcile`
        distrusts) must not skip the release while the object is physically
        blocked. Turning an already-off switch off is a harmless no-op.
        """
        try:
            await self._call_switch(CONSENSO_BLOCCO, on=False)
        except Exception:  # noqa: BLE001 - the safety release must never raise
            _LOGGER.exception("Could not release %s", CONSENSO_BLOCCO)

    async def _restore_presets(self) -> None:
        """Fail-safe (B1): hand every zone the supervisor slammed into
        building_protection back to the neutral `auto` preset, so no zone is ever
        left unable to condition with no supervisor alive (the `_startup_resync`
        self-heals a normal restart, but NOT integration removal/disable).

        Only touches zones currently in building_protection — the specific harm the
        invariant names ("no lingering building_protection"). SKIPS zones that
        SHOULD stay in it: #10-disabled and window-paused. The caller holds
        self._lock; each write is guarded (the fail-safe must never raise).

        NB: a KNX setpoint the #3 band may have slammed is NOT restored here — there
        is no recorded native baseline to restore it to; preset=auto hands local
        scheduling back. Tracked separately in the engine-hardening backlog.
        """
        window = getattr(self.coordinator, "window", None)
        paused = getattr(window, "paused", None) or set()
        for zone_id, zone in ZONES.items():
            climate = zone.get("climate")
            if not climate or zone.get("emitter") not in PRESET_CONTROLLABLE_EMITTERS:
                continue
            state = self.hass.states.get(climate)
            if (
                state is None
                or state.attributes.get(ATTR_PRESET_MODE) != PRESET_BUILDING_PROTECTION
            ):
                continue  # only un-stick a LINGERING building_protection
            if zone_id in paused or is_zone_disabled(self.hass, self.entry, zone_id):
                continue  # #10-disabled / window-paused zones SHOULD stay in BP
            try:
                await self._call(
                    CLIMATE_DOMAIN, SERVICE_SET_PRESET_MODE,
                    {ATTR_ENTITY_ID: climate, ATTR_PRESET_MODE: PRESET_AUTO},
                )
            except Exception:  # noqa: BLE001 - fail-safe must not raise
                _LOGGER.exception("Fail-safe: could not restore preset for %s", climate)

    async def _split_fail_safe(self) -> None:
        """Fail-safe (#6): hand the split heads to a safe, self-supervising baseline.

        ONLY for heads we were actually managing — detected by a committed
        `hvac_mode:` lever state. A deploy-dark unload (the controller never wrote a
        split) therefore leaves the heads in the user's manual state, untouched.

        A split given a mode+setpoint is its own thermostat, so the wine head
        (role ``storage``) is left in ``cool`` at its configured setpoint — a
        self-regulating dead-man that keeps protecting the cellar with no supervisor
        alive — unless the owner excluded it (v0.99.0, switch.cellar_split OFF):
        then it is not written at all. Every other managed head (palestra) goes
        ``off``. Garage is never managed, so it is never here. Each write is guarded; the caller holds the
        lock, and the lever state is dropped so a queued cycle can't re-assert.
        """
        managed = {lev for lev in self._lever_states if lev.startswith("hvac_mode:")}
        if not managed:
            return
        setpoint = SupervisorConfig.from_options(self.entry.options).split_cantina_setpoint
        # v0.99.0: an owner-excluded wine head (switch.cellar_split OFF) stays off —
        # no dead-man restart. Snapshot from the last cycle: on unload the switch
        # entity is already torn down when this runs.
        split = getattr(self.coordinator, "split", None)
        cellar_excluded = bool(getattr(split, "cellar_head_excluded", False))
        for zone_id, zone in ZONES.items():
            if zone.get("ac_group") != SPLIT_GROUP:
                continue
            entity = zone.get("split_climate") or (
                zone.get("climate") if zone.get("emitter") == "split_ac" else None
            )
            if entity is None or hvac_mode_lever(entity) not in managed:
                continue
            try:
                if zone.get("split_role") == SPLIT_ROLE_STORAGE and cellar_excluded:
                    pass               # excluded: never restarted by the hand-back
                elif zone.get("split_role") == SPLIT_ROLE_STORAGE:
                    await self._call(
                        CLIMATE_DOMAIN, SERVICE_SET_HVAC_MODE,
                        {ATTR_ENTITY_ID: entity, ATTR_HVAC_MODE: "cool"},
                    )
                    await self._call(
                        CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE,
                        {ATTR_ENTITY_ID: entity, ATTR_TEMPERATURE: float(setpoint)},
                    )
                else:
                    await self._call(
                        CLIMATE_DOMAIN, SERVICE_SET_HVAC_MODE,
                        {ATTR_ENTITY_ID: entity, ATTR_HVAC_MODE: "off"},
                    )
            except Exception:  # noqa: BLE001 - fail-safe must not raise
                _LOGGER.exception("Fail-safe: could not hand back split %s", entity)
            # Drop our lever state so a cycle queued behind the hand-back can't
            # re-assert the managed mode/setpoint/fan afterwards.
            for lev in (
                hvac_mode_lever(entity),
                temperature_lever(entity),
                fan_mode_lever(entity),
            ):
                self._lever_states.pop(lev, None)

    async def _gym_fail_safe(self) -> None:
        """Hand the bathroom dehumidifier back (v0.90.0): restore the plug state
        snapshotted at our first write. Never taken (deploy-dark) -> untouched.
        The lever state is dropped so a queued cycle can't re-assert it."""
        gym = getattr(self.coordinator, "gym", None)
        if gym is None:
            return
        for entity, value in gym.failsafe_power().items():
            try:
                await self._call(
                    entity.partition(".")[0],
                    SERVICE_TURN_ON if value == STATE_ON else SERVICE_TURN_OFF,
                    {ATTR_ENTITY_ID: entity},
                )
            except Exception:  # noqa: BLE001 - fail-safe must not raise
                _LOGGER.exception("Fail-safe: could not hand back %s", entity)
            self._lever_states.pop(power_lever(entity), None)
        gym.handed_back()

    async def async_release_gym(self) -> None:
        """`switch.gym_damp` turned off: hand the dehumidifier back now,
        serialized against cycles (the controller emits nothing afterwards)."""
        async with self._lock:
            await self._gym_fail_safe()

    async def async_release_blocco(self) -> None:
        """Boot / external safe baseline: release the block, SERIALIZED against
        cycles (so an in-flight cycle can't re-block after us). Skips only when
        the KNX entity isn't present yet — a cold boot before its integration
        loaded; nothing to target, and _startup_resync re-runs this once it is.
        """
        if self.hass.states.get(CONSENSO_BLOCCO) is None:
            return
        async with self._lock:
            await self._release_blocco()

    async def async_release_orphan_guard_manuals(self) -> None:
        """Boot safe baseline: hand back guard `manuale` switches nobody owns.

        The two guards are the ONLY owners of GUARD_MANUALE_SWITCHES, and at HA
        start every guard latch is empty by construction — so a switch found ON
        here belongs to a pre-restart episode whose in-memory state is gone. Its
        `_release` short-circuits on that empty latch, the stranded-fan watchdog
        is deliberately blind while `manuale` is ON, and no lever claims it: the
        fan would stay pinned in manual at whatever the dead guard last commanded,
        forever. Live 2026-08-16: a restart left the rack fan at 67 % in manual
        with both guards inert.

        Only ever RELEASES (never asserts), and leaves the fan itself alive —
        `_call_switch(off)` touches the manuale object, not the fan's on/off
        object, so KNX AUTO takes the % straight back. Serialized against cycles
        like the other boot hooks; a guard that genuinely wants the switch simply
        re-asserts it on its next cycle.
        """
        async with self._lock:
            for manuale in GUARD_MANUALE_SWITCHES:
                s = self.hass.states.get(manuale)
                if s is None or s.state != STATE_ON:
                    continue
                _LOGGER.warning(
                    "Boot resync: releasing orphaned guard manual override %s "
                    "(no guard latch survived the restart)", manuale,
                )
                try:
                    await self._call_switch(manuale, on=False)
                except Exception:  # noqa: BLE001 - boot resync must not raise
                    _LOGGER.exception("Boot resync: could not release %s", manuale)

    async def async_fail_safe(self) -> None:
        """Hand the villa back to native KNX: release the central cooling block
        AND release every fancoil from MANUAL (fans → AUTO), unconditionally.

        Invariant: the villa must never stay globally blocked, nor with a fan
        pinned in manual, without the supervisor alive.

        Serialized against an in-flight cycle so its lever writes can never land
        AFTER our release — but bounded, so a wedged cycle can never make the
        hand-back hang: after `_FAILSAFE_LOCK_TIMEOUT` we release regardless.
        """
        # Invalidate any cycle already queued on the lock: it captured the old epoch
        # and will abort after we release, so it can't re-block/re-slam post-hand-back
        # (works even on master-OFF, where the engine stays alive and `_stopped` is
        # never set). Bump BEFORE acquiring so a queued cycle sees the new value.
        self._epoch += 1
        locked = False
        try:
            await asyncio.wait_for(
                self._lock.acquire(), timeout=_FAILSAFE_LOCK_TIMEOUT
            )
            locked = True
        except TimeoutError:
            _LOGGER.warning("Fail-safe: cycle lock busy; releasing without it")
        try:
            await self._release_blocco()
            # Release every fancoil manuale UNCONDITIONALLY too (fans -> AUTO):
            # same fail-open rationale as the block — a stale read must not leave
            # a fan pinned in manual with the supervisor gone.
            for zone in ZONES.values():
                for fan in zone.get("fancoils") or []:
                    manuale = _manuale_switch(fan)
                    try:
                        await self._call_switch(manuale, on=False)
                    except Exception:  # noqa: BLE001 - fail-safe must not raise
                        _LOGGER.exception("Fail-safe: could not release %s", manuale)
            # Dead-fan-at-wake (v0.56.0): releasing manuale returns each fan to
            # KNX AUTO — but AUTO will NOT restart a fan whose switch object WE
            # wrote off (a #2b silence / a band REST), so "fans -> AUTO" would
            # hand back a DEAD fan (valve interlocked shut, the zone silently not
            # cooling). Re-arm every fan the supervisor switched off this session
            # (AUTO re-drives the % once it is alive). Tracked in-memory because
            # the live fan reads are gone on the unload path.
            for fan in sorted(self._fans_turned_off):
                try:
                    await self._call(
                        FAN_DOMAIN, SERVICE_TURN_ON,
                        {ATTR_ENTITY_ID: fan, ATTR_PERCENTAGE: NIGHT_GUARD_FAN_PCT},
                    )
                except Exception:  # noqa: BLE001 - fail-safe must not raise
                    _LOGGER.exception("Fail-safe: could not re-arm fan %s", fan)
            self._fans_turned_off.clear()
            # #2b (v0.54.0): restore any bedroom setpoint the night heat-guard
            # nudged for chilled water — a guard-displaced setpoint (threshold−
            # drop, colder than the mode target) must not outlive the supervisor
            # (with the manuale just released the fan is back in AUTO ~100%, so a
            # lingering cold setpoint would overcool a bedroom LOUDLY all night).
            night = getattr(self.coordinator, "night", None)
            if night is not None:
                try:
                    targets = night.failsafe_setpoints()
                except Exception:  # noqa: BLE001 - fail-safe must not raise
                    _LOGGER.exception("Fail-safe: night-guard setpoint targets failed")
                    targets = {}
                for climate, target in targets.items():
                    try:
                        await self._call(
                            CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE,
                            {ATTR_ENTITY_ID: climate, ATTR_TEMPERATURE: float(target)},
                        )
                    except Exception:  # noqa: BLE001 - fail-safe must not raise
                        _LOGGER.exception(
                            "Fail-safe: could not restore the setpoint for %s", climate
                        )
                    # Drop our lever state so a cycle queued behind the hand-back
                    # can't re-assert the nudge afterwards (split fail-safe pattern).
                    self._lever_states.pop(temperature_lever(climate), None)
            # Rack guard: restore the pre-nudge P1 target even if entity
            # platforms have already been torn down.
            rack = getattr(self.coordinator, "rack", None)
            if rack is not None:
                try:
                    rack_targets = rack.failsafe_setpoints()
                except Exception:  # noqa: BLE001 - fail-safe must continue
                    _LOGGER.exception("Fail-safe: rack-guard setpoint targets failed")
                    rack_targets = {}
                for climate, target in rack_targets.items():
                    try:
                        await self._call(
                            CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE,
                            {ATTR_ENTITY_ID: climate, ATTR_TEMPERATURE: float(target)},
                        )
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception(
                            "Fail-safe: could not restore rack setpoint for %s", climate
                        )
                    self._lever_states.pop(temperature_lever(climate), None)
            # P1 guard: restore the pre-nudge P1 + office targets it displaced when
            # it forced both fans (same reasoning as the rack block above).
            p1_guard = getattr(self.coordinator, "p1_guard", None)
            if p1_guard is not None:
                try:
                    p1_targets = p1_guard.failsafe_setpoints()
                except Exception:  # noqa: BLE001 - fail-safe must continue
                    _LOGGER.exception("Fail-safe: P1-guard setpoint targets failed")
                    p1_targets = {}
                for climate, target in p1_targets.items():
                    try:
                        await self._call(
                            CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE,
                            {ATTR_ENTITY_ID: climate, ATTR_TEMPERATURE: float(target)},
                        )
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception(
                            "Fail-safe: could not restore P1-guard setpoint for %s",
                            climate,
                        )
                    self._lever_states.pop(temperature_lever(climate), None)
            # v0.75.1 demand shedding: restore the base setpoint (snapshotted at
            # shed time) of any room the shed controller lifted — a lifted
            # setpoint must not outlive the supervisor (same pattern as above).
            if self._shed is not None:
                try:
                    shed_targets = self._shed.failsafe_setpoints()
                except Exception:  # noqa: BLE001 - fail-safe must continue
                    _LOGGER.exception("Fail-safe: demand-shed setpoint targets failed")
                    shed_targets = {}
                for climate, target in shed_targets.items():
                    try:
                        await self._call(
                            CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE,
                            {ATTR_ENTITY_ID: climate, ATTR_TEMPERATURE: float(target)},
                        )
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception(
                            "Fail-safe: could not restore shed setpoint for %s", climate
                        )
                    self._lever_states.pop(temperature_lever(climate), None)
            # B1: un-stick any zone left in building_protection (skip #10-disabled +
            # window-paused, which SHOULD stay in it) -> neutral `auto` preset.
            await self._restore_presets()
            # #6: hand the split heads back — ONLY those we were managing (a
            # committed lever), so a deploy-dark unload never actuates an untouched
            # split. Cantina stays a self-regulating dead-man (cool @ setpoint); the
            # comfort head (palestra) goes off. Garage is never ours -> never touched.
            await self._split_fail_safe()
            # v0.90.0 gym damp: put the dehumidifier plug back as we found it.
            await self._gym_fail_safe()
        finally:
            if locked:
                self._lock.release()
        # F2: persist the learned models LAST (after lever release), best-effort —
        # a corrupt/half-written file must never block the BLOCCO/manuale release.
        if self._model_store is not None:
            try:
                await self._model_store.async_save(self.thermal.dump())
            except Exception:  # noqa: BLE001 - persistence must not break fail-safe
                _LOGGER.debug("Fail-safe: room-model persist failed", exc_info=True)
