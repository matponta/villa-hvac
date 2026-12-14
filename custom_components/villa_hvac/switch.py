"""Per-zone enable switch for Villa HVAC (#10 long-term zone disable).

Turning a zone OFF forces its KNX thermostat to the ``building_protection``
preset, which drives the fancoil fan to 0 (cooling consenso drops off after the
KNX off-delay) while keeping frost/building protection active. Turning it back
ON restores the preset that was active before the zone was disabled (falling
back to ``comfort``).

This is an explicit, long-term user command — it is intentionally *not* part of
the automatic occupancy/setback logic (that lands in later increments).
"""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import VillaHvacConfigEntry
from .const import (
    ZONE_TWINS,
    HEAT_VALVES,
    NIGHT_SILENCE_SWITCHES,
    PRESET_CONTROLLABLE_EMITTERS,
    PV_HEAT_DEFAULT_ZONES,
    RETURN_KEY_DEFAULT_ZONES,
    ZONES,
)
from .controller import apply_house_mode, current_house_mode
from .coordinator import VillaHvacCoordinator
from .engine import shadeable_zones

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VillaHvacConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create an enable switch for each fancoil zone that owns a KNX thermostat.

    Restricted to ``emitter == "fancoil"``: the building_protection -> fan 0
    lever is only verified for fancoils, not radiant or split-AC zones.
    """
    coordinator = entry.runtime_data
    entities: list[SwitchEntity] = [
        AutoSetbackSwitch(entry),
        SupervisorEnableSwitch(entry),
        DutyCycleSwitch(entry),
        ReturnPrecondSwitch(entry),
        ReturnArmedSwitch(entry),
        PvBiasSwitch(entry),
        UnifiedPlannerSwitch(entry),
        SplitAcSwitch(entry),
        CellarSplitSwitch(entry),
        FreeAirSwitch(entry),
        VmcAutoSwitch(entry),
        VmcAlertsSwitch(entry),
        CellarAlertsSwitch(entry),
        GymDampSwitch(entry),
        GymDampAlertsSwitch(entry),
        AlarmAwaySwitch(entry),
        NightBandSwitch(entry),
        FreeCoolSwitch(entry),
        WindowsFreeCoolSwitch(entry),
        RackGuardSwitch(entry),
        P1GuardSwitch(entry),
        GovernorOptInSwitch(entry, "steady_pacing", "Steady pacing"),
        GovernorOptInSwitch(entry, "paced_living_room", "Paced living room"),
        # v0.74.0 mass-aware summer control (restored, default OFF).
        GovernorOptInSwitch(entry, "mass_maintenance", "Mass maintenance"),
        GovernorOptInSwitch(entry, "demand_shedding", "Demand shedding"),
        WinterSunSwitch(entry),
        LaundryDryingSwitch(entry),
        GovernorOptInSwitch(entry, "pv_heat", "PV heating"),
    ]
    entities += [
        NightSilenceSwitch(entry, zone_id, entity_id)
        for zone_id, entity_id in NIGHT_SILENCE_SWITCHES.items()
    ]
    entities += [
        ZoneEnableSwitch(coordinator, entry, zone_id, zone)
        for zone_id, zone in ZONES.items()
        if zone.get("climate") and zone.get("emitter") == "fancoil"
    ]
    # v0.77.0: winter per-room Economy (every thermostat zone, radiant included).
    entities += [
        ZoneEconomySwitch(entry, zone_id, zone["name"])
        for zone_id, zone in ZONES.items()
        if zone.get("climate") and zone.get("emitter") in PRESET_CONTROLLABLE_EMITTERS
        and zone_id not in ZONE_TWINS   # v0.84.0: the twin uses the leader's
    ]
    # v0.81.0 W4: per-room PV heating (owner rooms default ON).
    entities += [
        ZonePvHeatSwitch(entry, zone_id, ZONES[zone_id]["name"])
        for zone_id in HEAT_VALVES if zone_id not in ZONE_TWINS
    ]
    # v0.83.0: the key rooms that drive the winter return pre-heat.
    entities += [
        ZoneReturnKeySwitch(entry, zone_id, ZONES[zone_id]["name"])
        for zone_id in HEAT_VALVES if zone_id not in ZONE_TWINS
    ]
    entities += [
        ShadeBlockSwitch(entry, zone, name)
        for zone, name in shadeable_zones(hass).items()
    ]
    async_add_entities(entities)


class NightSilenceSwitch(SwitchEntity, RestoreEntity):
    """Persistent owner selection for a bedroom's Notte silence."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:weather-night"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, entry: VillaHvacConfigEntry, zone_id: str, entity_id: str
    ) -> None:
        self._entry = entry
        self._zone_id = zone_id
        self._attr_name = entity_id.removeprefix("switch.").replace("_", " ").title()
        self._attr_unique_id = f"{entry.entry_id}_night_silence_{zone_id}"
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def _request_run(self) -> None:
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        await self._request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        await self._request_run()


class RackGuardSwitch(SwitchEntity, RestoreEntity):
    """Default-on protection for the shared rack/P1 cooling hardware."""

    _attr_has_entity_name = True
    _attr_name = "Rack guard"
    _attr_icon = "mdi:server-network"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_rack_guard"
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def _set(self, value: bool) -> None:
        self._attr_is_on = value
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)


class P1GuardSwitch(SwitchEntity, RestoreEntity):
    """Default-on P1 'both fans' secondary trigger (rack + office fans)."""

    _attr_has_entity_name = True
    _attr_name = "P1 guard"
    _attr_icon = "mdi:stairs"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_p1_guard"
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def _set(self, value: bool) -> None:
        self._attr_is_on = value
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)


class GovernorOptInSwitch(SwitchEntity, RestoreEntity):
    """Fresh restored-OFF switch for the v3 steady governor."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:fan-chevron-down"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry, suffix: str, name: str) -> None:
        self._entry = entry
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{suffix}"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def _set(self, value: bool) -> None:
        self._attr_is_on = value
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)

class AutoSetbackSwitch(SwitchEntity, RestoreEntity):
    """Global enable for the #2 house-mode setback automation (default ON).

    When off, changing the house mode writes nothing. Turning it on re-applies
    the current mode immediately.
    """

    _attr_has_entity_name = True
    _attr_name = "Auto setback"
    _attr_icon = "mdi:home-clock"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_auto_setback"
        self._attr_is_on = True  # opt-out, not opt-in

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        # force=True: our own state write may not be readable back yet.
        await apply_house_mode(
            self.hass, self._entry, current_house_mode(self.hass, self._entry),
            force=True,
        )

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


class SupervisorEnableSwitch(SwitchEntity, RestoreEntity):
    """Master enable for the unified Supervisor loop (default OFF = deploy-dark).

    While off, the Supervisor engine builds state but writes nothing. This lets
    us deploy the integration and light the organism up deliberately, one step
    at a time, on the live house. The legacy/standalone controllers (#2/#4/#10)
    are unaffected by this switch until they are migrated onto the engine.
    """

    _attr_has_entity_name = True
    _attr_name = "Supervisor"
    _attr_icon = "mdi:home-automation"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_supervisor"
        self._attr_is_on = False  # opt-in: nothing actuates until enabled

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        # Light up immediately rather than waiting for the next 30 s tick.
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        # Hand the villa back to native KNX: turning the master off must never
        # leave the villa globally blocked (or a fancoil pinned in manual) with
        # the engine idle — the same invariant the unload fail-safe enforces.
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.async_fail_safe()


class DutyCycleSwitch(SwitchEntity, RestoreEntity):
    """Opt-in for the #9 central duty-cycle (default OFF).

    When on (and the master is on), the engine caps the villa's continuous
    cooling stint at the configured max and then forces a cooloff via the
    Consenso BLOCCO. Off by default — and BLOCCO actuation additionally requires
    the master switch, so this stays dark until you deliberately turn both on.
    """

    _attr_has_entity_name = True
    _attr_name = "Duty cycle"
    _attr_icon = "mdi:sine-wave"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_duty_cycle"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()


class FreeAirSwitch(SwitchEntity, RestoreEntity):
    """#3 free-air / windows-open (default OFF).

    A manual "I've opened the windows" flag: while on, the cooled fancoil zones
    are treated as window-paused (building_protection, fan handed back to AUTO,
    band yields) so the AC doesn't fight the open air. Same effect as a #4 window
    contact opening, house-wide. Turning it off re-applies the house mode.
    """

    _attr_has_entity_name = True
    _attr_name = "Free air"
    _attr_icon = "mdi:window-open-variant"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_free_air"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()


class FreeCoolSwitch(SwitchEntity, RestoreEntity):
    """#5 free-cooling auto-coast (default OFF).

    When on (and the master is on): in summer, whenever the outside air drops
    below the free-cool threshold (default 22 °C), active cooling is suppressed
    and the house coasts on the cool air. v0.53.0: was an always-on options
    toggle; now an explicit opt-in — the owner decides whether a cool evening
    pauses the AC. Entity: switch.free_cooling (unique suffix free_cool).
    """

    _attr_has_entity_name = True
    _attr_name = "Free cooling"
    _attr_icon = "mdi:weather-windy"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_free_cool"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()



class WindowsFreeCoolSwitch(SwitchEntity, RestoreEntity):
    """Windows -> free-cooling inference (owner rule 2, default OFF).

    When on (and the master is on): in summer, with at least
    OPT_WINDOWS_FREE_COOL_COUNT window contacts open and the outdoor air at
    least OPT_WINDOWS_FREE_COOL_MARGIN cooler than the house indoor mean, the
    house is being aired deliberately -> the whole cooling stack coasts exactly
    like #5 free-cooling. Entity: switch.windows_free_cooling (unique suffix
    windows_free_cool).
    """

    _attr_has_entity_name = True
    _attr_name = "Windows free cooling"
    _attr_icon = "mdi:window-open-variant"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_windows_free_cool"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()


class VmcAutoSwitch(SwitchEntity, RestoreEntity):
    """#5 VMC auto-boost (default OFF).

    When on (and the master is on), the VMC controller boosts each ventilation
    machine to flush its rooms with cool outdoor air when summer + outside is
    meaningfully cooler than inside (a free night-flush), and (v0.86.0) raises
    the unit speed to dry the ground-floor rooms / for a quiet night flush, and
    cuts a forgotten winter boost. Edge-triggered, respects manual changes.
    """

    _attr_has_entity_name = True
    _attr_name = "VMC auto"
    _attr_icon = "mdi:fan-plus"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_vmc_auto"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        vmc = getattr(self._entry.runtime_data, "vmc", None)
        if vmc is not None:
            await vmc.async_release()  # stop managing -> hand the boost back


class VmcAlertsSwitch(SwitchEntity, RestoreEntity):
    """VMC alerts (v0.86.0, default ON).

    Pages the window-alert recipients once per episode: filter due, unit alarm,
    unit offline 30 min, unit switched off 1 h, a ground-floor room above 75 %
    RH for 2 h with the outside air too wet to dry it. Independent of the master.
    """

    _attr_has_entity_name = True
    _attr_name = "VMC alerts"
    _attr_icon = "mdi:air-filter"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_vmc_alerts"
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


class CellarAlertsSwitch(SwitchEntity, RestoreEntity):
    """Wine-cellar alerts (v0.87.0, default ON).

    Pages the window-alert recipients once per episode when the fan-mixed
    cellar reading leaves the season window: too warm 3 h, too cold 6 h, RH
    above 75 % for 6 h or below 50 % for a day, no reading for 3 h while we
    drive the fan. Independent of the master.
    """

    _attr_has_entity_name = True
    _attr_name = "Cellar alerts"
    _attr_icon = "mdi:glass-wine"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_cellar_alerts"
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


class ReturnPrecondSwitch(SwitchEntity, RestoreEntity):
    """Opt-in for #8 return-home pre-conditioning (default OFF).

    When on (and the master is on), a Via with an armed return ETA drives the
    house into deep setback (building_protection) until the pre-cond window, then
    ramps to comfort so it's ready by arrival. Off by default — deploy-dark.
    """

    _attr_has_entity_name = True
    _attr_name = "Return pre-cond"
    _attr_icon = "mdi:home-import-outline"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_return_precond"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()


class ReturnArmedSwitch(SwitchEntity, RestoreEntity):
    """A return-home ETA is armed (#8, default OFF).

    Set by the actionable "when are you back?" notification or the dashboard.
    While off, #8 keeps the house in deep setback with no pre-cond ramp (you told
    it you don't know when you're back). Turning it off means "no ETA".
    """

    _attr_has_entity_name = True
    _attr_name = "Return armed"
    _attr_icon = "mdi:calendar-check"

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_return_armed"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()


class PvBiasSwitch(SwitchEntity, RestoreEntity):
    """Opt-in for PV/energy-aware daily pre-cool (default OFF).

    When on (with the master + fan_pacing on), the engine banks coolth at the
    thermodynamically most effective hours using the solar forecast + battery as a
    buffer, and defers within comfort during the hot/inefficient evening. Works
    purely through the band center — no new lever. Off by default (deploy-dark).
    """

    _attr_has_entity_name = True
    _attr_name = "PV bias"
    _attr_icon = "mdi:solar-power-variant"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_pv_bias"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()


class UnifiedPlannerSwitch(SwitchEntity, RestoreEntity):
    """Opt-in for the F4c unified planner to DRIVE the band center (default OFF).

    When on (with the master + fan_pacing on), the forecast schedule's per-room
    center reference drives the band center for planner-ELIGIBLE rooms (k
    converged + solar-excited); every other room keeps the reactive compose_center
    ladder. The reactive band still owns the comfort guarantee (clamps the
    reference into [comfort_floor, duty_comfort_max]). Off by default (deploy-dark)
    — enable only after mild-weather validation + per-room k-convergence.
    """

    _attr_has_entity_name = True
    _attr_name = "Unified planner"
    _attr_icon = "mdi:calendar-arrow-right"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_unified_planner"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()


class GymDampSwitch(SwitchEntity, RestoreEntity):
    """v0.90.0 palestra + bagno damp control (default OFF, deploy-dark).

    When on (and the master is on), the bathroom dehumidifier's plug follows
    the KNX hygrometers (62/55 % by default) year-round and, in summer, the
    palestra split dries first (needs `switch.split_ac` too). Off -> the plug
    is handed back as it was found.
    """

    _attr_has_entity_name = True
    _attr_name = "Gym damp"
    _attr_icon = "mdi:water-percent"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_gym_damp"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.async_release_gym()


class AlarmAwaySwitch(SwitchEntity, RestoreEntity):
    """v0.95.0 Via from the burglar alarm (default OFF, deploy-dark).

    When on (and Auto setback is on), an alarm episode (`Inserito`) with the
    adults away drops the house to Via once, after the season's delay
    (`number.via_da_antifurto_ritardo_*`). The AlarmAwayController watches
    this switch's state, so toggling it re-plans at once.
    """

    # "Via da antifurto" -> switch.via_da_antifurto
    _attr_has_entity_name = True
    _attr_name = "Via da antifurto"
    _attr_icon = "mdi:shield-home"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_alarm_away"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


class NightBandSwitch(SwitchEntity, RestoreEntity):
    """v0.96.0 night band (default OFF, deploy-dark; STORY_NIGHT_SCHEDULE.md).

    When on (and Auto setback is on, house in Casa), every room is trimmed by
    the season night offset inside `time.fascia_notturna_*`; with an HA alarm
    set each room leaves the band early enough to be at comfort at the wake.
    """

    # "Fascia notturna" -> switch.fascia_notturna
    _attr_has_entity_name = True
    _attr_name = "Fascia notturna"
    _attr_icon = "mdi:weather-night"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_night_band"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def _changed(self, on: bool) -> None:
        self._attr_is_on = on
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_on(self, **kwargs) -> None:
        await self._changed(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._changed(False)


class GymDampAlertsSwitch(SwitchEntity, RestoreEntity):
    """v0.90.0 palestra damp alerts (default ON, independent of the master):
    too damp 6 h, dehumidifier ON but idle 30 min, every hygrometer out 2 h."""

    _attr_has_entity_name = True
    _attr_name = "Gym damp alerts"
    _attr_icon = "mdi:water-alert"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_gym_damp_alerts"
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


class SplitAcSwitch(SwitchEntity, RestoreEntity):
    """Opt-in for the #6 split-AC trio controller (default OFF, deploy-dark).

    When on (and the master is on), the SplitGroupController manages the Cantina
    (wine-storage cool) and Palestra (summer occupancy cool) heads on the shared
    Daikin outdoor unit, emitting cool-side only. Garage stays owner-manual. Off
    by default — P0 is observe-only, so this switch actuates nothing until P1.
    """

    _attr_has_entity_name = True
    _attr_name = "Split AC"
    _attr_icon = "mdi:air-conditioner"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_split_ac"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        # Hand the heads back to their own thermostat/native state via fail-safe.
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.async_fail_safe()


class CellarSplitSwitch(SwitchEntity, RestoreEntity):
    """v0.99.0 wine head in or out of the split trio (default ON, restored).

    OFF keeps `climate.aircon_cantina_vini_2` off (after its min-on) while
    `switch.split_ac` still manages palestra and garage: in winter the cooling
    dries the cellar well below its RH floor. The circulation fan, the mixed
    reading, `sensor.cantina_vini_stato` and the cellar alerts carry on; the head
    is never restarted by the fail-safe. Read every cycle through
    `controller.cellar_split_enabled`; toggling nudges the engine.
    """

    _attr_has_entity_name = True
    _attr_name = "Condizionatore cantina"
    _attr_icon = "mdi:air-conditioner"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_cellar_split"
        # English object id like its siblings (switch.split_ac, switch.cellar_alerts);
        # the Italian name is what the UI shows.
        self.entity_id = "switch.cellar_split"
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def _request_run(self) -> None:
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        await self._request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        await self._request_run()


class ShadeBlockSwitch(SwitchEntity, RestoreEntity):
    """Per-room manual override to block solar shading (#6, default OFF).

    When on, the room's sun-facing blind is skipped by `shading_policy` — it is
    neither closed nor reopened, leaving it under manual/other control. Use it
    when you're in the room and don't want the blind to come down. Read by the
    engine via the cover enrichment; toggling nudges the engine to re-plan.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:window-shutter-cog"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: VillaHvacConfigEntry, zone: str, name: str) -> None:
        self._entry = entry
        self._attr_name = f"{name} shade block"
        self._attr_unique_id = f"{entry.entry_id}_shade_block_{zone}"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def _request_run(self) -> None:
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        await self._request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        await self._request_run()


class ZoneEnableSwitch(
    CoordinatorEntity[VillaHvacCoordinator], SwitchEntity, RestoreEntity
):
    """Enable/disable a zone (#10). The flag is read by the engine's
    `disabled_zones_policy`, which forces building_protection while off and lets
    `house_mode_policy` restore the mode preset on re-enable. This entity only
    flips the flag and nudges the engine — no direct service writes.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:home-thermometer"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: VillaHvacCoordinator,
        entry: VillaHvacConfigEntry,
        zone_id: str,
        zone: dict,
    ) -> None:
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._attr_name = f"{zone['name']} enabled"
        self._attr_unique_id = f"{entry.entry_id}_{zone_id}_enabled"
        # Default enabled; corrected from restored state in async_added_to_hass.
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        """Restore the enabled/disabled flag across restarts (no preset reissue)."""
        await super().async_added_to_hass()
        if (last_state := await self.async_get_last_state()) is not None:
            self._attr_is_on = last_state.state == STATE_ON

    async def _request_run(self) -> None:
        engine = getattr(self.coordinator, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        await self._request_run()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        await self._request_run()


class ZoneEconomySwitch(SwitchEntity, RestoreEntity):
    """v0.77.0 winter per-room Economy: while ON (heating season) this room's
    thermostat target drops by the `winter_eco_offset` option (default −3 °C)
    below its normal house+mode+trim value. Restored, default OFF. Inert in
    summer. Only flips the flag and nudges the engine — no direct writes."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:leaf"

    def __init__(self, entry: VillaHvacConfigEntry, zone_id: str, name: str) -> None:
        self._entry = entry
        self._attr_name = f"{name} economy"
        self._attr_unique_id = f"{entry.entry_id}_{zone_id}_economy"
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def _set(self, value: bool) -> None:
        self._attr_is_on = value
        self.async_write_ha_state()
        engine = getattr(self._entry.runtime_data, "engine", None)
        if engine is not None:
            await engine.request_run()

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)


class WinterSunSwitch(SwitchEntity, RestoreEntity):
    """v0.78.0 winter solar gain (default ON, restored).

    In winter, while the house is in Via or Vacanza, the covers on the facade
    the sun is on are opened once per day (irradiance over the option
    threshold); at sunset only the covers it opened go back to where they were.
    A cover moved by hand is left alone. Rooms with their shade-block switch on
    are skipped. Inert in summer."""

    _attr_has_entity_name = True
    _attr_name = "Winter sun"
    _attr_icon = "mdi:weather-sunny"

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_winter_sun"
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


class LaundryDryingSwitch(WinterSunSwitch):
    """v0.97.0 laundry drying (default ON, restored): the lavanderia vasistas
    does short purges while hung laundry raises the room (outside drier, not
    raining, room ≥ 17 °C), heating stays on during them, and an opening by
    hand is closed after 60 min when it is cold outside (8 h when mild). OFF
    closes a purge of ours and then leaves the vasistas alone."""

    _attr_name = "Laundry drying"
    _attr_icon = "mdi:tshirt-crew-outline"

    def __init__(self, entry: VillaHvacConfigEntry) -> None:
        super().__init__(entry)
        self._attr_unique_id = f"{entry.entry_id}_laundry_drying"

    async def async_turn_on(self, **kwargs) -> None:
        await super().async_turn_on(**kwargs)
        await self._nudge()

    async def async_turn_off(self, **kwargs) -> None:
        await super().async_turn_off(**kwargs)
        await self._nudge()

    async def _nudge(self) -> None:
        """Decide at once (OFF closes a purge of ours without waiting a tick)."""
        laundry = getattr(self._entry.runtime_data, "laundry", None)
        if laundry is not None:
            await laundry.async_evaluate()


class ZonePvHeatSwitch(ZoneEconomySwitch):
    """v0.81.0 W4: this room joins PV heating (to its Casa target on a real
    Condominio surplus, also while away). Owner rooms default ON; restored."""

    _attr_icon = "mdi:solar-power-variant"

    def __init__(self, entry: VillaHvacConfigEntry, zone_id: str, name: str) -> None:
        super().__init__(entry, zone_id, name)
        self._attr_name = f"{name} PV heating"
        self._attr_unique_id = f"{entry.entry_id}_{zone_id}_pv_heat"
        self._attr_is_on = zone_id in PV_HEAT_DEFAULT_ZONES


class ZoneReturnKeySwitch(ZoneEconomySwitch):
    """v0.83.0: this room must be warm at the return ETA, so it drives the
    winter pre-heat start; the others follow the house. Owner rooms default ON;
    restored."""

    _attr_icon = "mdi:home-thermometer"

    def __init__(self, entry: VillaHvacConfigEntry, zone_id: str, name: str) -> None:
        super().__init__(entry, zone_id, name)
        self._attr_name = f"{name} return key room"
        self._attr_unique_id = f"{entry.entry_id}_{zone_id}_return_key"
        self._attr_is_on = zone_id in RETURN_KEY_DEFAULT_ZONES
