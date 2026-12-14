"""Preset policies for the Supervisor stack (Phase A migration of #2a/#4/#10).

Each policy reads the immutable HouseState snapshot and returns desired lever
settings (no service calls, no HA state access) so the logic is unit-testable in
isolation. Registered HIGH→LOW priority as `PRESET_POLICIES`:

    disabled_zones (#10) > window_pause (#4) > free_cool (#5) > house_mode (#2a)

so a #10-disabled, window-paused, or free-cooling-suppressed zone is forced to
building_protection and overrides the house-mode preset.

These are built and tested here; the live cutover (registering them as the
engine's production policies and removing the legacy direct-write paths) is a
separate, deliberate step.

COMPOSITION CONTRACT (F4c Phase 1)
----------------------------------
Two things are "composed" each cycle and must stay legible:

1. **Presets** — merged by priority via `merge_desired([*controllers, *policies])`.
   Only `disabled_zones` (#10) / `window_pause` (#4) / `free_cool` (#5) may drive a
   zone to `building_protection`; `house_mode` (#2a) is the low-priority base.
2. **The fancoil band `center`** — composed by the pure `compose_center`
   (supervisor.py) from the base mode center + AT MOST ONE feature, in the fixed
   priority named in `COMPOSITION_ORDER` below, then bounded by the comfort floor.

INVARIANTS (regression = stop; pinned by tests/test_composition.py):
  * No RAISING feature (PV coast, F4b comfort-relax) pushes the center above
    `duty_comfort_max` (the ceiling). [The base mode center itself may sit above
    the ceiling for a Via/Notte setback — that is not a "feature".]
  * No LOWERING feature (PV bank, #9 pre-cool) pushes the center below
    `comfort_floor`.
  * PV bias and #9 pre-cool are MUTUALLY EXCLUSIVE center sources (PV wins when it
    has an opinion) — never double-counted.
  * The unified planner (Phase 6) replaces this ladder as the center SOURCE behind
    `switch.unified_planner`; the reactive band (`band_step` + this floor/ceiling)
    still clamps + owns the closed-loop comfort guarantee.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import logging
import math

from .const import (
    CELLAR_FAN,
    CELLAR_MIX_MIN,
    CELLAR_RH_HYSTERESIS,
    CELLAR_SAMPLE_MAX_AGE,
    CELLAR_ZONE,
    GYM_BLIND_HOLD,
    GYM_DEHUM_SWITCH,
    GYM_SPLIT_HYSTERESIS,
    GYM_SPLIT_MIN_TEMP,
    DEFAULT_SPLIT_CANTINA_SETPOINT,
    DEAD_FANCOILS,
    COOL_CAPACITY,
    COOL_GAIN_BASE,
    COOL_GAIN_OUTDOOR,
    COOL_GAIN_SOLAR,
    COOL_PULLDOWN,
    COOL_PULLDOWN_HOURS,
    COOL_RUN_FAN_FLOOR,
    DEFAULT_BAND_SLAM,
    DEFAULT_BAND_WIDTH,
    FAN_LEVEL_HYSTERESIS,
    FAN_LEVEL_STEP,
    HOUSE_MODE_AWAY,
    HOUSE_MODE_VACATION,
    MODE_PRESET,
    MODEL_ABC_CONF_MIN,
    MODEL_CAP_FAN_STABILITY,
    MODEL_FORGETTING,
    MODEL_GAP_MAX_S,
    MODEL_K_CONF_MIN,
    MODEL_MAX_A,
    MODEL_MAX_B,
    MODEL_MAX_C,
    MODEL_MAX_K,
    MODEL_MIN_K,
    MODEL_MIN_SKILL,
    MODEL_MIN_VALIDATION,
    MODEL_PLAUSIBLE_MAX_A,
    MODEL_PLAUSIBLE_MAX_B,
    MODEL_PLAUSIBLE_MAX_C,
    MODEL_PLAUSIBLE_MAX_K,
    MODEL_P0_K,
    MODEL_P0_PASSIVE,
    MODEL_RATE_MAX_MIN,
    MODEL_RATE_WINDOW_MIN,
    MODEL_SOLAR_EXCITATION_MIN,
    MODEL_W_EDGE_SKIP,
    REGIME_K_CONF_MIN,
    COALESCE_ENTER_FRACTION,
    COALESCE_EXIT_FRACTION,
    PRESET_BUILDING_PROTECTION,
    PRESET_CONTROLLABLE_EMITTERS,
    SEASON_SUMMER,
    SEASON_WINTER,
    SHADE_POSITION_MAX,
    SHADE_POSITION_MIN,
    SHADE_POSITION_STEP,
    SHADING_AZIMUTH_BANDS,
    SHADING_MIN_ELEVATION,
    SHADING_PROP_SOLAR_FULL,
    SHADING_PROP_TEMP_FULL,
    SHADING_PROP_TEMP_REF,
    SHADING_PROP_TEMP_WEIGHT,
    WINTER_PRESET,
    WINTER_SETPOINT_MAX,
    WINTER_SETPOINT_MIN,
    ZONES,
)
from .supervisor.gym_damp import (
    REASON_DISABLED,
    GymDampDecision,
    dew_point,
    gym_damp_decision,
    gym_palestra_rh,
)
from .supervisor.cellar import (
    REASON_EXCLUDED,
    REASON_HOLD,
    REASON_YIELD_HEAT,
    CellarDecision,
    CellarSample,
    cellar_fan_wanted,
    cellar_head,
    cellar_sample,
    cellar_status,
    cellar_window,
    sample_fresh,
)
from .supervisor.thermal import (
    ModelValidity,
    Plausibility,
    model_validity,
    reseed_capacity,
    reseed_passive,
)
from .supervisor import (
    _is_free_cooling,
    BLOCCO_BLOCK,
    BLOCCO_LEVER,
    BLOCCO_RELEASE,
    BandState,
    _is_cooling_leader,
    active_cooling_leaders,
    DutyState,
    HouseState,
    REGIME_MEDIUM,
    RegimeState,
    TRANSIENT_STATES,
    coalesce_phase,
    ParamBounds,
    ThermalParams,
    ZoneSnapshot,
    abc_confidence,
    abc_identified,
    band_step,
    blend_params,
    house_load_index,
    select_regime,
    cover_lever,
    duty_decision,
    estimate_rate,
    fan_lever,
    fan_mode_lever,
    hvac_mode_lever,
    k_confidence,
    power_lever,
    planner_eligible,
    peak_latch,
    preset_lever,
    rebase_solar_units,
    rls_capacity_update,
    rls_passive_update,
    run_fan_pct,
    seed_params,
    switch_lever,
    temperature_lever,
    SPLIT_FAN_DEFAULT,
    SPLIT_ROLE_COMFORT,
    SPLIT_ROLE_STORAGE,
    split_dwell,
    split_head_target,
    split_members,
    SEFF_SOURCE_FACADE,
    SEFF_SOURCE_GHI,
    SEFF_UNITS_GHI,
)

_LOGGER = logging.getLogger(__name__)

Desired = dict[str, str | float | None]


def _controllable(zone: ZoneSnapshot) -> bool:
    """A zone #2 may drive via presets: owns a thermostat + a preset emitter."""
    return bool(zone.climate) and zone.emitter in PRESET_CONTROLLABLE_EMITTERS


def _free_cooling(state: HouseState) -> bool:
    """True when free-cooling is suppressing active cooling — the #5 outdoor
    threshold OR the v0.56.0 windows-airing verdict. Delegates to the ONE model
    predicate (`_is_free_cooling`) so the preset policies and the band/planner
    can never diverge on what "free-cooling" means (they duplicated the check
    pre-v0.56.0; a verdict added to one and not the other would BP the zones
    without yielding the band, or vice versa)."""
    return _is_free_cooling(state)


def disabled_zones_policy(state: HouseState) -> Desired:
    """#10: a disabled zone is held in building_protection (frost-safe).

    Always enforced — the long-term disable is a deliberate user command, not
    part of the Auto-setback automation.
    """
    return {
        preset_lever(z.climate): PRESET_BUILDING_PROTECTION
        for z in state.zones.values()
        if z.climate and not z.enabled
    }


def window_pause_policy(state: HouseState) -> Desired:
    """#4: a window-paused (still-enabled) zone has its cooling paused."""
    if not state.auto_setback:
        return {}
    return {
        preset_lever(z.climate): PRESET_BUILDING_PROTECTION
        for z in state.zones.values()
        if z.climate and z.paused and z.enabled
    }


def free_cool_policy(state: HouseState) -> Desired:
    """#5: in summer, when it's cool enough outside, suppress the fancoils so the
    house coasts instead of running the PdC. Overrides the house-mode preset on
    the cooling (fancoil) zones; releases (no opinion) otherwise. Threshold-only
    for now — outdoor temp moves slowly, so per-cycle flapping is unlikely.
    """
    if not _free_cooling(state):
        return {}
    return {
        preset_lever(z.climate): PRESET_BUILDING_PROTECTION
        for z in state.zones.values()
        if z.climate and z.emitter == "fancoil" and z.enabled and not z.paused
    }


def precool_policy(state: HouseState) -> Desired:
    """#9 planner: when a hot peak is forecast (state.precool), bank coolth by
    nudging the fancoil cooling zones' setpoints below the normal target. Gated
    by the duty switch (part of #9), summer only, and skipped while free-cooling
    (cool outside -> no need). Overrides house_mode's setpoint (higher priority).
    """
    if not state.duty_enabled or not state.precool or state.season != SEASON_SUMMER:
        return {}
    if _free_cooling(state):
        return {}
    if state.house_setpoint is None or state.mode_offset is None:
        return {}
    if state.precool_offset is None:
        return {}
    base = state.house_setpoint + state.mode_offset - state.precool_offset
    return {
        # #2: per-zone comfort trim stacks on the pre-cool target.
        temperature_lever(z.climate): round(base + z.setpoint_offset + z.night_trim, 1)
        for z in state.zones.values()
        if _controllable(z) and z.emitter == "fancoil" and z.enabled and not z.paused
    }


def house_mode_policy(state: HouseState) -> Desired:
    """#2a: drive each controllable zone to the house mode's preset + setpoint.

    Skips disabled/paused zones (higher-priority policies own those) so we never
    push a setpoint onto a building_protection zone — matching the legacy
    apply_house_mode. No-op when Auto setback is off.
    """
    if not state.auto_setback:
        return {}
    preset = MODE_PRESET.get(state.house_mode)
    if preset is None:
        return {}
    if state.season == SEASON_WINTER:
        return _winter_house_mode(state, preset)
    free_cooling = _free_cooling(state)
    out: Desired = {}
    for z in state.zones.values():
        if not _controllable(z) or not z.enabled or z.paused:
            continue
        if free_cooling and z.emitter == "fancoil":
            continue  # #5 suppresses this zone -> don't push a setpoint onto BP
        out[preset_lever(z.climate)] = preset
        if state.mode_offset is not None and state.house_setpoint is not None:
            out[temperature_lever(z.climate)] = round(
                state.house_setpoint + state.mode_offset + z.setpoint_offset
                + z.night_trim, 1
            )
    return out


def _winter_house_mode(state: HouseState, preset: str) -> Desired:
    """v0.77.0 winter light: heat through the thermostats, SETPOINT ONLY.

    Casa/Via all hold the `comfort` preset (Vacanza keeps building_
    protection = frost only); the setback lives in the written temperature:
    winter slider + mode offset (Via) + room trim (+ Economy) + night-band trim, clamped to
    [WINTER_SETPOINT_MIN, WINTER_SETPOINT_MAX]. Radiant zones included. Disabled
    and window-paused zones are left to the higher-priority policies.
    """
    if preset != PRESET_BUILDING_PROTECTION:
        preset = WINTER_PRESET
    out: Desired = {}
    for z in state.zones.values():
        if not _controllable(z) or not z.enabled or z.paused:
            continue
        out[preset_lever(z.climate)] = preset
        if state.mode_offset is not None and state.house_setpoint is not None:
            target = (state.house_setpoint + state.mode_offset + z.setpoint_offset
                      + z.night_trim)
            out[temperature_lever(z.climate)] = round(
                max(WINTER_SETPOINT_MIN, min(WINTER_SETPOINT_MAX, target)), 1
            )
    return out


def _azimuth_in_band(azimuth: float, orientation: str) -> bool:
    """True if the sun's compass azimuth is within the facade's band."""
    band = SHADING_AZIMUTH_BANDS.get(orientation)
    if band is None:
        return False
    lo, hi = band
    if lo < hi:
        return lo <= azimuth < hi
    return azimuth >= lo or azimuth < hi  # wraps through 0/360 (north)


def proportional_shade_position(
    solar: float | None,
    outdoor_temp: float | None,
    *,
    solar_threshold: float,
    full_position: int,
    solar_full: float = SHADING_PROP_SOLAR_FULL,
    temp_ref: float = SHADING_PROP_TEMP_REF,
    temp_full: float = SHADING_PROP_TEMP_FULL,
    temp_weight: float = SHADING_PROP_TEMP_WEIGHT,
    step: int = SHADE_POSITION_STEP,
) -> int:
    """Shade DEPTH scaled by solar intensity (+ a hot-outdoor boost). Returns an HA
    cover position (0 = fully shaded/down, 100 = open): fully open at the trigger
    threshold, ramping to `full_position` (the house's deepest shade) as solar
    approaches `solar_full`; a hot outdoor temp deepens it further. Pure — quantized
    to `step` and clamped to the valid position range.
    """
    s = solar if solar is not None else solar_threshold
    span = max(1.0, solar_full - solar_threshold)
    solar_frac = max(0.0, min(1.0, (s - solar_threshold) / span))
    temp_frac = 0.0
    if outdoor_temp is not None and temp_full > temp_ref:
        temp_frac = max(0.0, min(1.0, (outdoor_temp - temp_ref) / (temp_full - temp_ref)))
    # solar drives the depth; a hot day can only DEEPEN it (weighted), never lighten.
    frac = max(0.0, min(1.0, solar_frac + temp_weight * temp_frac))
    # frac 0 -> 100 (open) ; frac 1 -> full_position (deepest configured shade).
    raw = 100 + frac * (full_position - 100)
    pos = int(round(raw / step) * step)
    return max(SHADE_POSITION_MIN, min(SHADE_POSITION_MAX, pos))


def shading_policy(state: HouseState) -> Desired:
    """#6: drive a sun-facing cover to its per-room shade position when the sun is
    on its facade and it's bright.

    Summer only; requires the sun above the horizon, its azimuth in the cover's
    orientation band, and solar radiation over the threshold. Each cover is moved
    to its per-room `target_position` (HA cover position: 0 = fully down,
    100 = open), falling back to the house default — instead of slamming it fully
    shut. A room with its manual block override on is skipped. Acts on the cover
    lever (independent of the preset levers). Releases (no opinion) otherwise — we
    don't force-reopen, so existing morning/dusk cover automations and the user
    keep control.

    NEVER-RAISE INVARIANT (2026-07-04; proven live 2/7 18:13 + 3/7 noon: the
    policy OPENED closed covers to its shallower target, solar-loading studio_v
    to 27.6): shading may only DEEPEN — the command is min(current, target), and
    a cover whose position is unknown this cycle is skipped (a raise cannot be
    ruled out). In Vacanza the empty house closes fully: every unblocked
    shadeable cover is driven to 0, regardless of sun angle or brightness.

    Via is NOT a full-close (2026-09-05): Via is the short-absence mode (errands,
    an afternoon out, airing the house) and slamming 11 covers the instant it is
    selected — then re-closing them 2 h after the owner reopens (override backoff)
    — fought the owner live on 5/9 08:16–10:18. In Via the normal sun-facing
    shading applies (band + irradiance + never-raise), exactly as in Casa.
    """
    if not state.shading_enabled or state.season != SEASON_SUMMER:
        return {}
    if state.house_mode == HOUSE_MODE_VACATION:
        # Empty house for days: no sun on the glass, nobody needing the
        # light/view. 0 can never raise, so the unknown-position skip doesn't
        # apply. (Via deliberately falls through to normal shading — see above.)
        return {
            cover_lever(c.entity_id): 0 for c in state.covers if not c.blocked
        }
    if state.sun_elevation is None or state.sun_elevation <= SHADING_MIN_ELEVATION:
        return {}
    if state.sun_azimuth is None:
        return {}
    if state.solar is None or state.shading_solar_threshold is None:
        return {}
    if state.solar < state.shading_solar_threshold:
        return {}
    out: Desired = {}
    for cover in state.covers:
        if cover.blocked or not _azimuth_in_band(state.sun_azimuth, cover.orientation):
            continue
        if cover.target_position is not None:
            position = cover.target_position          # per-room override wins, fixed
        elif state.shading_proportional and state.shading_default_position is not None:
            # scale the shade depth by how bright/hot it is (default = deepest shade)
            position = proportional_shade_position(
                state.solar, state.outdoor_temp,
                solar_threshold=state.shading_solar_threshold,
                full_position=state.shading_default_position,
            )
        else:
            position = state.shading_default_position
        if position is None or cover.current_position is None:
            continue
        out[cover_lever(cover.entity_id)] = min(
            int(position), int(cover.current_position)
        )
    return out


# Ordered HIGH→LOW priority for the engine's merge_desired:
# #10 disable > #4 window > #5 free-cool > #9 pre-cool > #2a house mode.
# (Shading acts on the independent cover lever, so its order is immaterial.)
PRESET_POLICIES = (
    disabled_zones_policy,
    window_pause_policy,
    free_cool_policy,
    precool_policy,
    house_mode_policy,
)

# The full stack the engine runs (presets + the cover-lever shading policy).
POLICIES = (*PRESET_POLICIES, shading_policy)

# The named band-center composition ladder (HIGH→LOW), enforced by `compose_center`
# (supervisor.py). Documentation + the reference the composition tests assert
# against; changing the order here without updating compose_center + the tests is
# a bug. Each entry: (feature, direction, bound). "base" is the mode center
# (house_setpoint + mode_offset, incl. the #8 effective-mode override).
COMPOSITION_ORDER: tuple[tuple[str, str, str], ...] = (
    ("pv_bank", "lower", "comfort_floor"),      # PV: bank coolth toward the floor
    ("pv_coast", "raise", "duty_comfort_max"),  # PV: defer within comfort (XOR bank)
    ("precool", "lower", "comfort_floor"),      # #9: pre-cool ahead of a peak
    ("base", "none", "none"),                   # mode center (setback-free)
)


def _comfort_breach(state: HouseState) -> bool:
    """True if any actively-managed cooling leader is above the duty comfort-max
    (overrides the timer).

    Scoped to `active_cooling_leaders` — NOT every zone. A radiant bath or a
    split-AC room has no fancoil cooling but still reports a fused temp; letting a
    perpetually-warm uncooled room trip this would abort every duty cooloff and
    force RUN forever, silently defeating #9. Shares the leader set with
    RegimeCoordinator so the two can never drift (ENGINE_REVIEW §4)."""
    if state.duty_comfort_max is None:
        return False
    return any(
        z.temp > state.duty_comfort_max
        for z in active_cooling_leaders(state)
    )


class DutyController:
    """#9 central duty-cycle (stateful): cap the continuous cooling stint, then
    force a cooloff via the Consenso BLOCCO, then release — synchronizing the
    villa (all rooms run, then all rest). The decision logic is the pure
    `duty_decision`; this only holds the cross-cycle `DutyState` and reads the
    enable/params from the snapshot. Returns no opinion while disabled.
    """

    def __init__(self) -> None:
        self._duty = DutyState()

    @property
    def duty(self) -> DutyState:
        """The live cross-cycle duty state (read by the #11 plan view)."""
        return self._duty

    def __call__(self, state: HouseState) -> Desired:
        if (
            not state.duty_enabled
            or state.duty_max_stint is None
            or state.duty_cooloff is None
        ):
            self._duty = DutyState()  # forget timers while disabled
            # Explicit RELEASE, not a silent {}: an empty dict drops the lever
            # from `desired`, so a block asserted just before disable would never
            # be actively cleared (merge only releases on a *present* None). The
            # only writer of BLOCCO is duty/regime, and RELEASE is idempotent, so
            # opining "off" whenever duty is off is always the safe baseline.
            return {BLOCCO_LEVER: BLOCCO_RELEASE}
        at_peak = (
            state.outdoor_temp is not None
            and state.duty_peak_outdoor is not None
            and state.outdoor_temp >= state.duty_peak_outdoor
        )
        # B4: a transient consenso read (a dropped KNX telegram) must NOT be read
        # as "not cooling" — that would reset the stint timer, letting the villa
        # re-accrue a fresh full stint after every dropout. FREEZE the DutyState
        # and re-emit the cooloff-consistent BLOCCO opinion instead. (at_peak /
        # precool still force a release below, since neither depends on consenso.)
        if state.consenso_freddo in TRANSIENT_STATES and not at_peak and not state.precool:
            return {
                BLOCCO_LEVER: (
                    BLOCCO_BLOCK if self._duty.cooloff_until is not None
                    else BLOCCO_RELEASE
                )
            }
        cooling = state.consenso_freddo == "on"
        self._duty, blocco = duty_decision(
            cooling,
            _comfort_breach(state),
            state.now,
            self._duty,
            state.duty_max_stint,
            state.duty_cooloff,
            at_peak=at_peak,
            precool=state.precool,
        )
        return {BLOCCO_LEVER: blocco}


class FanBandController:
    """#3 v2 (stateful): comfort-band setpoint control + capacity-matched fan.

    Per cooling fancoil LEADER zone (it owns its open-space fancoils, e.g.
    living_room drives Salotto + Cucina together), runs a wide-hysteresis loop:
    RUN slams the setpoint to center-A (valve forced open) and holds the fan at a
    capacity-matched speed; REST slams it to center+A (valve closed) and drops the
    fan to the min-circulation level; flips at center±B/2. This replaces the
    KNX thermostat's too-narrow band, so the valve stops bang-banging and the fan
    runs steady & quiet. Center = house target (− pre-cool offset when #9 says so).

    Skips bedrooms while camere silenziose (#2b) owns them, disabled/paused zones,
    free-cooling, and non-summer. Releases (manuale off → AUTO) when ineligible.
    Opt-in via switch.fan_pacing. Followers (kitchen, rack) are driven by their
    leader's fancoil list, not iterated here.
    """

    def __init__(self) -> None:
        self._states: dict[str, BandState] = {}
        self._last_fan: dict[str, int] = {}
        self._at_peak = False  # deadbanded peak latch (see peak_latch)

    def _release_all(self, state: HouseState) -> Desired:
        """Hand every fan we were holding back to AUTO (manuale off), once. Levers
        not present in `desired` are NOT auto-released by the engine, so on
        disable/season-flip we must emit the releases explicitly."""
        if not self._states:
            return {}
        out: Desired = {}
        for zid in self._states:
            z = state.zones.get(zid)
            if z:
                for _fan, manuale in z.fancoil_units:
                    out[switch_lever(manuale)] = "off"
        self._states.clear()
        self._last_fan.clear()
        return out

    def __call__(
        self, state: HouseState, phase_override: dict[str, str] | None = None
    ) -> Desired:
        if not state.fan_pacing_enabled or state.season != SEASON_SUMMER:
            return self._release_all(state)
        override = phase_override or {}
        center_base = None
        if state.house_setpoint is not None and state.mode_offset is not None:
            center_base = state.house_setpoint + state.mode_offset
        free_cool = _free_cooling(state)
        band = state.band_width if state.band_width is not None else DEFAULT_BAND_WIDTH
        slam = state.band_slam if state.band_slam is not None else DEFAULT_BAND_SLAM
        out: Desired = {}
        for z in state.zones.values():
            if not _is_cooling_leader(z):
                continue  # followers + non-fancoil are not leaders
            if z.bedroom and state.night_active:
                self._states.pop(z.zone_id, None)  # #2b camere silenziose owns it
                continue
            eligible = (
                center_base is not None
                and z.enabled and not z.paused and not free_cool
            )
            # The band center (R1): resolved ONCE per cycle by the engine's
            # annotate_centers — planner reference ▸ compose_center ladder ▸ base,
            # clamped/floored at the single resolve_center site — so the band, the
            # coalescing coordinator and sensor.hvac_plan all read the SAME center.
            # A None on an eligible leader means the annotate call is missing or
            # misordered: the engine WARNs loudly (_check_unresolved_centers) and
            # the band degrades to the base center meanwhile.
            # #2: the fallback base gets the per-zone trim too (the resolved
            # center already includes it via resolve_center).
            center = (None if center_base is None
                      else center_base + z.setpoint_offset + z.night_trim)
            if eligible and z.resolved_center is not None:
                center = z.resolved_center
            # F3c: when the regime coordinator coalesces, it dictates the phase;
            # the band controller still slams the setpoint + sizes the fan exactly
            # as usual, so exactly ONE component decides the phase per zone.
            if eligible and z.zone_id in override:
                phase = override[z.zone_id]
                setpoint = round((center - slam) if phase == "run" else (center + slam), 2)
            else:
                phase, setpoint = band_step(
                    self._states.get(z.zone_id, BandState()).phase,
                    eligible=bool(eligible),
                    temp=z.temp,
                    center=center if eligible else None,
                    band=band,
                    slam=slam,
                )
            self._states[z.zone_id] = BandState(phase=phase)
            if phase == "released":
                self._last_fan.pop(z.zone_id, None)
                for _fan, manuale in z.fancoil_units:
                    out[switch_lever(manuale)] = "off"  # hand back to AUTO
                continue
            out[temperature_lever(z.climate)] = setpoint
            if phase == "run":
                # F2: use the learned (blended) model where available, else priors.
                a = z.model_a if z.model_a is not None else COOL_GAIN_OUTDOOR
                b = z.model_b if z.model_b is not None else COOL_GAIN_SOLAR
                c = z.model_c if z.model_c is not None else COOL_GAIN_BASE
                k = z.model_k if (z.model_k and z.model_k > 0) else COOL_CAPACITY
                # Deadbanded house-level peak latch: outdoor jitter around the
                # threshold must not flip the 100% backstop every cycle.
                self._at_peak = peak_latch(
                    self._at_peak, state.outdoor_temp, state.duty_peak_outdoor
                )
                # 2026-07-04 sizing law: envelope gain + stored-heat extraction
                # (temp excess over the center), RUN-floored, peak-backstopped —
                # the one law shared with the planner sim (run_fan_pct).
                pct = run_fan_pct(
                    temp=z.temp, outdoor=state.outdoor_temp, solar=z.s_eff,
                    center=center, band=band,
                    a=a, b=b, c=c, k=k,
                    pulldown=COOL_PULLDOWN, pulldown_hours=COOL_PULLDOWN_HOURS,
                    run_floor=COOL_RUN_FAN_FLOOR, fan_min_pct=z.fan_min,
                    at_peak=self._at_peak, step=FAN_LEVEL_STEP,
                    last_level=self._last_fan.get(z.zone_id),
                    hysteresis=FAN_LEVEL_HYSTERESIS,
                )
                self._last_fan[z.zone_id] = pct
            else:  # rest -> min circulation (0 = off, held)
                pct = z.fan_min
                self._last_fan.pop(z.zone_id, None)
            for fan, manuale in z.fancoil_units:
                out[switch_lever(manuale)] = "on"
                out[fan_lever(fan)] = pct
        return out


class ThermalEstimator:
    """F2 OBSERVER: learns the per-room grey-box model online from live data.

    It is NOT a merge controller — it never actuates and writes nothing to HA.
    The engine ticks `observe(state)` every cycle EVEN deploy-dark, so the passive
    params {a,b,c} converge before actuation is ever lit. {a,b,c} are identified on
    w=False windows (no chilled water to the coil -> the -k*u term vanishes); k is
    identified on w=True + fan-held windows (F2b). Estimating dT/dt over a long
    window (not a 30 s diff) is essential given 0.1 C / 30 s quantization noise.
    """

    def __init__(self) -> None:
        self.params: dict[str, ThermalParams] = {}
        self._buf: dict[str, list[tuple]] = {}
        self._last_w: dict[str, bool] = {}
        self._edge_skip: dict[str, int] = {}
        # S_eff (STORY_SEFF §4): per-zone solar-units tag the stored b was
        # fitted in ("ghi" | "seff1:<normal>x<count>,…"). ensure_units — the
        # engine-driven consumption seam — rebases b on any mismatch.
        self._s_units: dict[str, str] = {}
        self._bounds = ParamBounds(
            MODEL_MAX_A, MODEL_MAX_B, MODEL_MAX_C, MODEL_MIN_K, MODEL_MAX_K
        )
        self._window_h = MODEL_RATE_WINDOW_MIN / 60.0
        self._max_window = timedelta(minutes=MODEL_RATE_MAX_MIN)
        # v0.73.0 validity gate: physical plausibility + out-of-sample skill.
        self._limits = Plausibility(
            max_a=MODEL_PLAUSIBLE_MAX_A, max_b=MODEL_PLAUSIBLE_MAX_B,
            max_c=MODEL_PLAUSIBLE_MAX_C, max_k=MODEL_PLAUSIBLE_MAX_K,
            min_skill=MODEL_MIN_SKILL, min_val=MODEL_MIN_VALIDATION,
        )

    @staticmethod
    def _prior() -> ThermalParams:
        return seed_params(
            COOL_GAIN_OUTDOOR, COOL_GAIN_SOLAR, COOL_GAIN_BASE, COOL_CAPACITY,
            p0_passive=MODEL_P0_PASSIVE, p0_k=MODEL_P0_K,
        )

    def ensure_units(self, zone_id: str, tag: str) -> None:
        """S_eff units-consistency seam (STORY_SEFF §4.2). The ENGINE calls this
        for every cooling leader EVERY cycle with the zone's current tag,
        immediately before model_for feeds the snapshot — independent of
        model_learning_enabled and of temp/valve availability (an
        observe-path-only rebase is unreachable exactly when control still
        consumes the params: adversarial review, 2 CRITICAL findings). On a
        mismatch: rebase b to the prior in the new units, record the tag, and
        drop the sample buffer (its solar values are in the OLD units — a
        mixed-units window mean would land as the first, maximum-gain b
        update)."""
        if self._s_units.get(zone_id, SEFF_UNITS_GHI) == tag:
            return
        old = self._s_units.get(zone_id, SEFF_UNITS_GHI)
        if zone_id in self.params:
            self.params[zone_id] = rebase_solar_units(
                self.params[zone_id],
                prior_b=COOL_GAIN_SOLAR, p0_b=MODEL_P0_PASSIVE[1],
            )
        self._s_units[zone_id] = tag
        self._buf.pop(zone_id, None)
        self._last_w.pop(zone_id, None)
        _LOGGER.info(
            "Zone %s solar units changed %s -> %s: learned b rebased to prior",
            zone_id, old, tag,
        )

    @staticmethod
    def has_actuator(zone_id: str) -> bool:
        """True when the zone owns at least one WORKING fancoil (k learnable)."""
        zone = ZONES.get(zone_id)
        if zone is None:
            return True   # unknown (synthetic) zone: only KNOWN-dead units count
        fans = zone.get("fancoils") or []
        return any(f not in DEAD_FANCOILS for f in fans)

    def validity(self, zone_id: str) -> ModelValidity:
        """v0.73.0: may this room's learned model feed control / the planner?"""
        learned = self.params.get(zone_id) or self._prior()
        return model_validity(
            learned, bounds=self._bounds, limits=self._limits,
            abc_conf_min=MODEL_ABC_CONF_MIN, k_conf_min=MODEL_K_CONF_MIN,
            has_actuator=self.has_actuator(zone_id),
        )

    def model_for(self, zone_id: str) -> ThermalParams:
        """Blended (prior->learned) params for control + diagnostics. Below
        confidence the prior dominates, so control behaves exactly like F1.
        v0.73.0: an INVALID part (implausible / saturated / no skill / no
        actuator) is replaced by the prior outright, whatever its confidence."""
        learned = self.params.get(zone_id)
        if learned is None:
            return self._prior()
        prior = self._prior()
        v = self.validity(zone_id)
        if not v.abc_valid:
            return replace(learned, a=prior.a, b=prior.b, c=prior.c, k=prior.k)
        blended = blend_params(
            learned, prior,
            abc_conf_min=MODEL_ABC_CONF_MIN, k_conf_min=MODEL_K_CONF_MIN,
            solar_excitation_min=MODEL_SOLAR_EXCITATION_MIN,
        )
        if not v.k_valid:
            blended = replace(blended, k=prior.k)
        return blended

    def confidence(self, zone_id: str) -> tuple[float, float]:
        """(abc_confidence, k_confidence) in [0,1] for this zone."""
        learned = self.params.get(zone_id)
        if learned is None:
            return 0.0, 0.0
        return (
            abc_confidence(learned, conf_min=MODEL_ABC_CONF_MIN),
            k_confidence(learned, conf_min=MODEL_K_CONF_MIN),
        )

    def solar_excitation(self, zone_id: str) -> float:
        """D1: max window-mean solar over this zone's passive windows (b excitation)."""
        learned = self.params.get(zone_id)
        return learned.s_hi if learned is not None else 0.0

    def abc_identified(self, zone_id: str) -> bool:
        """D1: is {a,b,c} solar-excited + confident enough to trust for the planner?"""
        learned = self.params.get(zone_id)
        if learned is None:
            return False
        return abc_identified(
            learned, conf_min=MODEL_ABC_CONF_MIN,
            solar_excitation_min=MODEL_SOLAR_EXCITATION_MIN,
        )

    def planner_eligible(self, zone_id: str) -> bool:
        """D1: may the unified planner's reference drive this room's center? (abc
        identified AND k converged). Hard gain-limited rooms stay False -> advisory."""
        learned = self.params.get(zone_id)
        if learned is None:
            return False
        v = self.validity(zone_id)
        if not (v.abc_valid and v.k_valid):
            return False
        return planner_eligible(
            learned, abc_conf_min=MODEL_ABC_CONF_MIN, k_conf_min=MODEL_K_CONF_MIN,
            solar_excitation_min=MODEL_SOLAR_EXCITATION_MIN,
            k_confidence_min=REGIME_K_CONF_MIN,
        )

    def observe(self, state: HouseState) -> None:
        """One read-only learning tick over all cooling leaders. Mutates params
        only; returns nothing. Safe to call deploy-dark."""
        if not state.model_learning_enabled:
            return
        if state.season == SEASON_WINTER:
            # v0.76.0: the model is a COOLING envelope model. In heat mode the
            # chilled valve is always closed, so every window looked "passive"
            # and the radiant heat input was fitted into {a,b,c} (mostly c) and
            # persisted — next summer's fan sizing would start contaminated.
            # Drop the rolling windows so a resume can't bridge the gap.
            self._buf.clear()
            self._last_w.clear()
            return
        for z in state.zones.values():
            if _is_cooling_leader(z):
                self._observe_zone(z, state)

    def _observe_zone(self, z: ZoneSnapshot, state: HouseState) -> None:
        zid = z.zone_id
        self.params.setdefault(zid, self._prior())
        # v0.73.0: an aired room is not a passive envelope. Window-paused (#4 /
        # free-air) or free-cooling windows mix outside air straight in — they
        # were feeding the passive {a,b,c} fit (salotto: Porta Cucina, free_air)
        # and are the likeliest source of its runaway a/c. Drop the window.
        if z.paused or _is_free_cooling(state):
            self._buf.pop(zid, None)
            self._last_w.pop(zid, None)
            return
        # S_eff (STORY_SEFF §6 row 1): the regressor input is the zone's own
        # effective irradiance — the SAME value control consumes. Learn only
        # from units-pure sources: "fallback" (sun/GHI missing → value degraded
        # to GHI) and "facade_degraded" (a cover position unknown → g=1
        # assumed; learning it would fit b systematically LOW because position
        # dropouts correlate with shading hours) are skipped WITHOUT clearing
        # the buffer — the gap guard below handles long outages.
        temp, t_out, solar = z.temp, state.outdoor_temp, z.s_eff
        if temp is None or t_out is None or solar is None:
            return
        if z.s_eff_source not in (SEFF_SOURCE_FACADE, SEFF_SOURCE_GHI):
            return
        # demand for the whole open-space unit (leader + its followers).
        demand_any = z.demand
        for f in state.zones.values():
            if f.follows == zid and f.demand:
                demand_any = True
        if demand_any is None:
            return  # no valve signal -> can't classify the window
        # B4: a transient consenso read can't be classified — treating it as "off"
        # would mislabel a cooling window as a passive {a,b,c} window and poison
        # the model. Skip the sample (don't clear the buffer; a dropout is brief).
        if state.consenso_freddo in TRANSIENT_STATES:
            return
        w = (
            bool(demand_any)
            and state.consenso_freddo == "on"
            and state.blocco != BLOCCO_BLOCK
        )
        # A w=True (k-learning) window additionally needs a TRUSTED blocco read:
        # a transient blocco could hide an active block, so don't admit a k window
        # (observer-blocco-read-poisons-k).
        if w and state.blocco in TRANSIENT_STATES:
            return
        buf = self._buf.setdefault(zid, [])
        prev_w = self._last_w.get(zid)
        if prev_w is not None and w != prev_w:
            buf.clear()
            self._edge_skip[zid] = MODEL_W_EDGE_SKIP
        self._last_w[zid] = w
        if self._edge_skip.get(zid, 0) > 0:
            self._edge_skip[zid] -= 1
            return
        now = state.now
        # Gap guard: skipped samples (fallback/degraded/transient/None inputs)
        # leave the buffer intact, so without this a window could bridge an
        # unobserved interval containing a chilled-water stint (e.g. a sun.sun
        # outage across a valve open+close) and learn from it as "passive".
        # Singles / the ~40 s KNX blips pass; anything longer restarts the window.
        if buf and (now - buf[-1][0]).total_seconds() > MODEL_GAP_MAX_S:
            buf.clear()
        buf.append((now, float(temp), float(t_out), float(solar), z.fan_pct, z.manuale_on))
        while buf and (now - buf[0][0]) > self._max_window:
            buf.pop(0)
        if not buf or (now - buf[0][0]).total_seconds() / 3600.0 < self._window_h:
            return
        rate = estimate_rate([(s[0], s[1]) for s in buf], min_span_h=self._window_h)
        if rate is None:
            return
        n = len(buf)
        mt_out = sum(s[2] for s in buf) / n
        mtemp = sum(s[1] for s in buf) / n
        msolar = sum(s[3] for s in buf) / n
        if not w:
            # F2a: passive {a,b,c} on a no-chilled-water window.
            self.params[zid] = rls_passive_update(
                self.params[zid], dt_dt=rate, t_out=mt_out, temp=mtemp, solar=msolar,
                forgetting=MODEL_FORGETTING, bounds=self._bounds,
            )
            # v0.73.0 self-heal: a fit pinned on its clamps has diverged; the
            # RLS covariance would keep it there. Restart from the prior.
            # Only once the fit has had its data: a clamp touched in the first
            # high-gain updates is a transient, not a divergence.
            if (
                self.params[zid].n >= MODEL_ABC_CONF_MIN
                and "saturated" in self.validity(zid).reasons
            ):
                _LOGGER.info(
                    "Zone %s thermal model saturated its bounds "
                    "(a=%.4f b=%.6f c=%.3f): re-seeding from the prior",
                    zid, self.params[zid].a, self.params[zid].b, self.params[zid].c,
                )
                self.params[zid] = reseed_passive(self.params[zid], self._prior())
        else:
            # F2b: capacity k — only on a HELD, STEADY fan window (manuale on by
            # us + a known %), never from AUTO/unknown or a pull-down transient.
            # k-freeze (STORY_SEFF §4.3): k_obs derives from G computed off the
            # passive params, so a w=True window may only update k when {a,b,c}
            # is IDENTIFIED (count-confident AND solar-excited). After a units
            # rebase s_hi is 0 → k learning (and its n_k confidence) suspends
            # automatically until b re-identifies in the new units — otherwise
            # the systematically-signed G error of an unlearned b walks k while
            # inflating its confidence.
            identified = abc_identified(
                self.params[zid], conf_min=MODEL_ABC_CONF_MIN,
                solar_excitation_min=MODEL_SOLAR_EXCITATION_MIN,
            )
            fans = [s[4] for s in buf]
            # v0.73.0: the regressor is the valve (open for the whole window by
            # construction — windows split on every valve edge) times the
            # DELIVERED airflow. A known, steady % is enough; it no longer has
            # to be held by us in manual — KNX AUTO runs these fans at a known
            # %, so AUTO windows are valid k evidence (they were ~all the data).
            # A room with no working fancoil never learns k (sala giochi).
            # v0.75.2 review: a multi-unit leader (living_room: salotto +
            # kitchen) splits windows only on the OR of its valves and reads
            # only the first unit's %, so an AUTO window can hide one valve
            # cycling / a different stage — keep the held-manual requirement.
            multi_unit = len(z.fancoil_units) > 1
            held_ok = (not multi_unit) or all(s[5] for s in buf)
            if identified and held_ok and self.has_actuator(zid) and all(
                f is not None for f in fans
            ) and (
                max(fans) - min(fans) <= MODEL_CAP_FAN_STABILITY
            ):
                u = (sum(fans) / n) / 100.0
                if u > 0:
                    self.params[zid] = rls_capacity_update(
                        self.params[zid], dt_dt=rate, t_out=mt_out, temp=mtemp,
                        solar=msolar, u=u, forgetting=MODEL_FORGETTING,
                        bounds=self._bounds,
                    )
        buf.clear()
        buf.append((now, float(temp), float(t_out), float(solar), z.fan_pct, z.manuale_on))

    # -- persistence (engine drives the Store) --------------------------------
    def load(self, data: dict | None) -> None:
        """Seed params from the persisted store; reject corrupt/unphysical rows
        (a negative k must never reach capacity_fan)."""
        for zid, d in (data or {}).items():
            try:
                p = ThermalParams(
                    a=float(d["a"]), b=float(d["b"]), c=float(d["c"]), k=float(d["k"]),
                    p=tuple(float(x) for x in d["p"]), p_k=float(d["p_k"]),
                    n=int(d.get("n", 0)), n_k=int(d.get("n_k", 0)),
                    s_hi=float(d.get("s_hi", 0.0)),
                    err_ewma=float(d.get("err_ewma", 0.0)),
                    ref_ewma=float(d.get("ref_ewma", 0.0)),
                    n_val=int(d.get("n_val", 0)),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if (
                len(p.p) == 9
                and all(math.isfinite(x) for x in (p.a, p.b, p.c, p.k, p.p_k, p.s_hi, *p.p))
                and p.a >= 0 and p.b >= 0 and p.c >= 0 and p.k > 0 and p.s_hi >= 0
            ):
                # v0.73.0 migration: a row outside the tightened clamp box (or a
                # k for a room without a working fancoil) is not a learned model,
                # it is a divergence — restart that part from the prior.
                prior = self._prior()
                if p.a > MODEL_MAX_A or p.b > MODEL_MAX_B or p.c > MODEL_MAX_C:
                    _LOGGER.info(
                        "Zone %s stored model outside the physical bounds "
                        "(a=%.4f b=%.6f c=%.3f): re-seeding from the prior",
                        zid, p.a, p.b, p.c,
                    )
                    p = reseed_passive(p, prior)
                elif p.k > MODEL_MAX_K or (p.n_k > 0 and not self.has_actuator(zid)):
                    _LOGGER.info(
                        "Zone %s stored capacity k=%.3f invalid: re-seeding k", zid, p.k
                    )
                    p = reseed_capacity(p, prior)
                self.params[zid] = p
                # S_eff: rows without the tag were fitted to GHI by construction
                # (pre-STORY_SEFF store); ensure_units rebases on first mismatch.
                self._s_units[zid] = str(d.get("s_units", SEFF_UNITS_GHI))

    def dump(self) -> dict:
        return {
            zid: {
                "a": p.a, "b": p.b, "c": p.c, "k": p.k,
                "p": list(p.p), "p_k": p.p_k, "n": p.n, "n_k": p.n_k, "s_hi": p.s_hi,
                "err_ewma": p.err_ewma, "ref_ewma": p.ref_ewma, "n_val": p.n_val,
                "s_units": self._s_units.get(zid, SEFF_UNITS_GHI),
            }
            for zid, p in self.params.items()
        }


class RegimeCoordinator:
    """F3c: synchronizes the house RUN/REST in the MEDIUM regime so the PdC does
    fewer, longer cycles. NOT a merge controller — the engine drives it explicitly
    (it needs the regime + center), and it returns the per-leader phase_override
    map (handed to FanBandController) + its BLOCCO opinion. Holds RegimeState.

    Rest is enforced through the band setpoint (valves close), not BLOCCO, so the
    fail-safe fully restores native KNX. BLOCCO is only RELEASE here (override the
    duty cooloff — coalescing handles the rest). Resets when not coalescing, so a
    transition out of MEDIUM hands every room back to per-room band control.
    """

    def __init__(self) -> None:
        self._rs = RegimeState()

    @property
    def regime_state(self) -> RegimeState:
        return self._rs

    def step(
        self, state: HouseState, *,
        regime: str, center: float | None, min_on, min_off,
    ) -> tuple[dict[str, str], str | None]:
        """Advance coalescing. Returns (phase_override, blocco_opinion). When not
        in MEDIUM (or no eligible leaders) it resets and yields ({}, None) so the
        legacy DutyController BLOCCO + per-room band control take over."""
        if regime != REGIME_MEDIUM or center is None or _free_cooling(state):
            self._rs = RegimeState()
            return {}, None
        # Same leader set as the duty comfort-breach (shared helper) so the two
        # never disagree on which rooms count.
        leaders = active_cooling_leaders(state)
        if not leaders:
            self._rs = RegimeState()
            return {}, None
        band = state.band_width if state.band_width is not None else DEFAULT_BAND_WIDTH
        room_temps = {z.zone_id: z.temp for z in leaders}
        breach = state.duty_comfort_max is not None and any(
            z.temp > state.duty_comfort_max for z in leaders
        )
        self._rs, house_phase = coalesce_phase(
            self._rs, room_temps=room_temps, center=center, band=band, now=state.now,
            min_on=min_on, min_off=min_off,
            enter_frac=COALESCE_ENTER_FRACTION, exit_frac=COALESCE_EXIT_FRACTION,
            comfort_breach=breach,
        )
        override = {z.zone_id: house_phase for z in leaders}
        return override, BLOCCO_RELEASE


class CoolingController:
    """The one cooling organism (Tier-1 M1): regime coalescing + duty BLOCCO +
    band slam/fan, folded from RegimeCoordinator + DutyController +
    FanBandController — the composition that used to live as engine
    list-ordering (regime BLOCCO prepended before duty, engine.py; controllers
    merged before pure policies) made EXPLICIT, internal, and unit-testable.
    Called ONLY on actuating passes (the stateful timers advance there and
    nowhere else); the #11 plan view reads `.duty` / `.regime_state` read-only.

    BLOCCO precedence is the ONE explicit line in `__call__`: a coalescing
    RELEASE beats the duty opinion. `duty_pass` ALWAYS runs — its timers must
    advance even while the regime overrides (identical to the old engine, where
    DutyController ran every actuating cycle and merely lost the merge). The
    returned dict keeps BLOCCO FIRST so the engine's per-lever write order is
    byte-identical to the old [regime?, duty, band] merge.

    TWO declared deviations from the old code (both documented in
    STORY_TIER1_COOLING_CONTROLLER §4/§5.6 + §8, pinned by
    tests/test_cooling_identity.py): (1) gate reads are SNAPSHOT-CONSISTENT
    (`state.duty_enabled` / `state.fan_pacing_enabled`) — the old
    `engine._regime_step` re-read the live switches mid-cycle, so a mid-cycle
    switch flip could diverge for one cycle across the engine's awaits;
    (2) `state.config is None` counts as gate-off — the old code would have
    raised on a config-less state (production-unreachable: build_house_state
    always attaches config).

    `regime_driving` is the regime the coalescing actually USED this pass
    ("low" whenever any gate is off) — named so it can never be conflated with
    the plan view's always-on `regime` classification (which stays a separate,
    byte-untouched computation until P6).

    Sub-pass bodies are moved VERBATIM from the trio (unit tests port as
    renames at P3); `_duty` / `_states` / `_last_fan` / `_rs` keep their names
    (test-visible surface). The trio remains in this module UNWIRED through the
    v0.40.0 soak as the differential identity oracle; deleted at P3.
    """

    def __init__(self) -> None:
        self._states: dict[str, BandState] = {}
        self._last_fan: dict[str, int] = {}
        self._at_peak = False  # deadbanded peak latch (see peak_latch)
        self._duty = DutyState()
        self._rs = RegimeState()
        self.regime_driving: str = "low"

    @property
    def duty(self) -> DutyState:
        """The live cross-cycle duty state (read by the #11 plan view)."""
        return self._duty

    @property
    def regime_state(self) -> RegimeState:
        return self._rs

    # ---- public sub-passes: bodies moved VERBATIM from the trio --------------

    def regime_pass(self, state: HouseState) -> tuple[dict[str, str], str | None]:
        """F3c: classify the regime and, if coalescing is enabled + MEDIUM,
        advance the coordinator; returns (phase_override, BLOCCO opinion).
        Gated by regime_enabled AND duty AND fan_pacing; when any gate is off
        this is a RESET pass (regime "low" flows through and clears the
        coalescing state) — NEVER a skip, so re-enabling starts fresh.
        = engine._regime_step + RegimeCoordinator.step, folded. `state.config`
        None (bare test states) counts as gate-off (production always builds it).
        """
        cfg = state.config
        coalescing = (
            cfg is not None
            and cfg.regime_enabled
            and state.duty_enabled
            and state.fan_pacing_enabled
        )
        if not coalescing:
            self.regime_driving = "low"
            return self._coalesce_step(
                state, regime="low", center=None, min_on=None, min_off=None
            )
        load = house_load_index(
            state, default_a=COOL_GAIN_OUTDOOR, default_b=COOL_GAIN_SOLAR,
            default_c=COOL_GAIN_BASE, default_capacity=COOL_CAPACITY,
            k_conf_min=REGIME_K_CONF_MIN,
        )
        at_peak = (
            state.outdoor_temp is not None and state.duty_peak_outdoor is not None
            and state.outdoor_temp >= state.duty_peak_outdoor
        )
        free_cool = (
            state.free_cool_enabled and state.season == SEASON_SUMMER
            and state.outdoor_temp is not None and state.free_cool_threshold is not None
            and state.outdoor_temp < state.free_cool_threshold
        )
        regime = select_regime(
            load, at_peak=at_peak, free_cool=free_cool,
            peak_ratio=cfg.regime_peak_ratio, medium_ratio=cfg.regime_medium_ratio,
        )
        center = (
            state.house_setpoint + state.mode_offset
            if (state.house_setpoint is not None and state.mode_offset is not None)
            else None
        )
        self.regime_driving = regime
        return self._coalesce_step(
            state, regime=regime, center=center,
            min_on=cfg.min_compressor_on, min_off=cfg.min_compressor_off,
        )

    def _coalesce_step(
        self, state: HouseState, *,
        regime: str, center: float | None, min_on, min_off,
    ) -> tuple[dict[str, str], str | None]:
        """RegimeCoordinator.step VERBATIM (holds self._rs): advance coalescing;
        resets and yields ({}, None) when not MEDIUM / no leaders / free-cool.
        NOTE (R2 seam): still driven by the scalar center the caller computed —
        R1's resolved per-zone centers land here at P5 (deviation space)."""
        if regime != REGIME_MEDIUM or center is None or _free_cooling(state):
            self._rs = RegimeState()
            return {}, None
        # Same leader set as the duty comfort-breach (shared helper) so the two
        # never disagree on which rooms count.
        leaders = active_cooling_leaders(state)
        if not leaders:
            self._rs = RegimeState()
            return {}, None
        band = state.band_width if state.band_width is not None else DEFAULT_BAND_WIDTH
        room_temps = {z.zone_id: z.temp for z in leaders}
        breach = state.duty_comfort_max is not None and any(
            z.temp > state.duty_comfort_max for z in leaders
        )
        self._rs, house_phase = coalesce_phase(
            self._rs, room_temps=room_temps, center=center, band=band, now=state.now,
            min_on=min_on, min_off=min_off,
            enter_frac=COALESCE_ENTER_FRACTION, exit_frac=COALESCE_EXIT_FRACTION,
            comfort_breach=breach,
        )
        override = {z.zone_id: house_phase for z in leaders}
        return override, BLOCCO_RELEASE

    def duty_pass(self, state: HouseState) -> Desired:
        """#9 duty BLOCCO. = DutyController.__call__ VERBATIM (holds self._duty):
        explicit {BLOCCO: RELEASE} on disable, B4 transient-consenso FREEZE,
        duty_decision advance."""
        if (
            not state.duty_enabled
            or state.duty_max_stint is None
            or state.duty_cooloff is None
        ):
            self._duty = DutyState()  # forget timers while disabled
            # Explicit RELEASE, not a silent {}: an empty dict drops the lever
            # from `desired`, so a block asserted just before disable would never
            # be actively cleared (merge only releases on a *present* None). The
            # only writer of BLOCCO is duty/regime, and RELEASE is idempotent, so
            # opining "off" whenever duty is off is always the safe baseline.
            return {BLOCCO_LEVER: BLOCCO_RELEASE}
        at_peak = (
            state.outdoor_temp is not None
            and state.duty_peak_outdoor is not None
            and state.outdoor_temp >= state.duty_peak_outdoor
        )
        # B4: a transient consenso read (a dropped KNX telegram) must NOT be read
        # as "not cooling" — that would reset the stint timer, letting the villa
        # re-accrue a fresh full stint after every dropout. FREEZE the DutyState
        # and re-emit the cooloff-consistent BLOCCO opinion instead. (at_peak /
        # precool still force a release below, since neither depends on consenso.)
        if state.consenso_freddo in TRANSIENT_STATES and not at_peak and not state.precool:
            return {
                BLOCCO_LEVER: (
                    BLOCCO_BLOCK if self._duty.cooloff_until is not None
                    else BLOCCO_RELEASE
                )
            }
        cooling = state.consenso_freddo == "on"
        self._duty, blocco = duty_decision(
            cooling,
            _comfort_breach(state),
            state.now,
            self._duty,
            state.duty_max_stint,
            state.duty_cooloff,
            at_peak=at_peak,
            precool=state.precool,
        )
        return {BLOCCO_LEVER: blocco}

    def _release_all(self, state: HouseState) -> Desired:
        """Hand every fan we were holding back to AUTO (manuale off), once. Levers
        not present in `desired` are NOT auto-released by the engine, so on
        disable/season-flip we must emit the releases explicitly."""
        if not self._states:
            return {}
        out: Desired = {}
        for zid in self._states:
            z = state.zones.get(zid)
            if z:
                for _fan, manuale in z.fancoil_units:
                    out[switch_lever(manuale)] = "off"
        self._states.clear()
        self._last_fan.clear()
        return out

    def band_pass(
        self, state: HouseState, phase_override: dict[str, str] | None = None
    ) -> Desired:
        """#3 v2 comfort-band + capacity fan. = FanBandController.__call__
        VERBATIM (holds self._states / self._last_fan), incl. the R1 resolved
        center read, the night-bedroom pop, the released-zone bookkeeping and
        the _last_fan hysteresis asymmetries (all load-bearing — see STORY §4)."""
        if not state.fan_pacing_enabled or state.season != SEASON_SUMMER:
            return self._release_all(state)
        override = phase_override or {}
        center_base = None
        if state.house_setpoint is not None and state.mode_offset is not None:
            center_base = state.house_setpoint + state.mode_offset
        free_cool = _free_cooling(state)
        band = state.band_width if state.band_width is not None else DEFAULT_BAND_WIDTH
        slam = state.band_slam if state.band_slam is not None else DEFAULT_BAND_SLAM
        out: Desired = {}
        for z in state.zones.values():
            if not _is_cooling_leader(z):
                continue  # followers + non-fancoil are not leaders
            if z.bedroom and state.night_active:
                self._states.pop(z.zone_id, None)  # #2b camere silenziose owns it
                continue
            eligible = (
                center_base is not None
                and z.enabled and not z.paused and not free_cool
            )
            # The band center (R1): resolved ONCE per cycle by the engine's
            # annotate_centers — planner reference ▸ compose_center ladder ▸ base,
            # clamped/floored at the single resolve_center site — so the band, the
            # coalescing coordinator and sensor.hvac_plan all read the SAME center.
            # A None on an eligible leader means the annotate call is missing or
            # misordered: the engine WARNs loudly (_check_unresolved_centers) and
            # the band degrades to the base center meanwhile.
            # #2: the fallback base gets the per-zone trim too (the resolved
            # center already includes it via resolve_center).
            center = (None if center_base is None
                      else center_base + z.setpoint_offset + z.night_trim)
            if eligible and z.resolved_center is not None:
                center = z.resolved_center
            # F3c: when the regime coordinator coalesces, it dictates the phase;
            # the band controller still slams the setpoint + sizes the fan exactly
            # as usual, so exactly ONE component decides the phase per zone.
            if eligible and z.zone_id in override:
                phase = override[z.zone_id]
                setpoint = round((center - slam) if phase == "run" else (center + slam), 2)
            else:
                phase, setpoint = band_step(
                    self._states.get(z.zone_id, BandState()).phase,
                    eligible=bool(eligible),
                    temp=z.temp,
                    center=center if eligible else None,
                    band=band,
                    slam=slam,
                )
            self._states[z.zone_id] = BandState(phase=phase)
            if phase == "released":
                self._last_fan.pop(z.zone_id, None)
                for _fan, manuale in z.fancoil_units:
                    out[switch_lever(manuale)] = "off"  # hand back to AUTO
                continue
            out[temperature_lever(z.climate)] = setpoint
            if phase == "run":
                # F2: use the learned (blended) model where available, else priors.
                a = z.model_a if z.model_a is not None else COOL_GAIN_OUTDOOR
                b = z.model_b if z.model_b is not None else COOL_GAIN_SOLAR
                c = z.model_c if z.model_c is not None else COOL_GAIN_BASE
                k = z.model_k if (z.model_k and z.model_k > 0) else COOL_CAPACITY
                # Deadbanded house-level peak latch: outdoor jitter around the
                # threshold must not flip the 100% backstop every cycle.
                self._at_peak = peak_latch(
                    self._at_peak, state.outdoor_temp, state.duty_peak_outdoor
                )
                # 2026-07-04 sizing law: envelope gain + stored-heat extraction
                # (temp excess over the center), RUN-floored, peak-backstopped —
                # the one law shared with the planner sim (run_fan_pct).
                pct = run_fan_pct(
                    temp=z.temp, outdoor=state.outdoor_temp, solar=z.s_eff,
                    center=center, band=band,
                    a=a, b=b, c=c, k=k,
                    pulldown=COOL_PULLDOWN, pulldown_hours=COOL_PULLDOWN_HOURS,
                    run_floor=COOL_RUN_FAN_FLOOR, fan_min_pct=z.fan_min,
                    at_peak=self._at_peak, step=FAN_LEVEL_STEP,
                    last_level=self._last_fan.get(z.zone_id),
                    hysteresis=FAN_LEVEL_HYSTERESIS,
                )
                self._last_fan[z.zone_id] = pct
            else:  # rest -> min circulation (0 = off, held)
                pct = z.fan_min
                self._last_fan.pop(z.zone_id, None)
            for fan, manuale in z.fancoil_units:
                out[switch_lever(manuale)] = "on"
                out[fan_lever(fan)] = pct
        return out

    # ---- the merge-controller entry ------------------------------------------

    def __call__(self, state: HouseState) -> Desired:
        # v0.64: old RUN/REST band and F3 coalescing are retired from the live
        # organism. CoolingController now owns only the independently validated
        # central duty/BLOCCO protection; pure band/F3 helpers stay for dormant
        # F4c advisory calculations.
        return self.duty_pass(state)


class GymDampController:
    """v0.90.0 palestra + bagno palestra damp (opt-in `switch.gym_damp`).

    Owns ONE lever: the bathroom dehumidifier's Shelly plug (`power:`). The
    palestra split's part (`dry` in summer) is only DECIDED here and read by
    `SplitGroupController`, the split head's single writer — so this controller
    must run before it in the controller tuple.

    Keeps the view + the hysteresis/stage-2 timers live while dark, so the
    sensor shows what it would do before the switch is flipped. A plug change we
    didn't command (HA UI, Shelly app, Matter/Apple Home) is a manual override
    the arbiter concedes (2 h backoff). The plug state found at our first write
    is snapshotted and restored by the fail-safe.
    """

    def __init__(self) -> None:
        self.decision: GymDampDecision | None = None   # read by SplitGroupController
        self.view: dict | None = None
        self._active = False
        self._stage2_since = None
        self._blind_since = None
        self._split_active = False    # v0.92.0 off-season split hysteresis
        self._dwell: tuple[bool, object] | None = None
        self._snapshot: bool | None = None

    def failsafe_power(self) -> dict[str, str]:
        """Plug state to restore on hand-back ({} if we never took it)."""
        if self._snapshot is None:
            return {}
        return {GYM_DEHUM_SWITCH: "on" if self._snapshot else "off"}

    def handed_back(self) -> None:
        self._snapshot = None
        self._dwell = None

    def observe_dark(self, state: HouseState) -> None:
        self._decide(state, actuate=False)

    @staticmethod
    def _split_status(state: HouseState) -> tuple[bool, bool]:
        """(available, yielding) of the palestra split for the damp law."""
        z = next(
            (m for m in split_members(state) if m.split_role == SPLIT_ROLE_COMFORT),
            None,
        )
        available = (
            state.split_enabled and z is not None and z.split_climate is not None
            and (z.split_mode or "unavailable") not in ("unavailable", "unknown")
        )
        summer = state.season == SEASON_SUMMER
        return available, SplitGroupController._heat_call(state, summer)

    def _decide(self, state: HouseState, *, actuate: bool) -> GymDampDecision:
        now = state.now
        summer = state.season == SEASON_SUMMER
        available, yielding = self._split_status(state)
        knx_or_up = (state.gym_rh_palestra, state.gym_rh_bagno, state.gym_rh_fallback)
        if all(v is None for v in knx_or_up):
            self._blind_since = self._blind_since or now
        else:
            self._blind_since = None
        stage2 = now - self._stage2_since if self._stage2_since is not None else None
        decision = gym_damp_decision(
            *knx_or_up, summer=summer, active=self._active,
            split_available=available, split_yielding=yielding,
            stage2_elapsed=stage2, stage2_delay=state.gym_stage2_delay,
            blind_for=now - self._blind_since if self._blind_since else None,
            blind_hold=GYM_BLIND_HOLD,
            ceiling=state.gym_rh_ceiling, release=state.gym_rh_release,
            split_active=self._split_active, door_open=state.gym_door_open,
            split_rh_closed=state.gym_split_rh_closed,
            split_rh_open=state.gym_split_rh_open,
            split_hysteresis=GYM_SPLIT_HYSTERESIS,
            temp=state.gym_temp, split_min_temp=GYM_SPLIT_MIN_TEMP,
        )
        self._active = decision.active
        self._split_active = decision.split_active
        # stage 2 clock: the split drying alone while still at/above the ceiling
        above = decision.rh_ctrl is not None and decision.rh_ctrl >= state.gym_rh_ceiling
        if summer and decision.split_humidity == "dry" and above:
            self._stage2_since = self._stage2_since or now
        elif decision.rh_ctrl is not None or not summer:
            self._stage2_since = None
        enabled = actuate and state.gym_enabled
        self.decision = decision if enabled else None
        self.view = {
            "rh_palestra": state.gym_rh_palestra,
            "rh_bagno": state.gym_rh_bagno,
            "rh_fallback": state.gym_rh_fallback,
            "rh_palestra_media": _round(
                gym_palestra_rh(state.gym_rh_palestra, state.gym_rh_fallback)
            ),
            "rh_ctrl": decision.rh_ctrl,
            "source": decision.source,
            "reason": decision.reason if enabled else REASON_DISABLED,
            "wanted_reason": decision.reason,
            "dehum_wanted": decision.dehum,
            "split_wanted": decision.split_humidity,
            "dewpoint_palestra": _round(dew_point(state.gym_temp, state.gym_rh_palestra)),
            "dewpoint_bagno": _round(dew_point(state.gym_temp, state.gym_rh_bagno)),
            "dewpoint_outdoor": state.gym_dewpoint_outdoor,
            "ceiling": state.gym_rh_ceiling,
            "release": state.gym_rh_release,
            "door_open": state.gym_door_open,
            "split_threshold": decision.split_threshold,
            "dehum_on": state.gym_dehum_on,
            "dehum_power": state.gym_dehum_power,
            "stage2_since": self._stage2_since.isoformat() if self._stage2_since else None,
            "blind_since": self._blind_since.isoformat() if self._blind_since else None,
            "enabled": enabled,
        }
        return decision

    def __call__(self, state: HouseState) -> Desired:
        decision = self._decide(state, actuate=True)
        if not state.gym_enabled:
            self._dwell = None
            return {}
        on, since = split_dwell(
            decision.dehum, self._dwell, state.now,
            state.gym_dehum_min_on, state.gym_dehum_min_off,
        )
        self._dwell = (on, since)
        if self._snapshot is None and state.gym_dehum_on is not None:
            self._snapshot = state.gym_dehum_on    # what we found, for the hand-back
        self.view["dehum_commanded"] = on
        return {power_lever(GYM_DEHUM_SWITCH): "on" if on else "off"}


def _round(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None


class SplitGroupController:
    """#6 split-AC trio controller (opt-in `switch.split_ac`, on top of the master).

    Drives the shared Daikin outdoor unit's heads COOL-SIDE ONLY, so it can never
    create a heat↔cool conflict:
      - Cantina (role ``storage``, priority): self-regulating ``cool`` at its
        setpoint — the split idles when the cellar is already cold, and this doubles
        as the dead-man fail-safe. Home/away/season-agnostic (wine, not comfort).
      - Palestra (role ``comfort``): ``cool`` only in summer while someone is home
        and the room is occupied (EP); otherwise ``off``. Radiant owns winter heat.
      - Garage (role ``manual``): NEVER commanded — owner triggers it by hand.

    Emits its own lever family (``hvac_mode:`` / ``temperature:`` / ``fan_mode:`` on
    the ``aircon_*`` entities), disjoint from every other controller/policy. Per-head
    anti-short-cycle dwell (C4) debounces the on/off transitions we command. Yields
    (emits nothing, clears its timers) while the opt-in is off, so the heads stay in
    their manual state — strict deploy-dark.
    """

    def __init__(self, gym: GymDampController | None = None) -> None:
        # v0.90.0: the gym damp law's split part (decided there, written here).
        self._gym = gym
        # per-head committed (on, since) for the dwell guard.
        self._dwell: dict[str, tuple[bool, object]] = {}
        # v0.87.0 wine cellar: last mixed-air reading + the head's hysteresis.
        self._sample: CellarSample | None = None
        self._drying = False
        self._relaxed = False
        self._warm = False
        self.cellar_view: dict | None = None
        # v0.99.0: last seen switch.cellar_split state, snapshotted every cycle —
        # the fail-safe reads it because on unload the switch is already gone.
        self.cellar_head_excluded = False

    @property
    def cellar_sample(self) -> CellarSample | None:
        """The last mixed-air cellar reading (None if none yet). VMC 1 reads it:
        the raw EP value is a stagnant pocket whenever the fan is off."""
        return self._sample

    def observe_dark(self, state: HouseState) -> None:
        """Deploy-dark tick (master off): keep the cellar reading + view live."""
        self._cellar(state, state.zones.get(CELLAR_ZONE), actuate=False)

    def _cellar(
        self, state: HouseState, z: ZoneSnapshot | None, *, actuate: bool = True,
    ) -> Desired:
        """Wine head + circulation fan (v0.87.0). Sampling and the view run even
        while the opt-in is off (read-only); levers only when it is on."""
        summer = state.season == SEASON_SUMMER
        window = cellar_window(
            summer,
            summer_setpoint=state.split_cantina_setpoint or DEFAULT_SPLIT_CANTINA_SETPOINT,
            winter_setpoint=state.cellar_winter_setpoint,
            rh_floor=state.split_rh_floor, rh_ceiling=state.split_rh_ceiling,
        )
        self._sample = cellar_sample(
            self._sample, fan_on=state.cellar_fan_on, fan_since=state.cellar_fan_since,
            now=state.now, temp=state.cellar_temp,
            rh=z.humidity if z is not None else None, mix_min=CELLAR_MIX_MIN,
        )
        fresh = sample_fresh(self._sample, state.now, CELLAR_SAMPLE_MAX_AGE)
        decision = cellar_head(
            window, fresh, drying=self._drying, relaxed=self._relaxed,
            hysteresis=CELLAR_RH_HYSTERESIS, warm=self._warm,
        )
        # v0.88.0: a manual heat call (garage, someone working there in winter)
        # owns the shared outdoor unit — a cooling wine head would block it.
        yielding = self._heat_call(state, summer)
        if yielding:
            decision = CellarDecision("off", None, False, False, REASON_YIELD_HEAT)
        # v0.99.0: the owner excluded the wine head (winter over-drying) — keep it
        # off; the fan, the sampling, the view and the alerts all carry on.
        excluded = not state.cellar_split_enabled
        self.cellar_head_excluded = excluded
        if excluded:
            decision = CellarDecision("off", None, False, False, REASON_EXCLUDED)
        fan_on = cellar_fan_wanted(
            state.now, run_minutes=state.cellar_fan_minutes, drying=decision.drying,
        )
        self.cellar_view = {
            "season": "estate" if summer else "inverno",
            "status": cellar_status(window, fresh),
            "temp": fresh.temp if fresh else None,
            "humidity": fresh.rh if fresh else None,
            "sample_at": self._sample.at.isoformat() if self._sample else None,
            "sample_n": self._sample.n if self._sample else None,
            "window": {
                "setpoint": window.setpoint, "t_low": window.t_low,
                "t_high": window.t_high, "rh_floor": window.rh_floor,
                "rh_ceiling": window.rh_ceiling,
            },
            "mode": decision.mode, "setpoint": decision.setpoint,
            "reason": decision.reason, "fan_wanted": fan_on,
            "fan_on": state.cellar_fan_on,
            "raw_temp": state.cellar_temp,
            "raw_humidity": z.humidity if z is not None else None,
            "enabled": state.split_enabled and actuate,
            "head_excluded": excluded,
            "head_held": False,
        }
        if not (actuate and state.split_enabled) or z is None or z.split_climate is None:
            self._drying = self._relaxed = self._warm = False
            return {}
        self._drying, self._relaxed = decision.drying, decision.relaxed
        self._warm = decision.warm
        on, since = split_dwell(
            decision.mode != "off", self._dwell.get(z.zone_id), state.now,
            state.split_min_on, state.split_min_off,
        )
        self._dwell[z.zone_id] = (on, since)
        if on and decision.mode == "off":     # min-on not served yet: keep cooling
            decision = CellarDecision("cool", window.setpoint, False, False, REASON_HOLD)
            self.cellar_view["head_held"] = True   # off asked, min-on still running
        if not on:
            return {
                hvac_mode_lever(z.split_climate): "off",
                power_lever(CELLAR_FAN): "on" if fan_on else "off",
            }
        out: Desired = {hvac_mode_lever(z.split_climate): decision.mode}
        if decision.setpoint is not None:
            out[temperature_lever(z.split_climate)] = float(decision.setpoint)
        out[fan_mode_lever(z.split_climate)] = SPLIT_FAN_DEFAULT
        out[power_lever(CELLAR_FAN)] = "on" if fan_on else "off"
        return out

    def _humidity_mode(self, z: ZoneSnapshot) -> str | None:
        """The gym damp law's ask for the palestra head (None = not asked)."""
        if self._gym is None or z.split_role != SPLIT_ROLE_COMFORT:
            return None
        decision = self._gym.decision
        return decision.split_humidity if decision is not None else None

    @staticmethod
    def _heat_call(state: HouseState, summer: bool) -> bool:
        """A head we never command (garage) asking for heat — `auto` counts in
        winter, where it heats."""
        for z in split_members(state):
            if z.split_role != "manual":
                continue
            mode = (z.split_mode or "").lower()
            if mode == "heat" or (mode == "auto" and not summer):
                return True
        return False

    def __call__(self, state: HouseState) -> Desired:
        out: Desired = self._cellar(state, state.zones.get(CELLAR_ZONE))
        if not state.split_enabled:
            self._dwell.clear()
            return {}
        summer = state.season == SEASON_SUMMER
        home = state.house_mode not in (HOUSE_MODE_AWAY, HOUSE_MODE_VACATION)
        cantina_sp = state.split_cantina_setpoint or DEFAULT_SPLIT_CANTINA_SETPOINT
        comfort_sp = state.split_palestra_setpoint or state.house_setpoint or cantina_sp
        for z in split_members(state):
            if z.split_climate is None or z.split_role == SPLIT_ROLE_STORAGE:
                continue               # the wine head is _cellar's (always on, cool-side)
            tgt = split_head_target(
                z.split_role, summer=summer, home=home,
                occupied=bool(z.occupied),
                temp=z.split_temp if z.split_temp is not None else z.temp,
                rh=z.humidity,
                cantina_setpoint=cantina_sp, comfort_setpoint=comfort_sp,
                rh_ceiling=state.split_rh_ceiling, rh_floor=state.split_rh_floor,
                humidity_mode=self._humidity_mode(z),
            )
            if tgt is None:            # 'manual' (garage) / unknown -> never commanded
                self._dwell.pop(z.zone_id, None)
                continue
            mode, setpoint = tgt
            if self._heat_call(state, summer):
                mode, setpoint = "off", None    # the garage's heat owns the outdoor unit
            desired_on = mode != "off"      # cool AND dry are "on" (cool-side)
            eff_on, since = split_dwell(
                desired_on, self._dwell.get(z.zone_id), state.now,
                state.split_min_on, state.split_min_off,
            )
            self._dwell[z.zone_id] = (eff_on, since)
            hv = hvac_mode_lever(z.split_climate)
            if not eff_on:
                out[hv] = "off"        # off subsumes the on/off lever; no setpoint/fan
                continue
            # ON: emit mode -> setpoint -> fan (C7 order; dict insertion order kept).
            # When the dwell HOLDS us on past a desired-off (min-on not elapsed) keep
            # cooling at the comfort setpoint rather than emitting the desired `off`.
            # v0.92.0: outside summer the only reason to be on is `dry` — a
            # min-on hold keeps drying, never cools a heated room.
            hold_mode, hold_sp = ("cool", comfort_sp) if summer else ("dry", None)
            emit_mode = mode if desired_on else hold_mode
            emit_sp = setpoint if desired_on else hold_sp
            out[hv] = emit_mode        # cool OR dry (both cool-side); dry has no setpoint
            if emit_sp is not None:
                out[temperature_lever(z.split_climate)] = float(emit_sp)
            out[fan_mode_lever(z.split_climate)] = SPLIT_FAN_DEFAULT
        return out
