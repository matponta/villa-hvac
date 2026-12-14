"""House-mode control logic for #2a.

Maps the integration-owned house mode to a KNX preset and applies it to every
preset-controllable thermostat zone. Event-driven: invoked when the house-mode
select changes or the Auto setback switch is turned on — not on a timer, so a
manual thermostat change made afterwards stands until the next mode change.

Respects #10: a zone whose enable switch is OFF is left in building_protection
and never pulled back into a cooling preset.
"""
from __future__ import annotations

from datetime import date, time, timedelta
import logging
import math

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    OPT_SPLIT_RH_CEILING,
    OPT_SPLIT_RH_FLOOR,
    OPT_CELLAR_WINTER_SETPOINT,
    OPT_SPLIT_CANTINA_SETPOINT,
    ALARM_AWAY_NUMBERS,
    DEFAULT_PREHEAT_MAX_LEAD,
    DEFAULT_SLEEP_ENTITY,
    DEFAULT_WAKE_ACTIVE_ENTITY,
    DEFAULT_WAKE_TIME_ENTITY,
    NIGHT_BAND_TIMES,
    OPT_PREHEAT_MAX_LEAD,
    OPT_SLEEP_ENTITY,
    OPT_WAKE_ACTIVE_ENTITY,
    OPT_WAKE_TIME_ENTITY,
    CELLAR_NUMBERS,
    GYM_NUMBERS,
    COMFORT_FLOOR_MAX,
    COMFORT_FLOOR_MIN,
    COMFORT_FLOOR_OFFSET,
    DEFAULT_COMFORT_FLOOR,
    DEFAULT_FAN_MIN,
    DEFAULT_WINTER_ECO_OFFSET,
    DOMAIN,
    HOUSE_MODE_AWAY,
    HOUSE_MODE_HOME,
    HOUSE_MODE_NIGHT,
    HOUSE_MODES,
    MODE_PRESET,
    OPT_COMFORT_FLOOR,
    OPT_FAN_MIN,
    OPT_SEASON,
    OPT_WINTER_ECO_OFFSET,
    PRESET_CONTROLLABLE_EMITTERS,
    SEASON_OFFSET_DEFAULTS,
    SEASON_OFFSET_OPTS,
    SEASON_REFERENCE_CLIMATE,
    SEASON_STAGIONE_SENSOR,
    SEASON_STAGIONE_SUMMER,
    SEASON_STAGIONE_WINTER,
    SEASON_SUMMER,
    SEASON_WINTER,
    SETPOINT_OFFSET_MAX,
    SETPOINT_OFFSET_MIN,
    WINTER_CALENDAR_END,
    WINTER_CALENDAR_START,
    ZONES,
)

_LOGGER = logging.getLogger(__name__)


def preset_for_mode(mode: str) -> str | None:
    """KNX preset for a house mode (None if the mode is unknown)."""
    return MODE_PRESET.get(mode)


def current_season(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Season for offset + cooling gating: options override, else auto-detected.

    Corroborates two signals so a single unavailable KNX climate can't silently
    flip the organism into summer mid-winter (the s5a_villa_modo failure class
    CLAUDE.md warns about): an AFFIRMATIVE hvac mode on the reference thermostat
    (heat/cool) wins; when that is inconclusive (unavailable/off/unknown) fall back
    to the robust s5a stagione sensor (Estate/Inverno); only if neither is
    conclusive keep the LAST conclusive season (v0.76.0), and with no memory yet
    (a boot with both signals down) fall back to the calendar heating season.

    v0.76.0: the old blind default was SUMMER, which in winter pushed the summer
    setback offsets (+5/+3) onto HEATING thermostats and re-armed the summer-only
    features (#6 shading could lower covers on a sunny January day).
    """
    forced = entry.options.get(OPT_SEASON)
    if forced in (SEASON_SUMMER, SEASON_WINTER):
        return forced
    season: str | None = None
    state = hass.states.get(SEASON_REFERENCE_CLIMATE)
    if state is not None:
        if state.state == "heat":
            season = SEASON_WINTER
        elif state.state == "cool":
            season = SEASON_SUMMER
    if season is None:
        stagione = hass.states.get(SEASON_STAGIONE_SENSOR)
        if stagione is not None:
            if stagione.state == SEASON_STAGIONE_WINTER:
                season = SEASON_WINTER
            elif stagione.state == SEASON_STAGIONE_SUMMER:
                season = SEASON_SUMMER
    if season is not None:
        if _LAST_SEASON.get(entry.entry_id) != season:
            _LAST_SEASON[entry.entry_id] = season
            if (store := _SEASON_STORES.get(entry.entry_id)) is not None:
                store.async_delay_save(lambda: {"season": season}, 1)
        return season
    if (last := _LAST_SEASON.get(entry.entry_id)) is not None:
        return last
    return calendar_season(dt_util.now().date())


# Last CONCLUSIVE season per config entry, persisted (review v0.76.0): a boot
# with both signals still down must not fall to the calendar in a shoulder
# season (cold snap before 15 Oct) — it resumes the season it last saw.
_LAST_SEASON: dict[str, str] = {}
_SEASON_STORES: dict[str, Store] = {}


async def async_load_season_memory(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Load the persisted last-conclusive season (best-effort) at setup."""
    store: Store = Store(hass, 1, "villa_hvac_season")
    _SEASON_STORES[entry.entry_id] = store
    try:
        data = await store.async_load()
    except Exception:  # noqa: BLE001 - a corrupt store must never block setup
        _LOGGER.warning("Could not load the season memory", exc_info=True)
        return
    if isinstance(data, dict) and data.get("season") in (SEASON_SUMMER, SEASON_WINTER):
        _LAST_SEASON.setdefault(entry.entry_id, data["season"])


def season_conclusive(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the season is forced or a live signal is affirmative (not a
    memory/calendar guess). Used to hold actuators that must not act blind."""
    if entry.options.get(OPT_SEASON) in (SEASON_SUMMER, SEASON_WINTER):
        return True
    ref = hass.states.get(SEASON_REFERENCE_CLIMATE)
    if ref is not None and ref.state in ("heat", "cool"):
        return True
    st = hass.states.get(SEASON_STAGIONE_SENSOR)
    return st is not None and st.state in (SEASON_STAGIONE_WINTER, SEASON_STAGIONE_SUMMER)


def calendar_season(day: date) -> str:
    """Italian heating season (zona E: 15 Oct – 15 Apr) as a blind fallback."""
    md = (day.month, day.day)
    if md >= WINTER_CALENDAR_START or md < WINTER_CALENDAR_END:
        return SEASON_WINTER
    return SEASON_SUMMER


def mode_offset(hass: HomeAssistant, entry: ConfigEntry, mode: str) -> float | None:
    """Setpoint offset for a mode (season-aware, options-editable).

    Casa -> +0; Vacanza -> None (building_protection, no setpoint). Via uses
    the current season's editable offset. v0.96.0: Notte is no longer a mode
    (its offset is the night band's, `night_band_offset`).
    """
    if mode == HOUSE_MODE_HOME:
        return 0.0
    if mode != HOUSE_MODE_AWAY:
        return None  # Vacanza / unknown
    return _season_offset(entry, current_season(hass, entry), HOUSE_MODE_AWAY)


def _season_offset(entry: ConfigEntry, season: str, key: str) -> float:
    default = SEASON_OFFSET_DEFAULTS[season][key]
    try:
        return float(entry.options.get(SEASON_OFFSET_OPTS[season][key], default))
    except (TypeError, ValueError):
        return default


def night_band_offset(entry: ConfigEntry, season: str) -> float:
    """v0.96.0: the night-band trim for `season` — the old Notte offset options
    (winter_notte_offset / summer_notte_offset, keys unchanged)."""
    return _season_offset(entry, season, HOUSE_MODE_NIGHT)


def night_band_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.96.0 night band opt-in (default OFF)."""
    return _switch_state(hass, entry, "night_band") == STATE_ON


def _parse_time_strict(raw) -> time:
    parts = str(raw).split(":")
    return time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0,
                int(float(parts[2])) if len(parts) > 2 else 0)


def _parse_time(raw, default: time) -> time:
    try:
        return _parse_time_strict(raw)
    except (ValueError, IndexError, TypeError):
        return default


def night_band_times(
    hass: HomeAssistant, entry: ConfigEntry, season: str,
) -> tuple[time, time]:
    """v0.96.0: (start, end) of the night band for `season` from the time
    entities (summer has its own pair), else the defaults."""
    keys = (("night_band_start_summer", "night_band_end_summer")
            if season == SEASON_SUMMER else ("night_band_start", "night_band_end"))
    out = []
    registry = er.async_get(hass)
    for suffix in keys:
        default = _parse_time(NIGHT_BAND_TIMES[suffix][1], time(0, 0))
        entity_id = registry.async_get_entity_id(
            "time", DOMAIN, f"{entry.entry_id}_{suffix}")
        state = hass.states.get(entity_id) if entity_id else None
        out.append(_parse_time(state.state, default)
                   if state is not None and state.state not in ("unknown", "unavailable")
                   else default)
    return out[0], out[1]


def wake_alarm(hass: HomeAssistant, entry: ConfigEntry) -> time | None:
    """v0.96.0: the HA alarm time when an alarm is set (None = no alarm).
    Entities from the options (default input_boolean.wakeup_active +
    input_datetime.wake_up_time); anything unavailable = no alarm."""
    active_id = entry.options.get(OPT_WAKE_ACTIVE_ENTITY) or DEFAULT_WAKE_ACTIVE_ENTITY
    time_id = entry.options.get(OPT_WAKE_TIME_ENTITY) or DEFAULT_WAKE_TIME_ENTITY
    active = hass.states.get(active_id)
    if active is None or active.state != STATE_ON:
        return None
    wake = hass.states.get(time_id)
    if wake is None or wake.state in ("unknown", "unavailable", ""):
        return None
    # A date+time helper reads "YYYY-MM-DD HH:MM:SS": keep the time part.
    raw = wake.state.split(" ")[-1]
    if ":" not in raw:
        return None
    try:
        return _parse_time_strict(raw)
    except (ValueError, IndexError, TypeError):
        return None


def sleeping(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.96.0: "we are sleeping" — the HA helper (default input_boolean.notte).
    Unavailable / missing = NOT sleeping (no silence, no VMC veto)."""
    entity_id = entry.options.get(OPT_SLEEP_ENTITY) or DEFAULT_SLEEP_ENTITY
    state = hass.states.get(entity_id)
    return state is not None and state.state == STATE_ON


def preheat_max_lead(entry: ConfigEntry) -> timedelta:
    try:
        hours = float(entry.options.get(OPT_PREHEAT_MAX_LEAD, DEFAULT_PREHEAT_MAX_LEAD))
    except (TypeError, ValueError):
        hours = DEFAULT_PREHEAT_MAX_LEAD
    return timedelta(hours=max(0.0, hours))


def controllable_zones() -> list[tuple[str, str]]:
    """(zone_id, climate_entity) for zones #2 may drive via presets.

    A zone qualifies if it owns a KNX thermostat and its emitter accepts the
    comfort/standby/economy ladder (fancoil or radiant). Split-AC zones excluded.
    """
    return [
        (zone_id, zone["climate"])
        for zone_id, zone in ZONES.items()
        if zone.get("climate")
        and zone.get("emitter") in PRESET_CONTROLLABLE_EMITTERS
    ]


def _switch_state(
    hass: HomeAssistant, entry: ConfigEntry, unique_suffix: str
) -> str | None:
    """State of one of our switches, resolved by unique_id (None if absent)."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "switch", DOMAIN, f"{entry.entry_id}_{unique_suffix}"
    )
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    return state.state if state else None


def cellar_settings(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, float]:
    """v0.88.0: the wine-cellar knobs — number entity, else option, else default.

    Keys = `CELLAR_NUMBERS` suffixes. The engine (split head + fan) and the VMC
    (the cantina's RH band) both read this, so one slider drives both."""
    options = {
        "cellar_setpoint_summer": OPT_SPLIT_CANTINA_SETPOINT,
        "cellar_setpoint_winter": OPT_CELLAR_WINTER_SETPOINT,
        "cellar_rh_floor": OPT_SPLIT_RH_FLOOR,
        "cellar_rh_ceiling": OPT_SPLIT_RH_CEILING,
    }
    out: dict[str, float] = {}
    for suffix, (_name, lo, hi, _step, default, _unit, _icon) in CELLAR_NUMBERS.items():
        value = _number_value(hass, entry, suffix)
        if value is None and suffix in options:
            try:
                value = float(entry.options[options[suffix]])
            except (KeyError, TypeError, ValueError):
                value = None
        out[suffix] = min(max(value if value is not None else default, lo), hi)
    return out


def gym_damp_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.90.0: palestra damp control opt-in (default OFF, on top of the master)."""
    return _switch_state(hass, entry, "gym_damp") == STATE_ON


def gym_settings(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, float]:
    """v0.90.0: the palestra damp knobs — number entity, else the default.
    Keys = `GYM_NUMBERS` suffixes; values clamped to each knob's range."""
    out: dict[str, float] = {}
    for suffix, (_name, lo, hi, _step, default, _unit, _icon) in GYM_NUMBERS.items():
        value = _number_value(hass, entry, suffix)
        out[suffix] = min(max(value if value is not None else default, lo), hi)
    return out


def _number_value(
    hass: HomeAssistant, entry: ConfigEntry, unique_suffix: str
) -> float | None:
    """Value of one of our number entities, resolved by unique_id (None if absent
    or non-numeric)."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "number", DOMAIN, f"{entry.entry_id}_{unique_suffix}"
    )
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unavailable", "unknown"):
        return None
    try:
        return float(state.state)
    except (TypeError, ValueError):
        return None


def alarm_away_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.95.0: Via from the burglar alarm opt-in (default OFF)."""
    return _switch_state(hass, entry, "alarm_away") == STATE_ON


def alarm_away_delays(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, timedelta]:
    """v0.95.0: per-season alarm->Via delay from the two number knobs
    (summer in minutes, winter in hours), clamped; default when unset."""
    out: dict[str, timedelta] = {}
    for suffix, season in (("alarm_away_delay_summer", SEASON_SUMMER),
                           ("alarm_away_delay_winter", SEASON_WINTER)):
        _name, lo, hi, _step, default, unit, _icon = ALARM_AWAY_NUMBERS[suffix]
        value = _number_value(hass, entry, suffix)
        value = min(max(value if value is not None else default, lo), hi)
        out[season] = (timedelta(minutes=value) if unit == "min"
                       else timedelta(hours=value))
    return out


def auto_setback_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True unless the global Auto setback switch is explicitly off."""
    return _switch_state(hass, entry, "auto_setback") != STATE_OFF


def shade_blocked(hass: HomeAssistant, entry: ConfigEntry, zone: str) -> bool:
    """True when a room's manual shade-block override switch (#6) is on."""
    return _switch_state(hass, entry, f"shade_block_{zone}") == STATE_ON


def shade_position(
    hass: HomeAssistant, entry: ConfigEntry, zone: str
) -> int | None:
    """Per-room shade target position (#6), or None to use the house default."""
    value = _number_value(hass, entry, f"shade_position_{zone}")
    return int(value) if value is not None else None


def fan_min(hass: HomeAssistant, entry: ConfigEntry, zone: str) -> int:
    """Per-zone min-circulation fan % (#3 v2): the per-zone override number, else
    the global default. 0 = fan off during REST."""
    value = _number_value(hass, entry, f"fan_min_{zone}")
    if value is None:
        try:
            value = float(entry.options.get(OPT_FAN_MIN, DEFAULT_FAN_MIN))
        except (TypeError, ValueError):
            value = DEFAULT_FAN_MIN
    return max(0, min(100, int(value)))


def setpoint_offset(hass: HomeAssistant, entry: ConfigEntry, zone: str) -> float:
    """Per-zone comfort offset (#2): °C added to this zone's base center
    (house_setpoint + mode_offset). Negative = cooler than the house. 0.0 when
    the per-zone number is unset. Clamped to the safe band."""
    value = _number_value(hass, entry, f"setpoint_offset_{zone}")
    if value is None:
        return 0.0
    return max(SETPOINT_OFFSET_MIN, min(SETPOINT_OFFSET_MAX, float(value)))


def zone_economy(hass: HomeAssistant, entry: ConfigEntry, zone: str) -> bool:
    """True when a room's winter Economy switch is on (v0.77.0)."""
    return _switch_state(hass, entry, f"{zone}_economy") == STATE_ON


def winter_eco_offset(entry: ConfigEntry) -> float:
    """°C a winter Economy room runs below its normal target (<= 0)."""
    try:
        value = float(entry.options.get(OPT_WINTER_ECO_OFFSET, DEFAULT_WINTER_ECO_OFFSET))
    except (TypeError, ValueError):
        return DEFAULT_WINTER_ECO_OFFSET
    if not math.isfinite(value):
        return DEFAULT_WINTER_ECO_OFFSET
    return max(-8.0, min(0.0, value))


def comfort_floor(
    hass: HomeAssistant, entry: ConfigEntry, house_setpoint: float | None
) -> float:
    """Comfort floor (°C) — the lower bound on the band center (F4c Phase 1).

    Explicit `OPT_COMFORT_FLOOR` if set, else the dynamic default
    `house_setpoint − COMFORT_FLOOR_OFFSET` (so it tracks the slider until the
    owner pins an absolute value). Clamped to [COMFORT_FLOOR_MIN, COMFORT_FLOOR_MAX].
    """
    raw = entry.options.get(OPT_COMFORT_FLOOR)
    base: float | None = None
    if raw is not None:
        try:
            base = float(raw)
        except (TypeError, ValueError):
            base = None
    if base is None:
        base = (
            house_setpoint - COMFORT_FLOOR_OFFSET
            if house_setpoint is not None else DEFAULT_COMFORT_FLOOR
        )
    return max(COMFORT_FLOOR_MIN, min(COMFORT_FLOOR_MAX, base))


def supervisor_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True only when the master Supervisor switch is on (strict deploy-dark).

    The whole engine — including the migrated #2/#4/#10 — is a no-op until this
    is turned on; then the entire organism lights up at once.
    """
    return _switch_state(hass, entry, "supervisor") == STATE_ON


def duty_cycle_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the #9 duty-cycle switch is on (opt-in, on top of the master)."""
    return _switch_state(hass, entry, "duty_cycle") == STATE_ON


def fan_pacing_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the #3 fan-pacing switch is on (opt-in, on top of the master)."""
    return _switch_state(hass, entry, "fan_pacing") == STATE_ON


def rack_guard_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the default-on rack hardware guard is enabled."""
    return _switch_state(hass, entry, "rack_guard") == STATE_ON


def p1_guard_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the default-on P1 'both fans' secondary trigger is enabled."""
    return _switch_state(hass, entry, "p1_guard") == STATE_ON


def steady_pacing_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return _switch_state(hass, entry, "steady_pacing") == STATE_ON


def paced_living_room_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return _switch_state(hass, entry, "paced_living_room") == STATE_ON


def mass_maintenance_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.74.0 opt-in: summer Via banks coolth instead of a deep setback."""
    return _switch_state(hass, entry, "mass_maintenance") == STATE_ON


def demand_shedding_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.74.0 opt-in: let the PdC rest when one in-comfort room holds it on."""
    return _switch_state(hass, entry, "demand_shedding") == STATE_ON


def pv_bias_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the PV/energy-aware pre-cool switch is on (opt-in). It executes via
    the band center, so it also needs fan_pacing on to have any effect."""
    return _switch_state(hass, entry, "pv_bias") == STATE_ON


def unified_planner_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the F4c unified-planner switch is on (opt-in, deploy-dark). It lets
    the forecast schedule DRIVE the band center for planner-eligible rooms; it
    executes through the band, so it also needs fan_pacing on to have any effect."""
    return _switch_state(hass, entry, "unified_planner") == STATE_ON


def split_ac_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the #6 split-AC trio switch is on (opt-in, on top of the master)."""
    return _switch_state(hass, entry, "split_ac") == STATE_ON


def cellar_split_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.99.0: the wine head stays under split_ac unless switch.cellar_split is
    explicitly OFF (default ON; a missing/unknown switch keeps 0.98 behaviour)."""
    return _switch_state(hass, entry, "cellar_split") != STATE_OFF


def free_air_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the #3 free-air / windows-open switch is on (opt-in).

    A manual house-wide "I've opened the windows" flag: the cooled fancoil zones
    are treated as window-paused so the AC doesn't fight the open air. Same
    mechanism as #4 (a window contact opening), just user-triggered."""
    return _switch_state(hass, entry, "free_air") == STATE_ON


def vmc_boost_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the #5 VMC auto-boost switch is on (opt-in, on top of the master).

    NOTE the actuator is the separate KNX `switch.vmc_boost`; this is the
    automation opt-in `switch.vmc_auto`, so the names don't collide."""
    return _switch_state(hass, entry, "vmc_auto") == STATE_ON


def vmc_alerts_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the VMC alerts switch is on (v0.86.0, default ON).

    Independent of the master and of `vmc_auto`: a clogged filter, an alarm or
    an offline unit is worth a page even while nothing is automated."""
    return _switch_state(hass, entry, "vmc_alerts") == STATE_ON


def free_cool_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the #5 free-cooling switch is on (opt-in, on top of the master).

    v0.53.0: replaced the always-on options toggle — the owner wants explicit
    control over the auto-coast (cool outside -> suppress the fancoils)."""
    return _switch_state(hass, entry, "free_cool") == STATE_ON


def windows_free_cool_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the windows->free-cool inference switch is on (opt-in).

    Owner rule 2 (2026-07-11): with enough window contacts open and the outside
    air cooler than the house, the house is being aired deliberately -> coast
    like #5 free-cooling. The switch keeps the auto-coast an explicit choice
    (same discipline as switch.free_cooling, v0.53.0)."""
    return _switch_state(hass, entry, "windows_free_cool") == STATE_ON


def pv_heat_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.81.0 W4 master switch (default OFF)."""
    return _switch_state(hass, entry, "pv_heat") == STATE_ON


def zone_pv_heat(hass: HomeAssistant, entry: ConfigEntry, zone: str) -> bool:
    """v0.81.0 W4 per-room PV-heating switch."""
    return _switch_state(hass, entry, f"{zone}_pv_heat") == STATE_ON


def zone_return_key(hass: HomeAssistant, entry: ConfigEntry, zone: str) -> bool:
    """v0.83.0 per-room switch: this room drives the winter return pre-heat."""
    return _switch_state(hass, entry, f"{zone}_return_key") == STATE_ON


def laundry_drying_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.97.0 laundry drying switch — default ON (only OFF disables)."""
    return _switch_state(hass, entry, "laundry_drying") != STATE_OFF


def winter_sun_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v0.78.0 winter solar gain switch — default ON (only OFF disables)."""
    return _switch_state(hass, entry, "winter_sun") != STATE_OFF


def is_zone_disabled(hass: HomeAssistant, entry: ConfigEntry, zone_id: str) -> bool:
    """True if the zone's #10 enable switch is off."""
    return _switch_state(hass, entry, f"{zone_id}_enabled") == STATE_OFF


def return_precond_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the #8 return-precond opt-in switch is on (on top of the master)."""
    return _switch_state(hass, entry, "return_precond") == STATE_ON


def return_armed(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when a #8 return-home ETA is armed."""
    return _switch_state(hass, entry, "return_armed") == STATE_ON


def _entity_id(
    hass: HomeAssistant, entry: ConfigEntry, domain: str, unique_suffix: str
) -> str | None:
    registry = er.async_get(hass)
    return registry.async_get_entity_id(
        domain, DOMAIN, f"{entry.entry_id}_{unique_suffix}"
    )


def return_date(hass: HomeAssistant, entry: ConfigEntry):
    """The #8 return date (a `datetime.date`), or None if unset/invalid."""
    from homeassistant.util import dt as dt_util  # local: keep module import-light

    entity_id = _entity_id(hass, entry, "date", "return_date")
    if not entity_id or (state := hass.states.get(entity_id)) is None:
        return None
    if state.state in ("unavailable", "unknown", ""):
        return None
    return dt_util.parse_date(state.state)


def return_daypart(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """The #8 return daypart (mattino/pomeriggio/sera), or None if unset."""
    entity_id = _entity_id(hass, entry, "select", "return_daypart")
    if not entity_id or (state := hass.states.get(entity_id)) is None:
        return None
    return state.state if state.state not in ("unavailable", "unknown", "") else None


def current_house_mode(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Current house-mode select value (defaults to Home if unavailable)."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "select", DOMAIN, f"{entry.entry_id}_house_mode"
    )
    if entity_id and (state := hass.states.get(entity_id)) is not None:
        if state.state in HOUSE_MODES:
            return state.state
    return HOUSE_MODE_HOME


def current_house_setpoint(
    hass: HomeAssistant, entry: ConfigEntry, season: str = SEASON_SUMMER
) -> float | None:
    """House comfort setpoint for `season` from its number entity (None if
    unavailable). v0.77.0: winter reads its own slider (house_setpoint_winter).

    Rejects NaN/inf: this value flows straight into the band center and out to a
    KNX set_temperature, so a non-finite helper value must never propagate (the
    write-side counterpart to the _num/coordinator isfinite guards)."""
    suffix = "house_setpoint_winter" if season == SEASON_WINTER else "house_setpoint"
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "number", DOMAIN, f"{entry.entry_id}_{suffix}"
    )
    if entity_id and (state := hass.states.get(entity_id)) is not None:
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None
    return None


async def apply_house_mode(
    hass: HomeAssistant, entry: ConfigEntry, mode: str, *, force: bool = False
) -> None:
    """Trigger a supervisor pass so the mode change actuates.

    Preset/setpoint actuation belongs to the engine's policy stack
    (`house_mode_policy` #2a, with #4/#10 as higher-priority overrides) and the
    camere-silenziose overlay (#2b) is now a merge controller
    (`NightSilenceController`, C1) that derives its active state from the house
    mode — so this just nudges the engine to recompute against current state.
    Strict deploy-dark: a no-op while the master Supervisor switch is off. `mode`/
    `force` are kept for call-site compatibility; the engine reads live state.
    """
    engine = getattr(entry.runtime_data, "engine", None)
    if engine is None or not engine.enabled:
        return
    await engine.request_run()
