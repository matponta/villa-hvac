# CLAUDE.md — Villa HVAC integration

Context for Claude Code working on the `villa_hvac` custom Home Assistant
integration. Read this first.

## What this is

An **orchestration** integration for the KNX climate system of Villa Pontacolone.
It does NOT replace the KNX thermostats: it supervises them — reads room sensors
+ presence + weather + the heat-pump call signals, and writes back **KNX presets**
(and later fan stages) to implement: occupancy/night setback, window pause,
fan modulation, solar shading, demand coalescing, long-term zone disable, and
anticipatory radiant heating.

Target: Home Assistant **2026.4.3** (**Python ≥3.14.2** — the 2026.4.x line
dropped 3.13; venv + CI must be 3.14). Single instance, config-flow.

## Critical verified facts (don't re-derive; tested live 2026-06-23)

- **The real PdC call is NOT `climate.hvac_action`** — that attribute is only the
  *mode* (cool/heat). The real call signals are KNX binary_sensors:
  - `binary_sensor.ct_consenso_freddo_villa` — cooling call
  - `binary_sensor.ct_consenso_caldo_villa` — heating call
- **CORRECTION (ETS-verified 2026-06-24): fan % is NOT the cooling-demand
  signal.** The real per-room cooling actuator is the fancoil **chilled-water
  valve (EV FAN, on/off)** — see "Cooling actuation" below. The fan runs ~constant
  100% in AUTO (its commanded % only "holds" in MANUAL); the valve cycles to hold
  setpoint. So `fan.percentage>0` ≠ demand; the **valve state (4/7/x)** is demand.
- **The disable lever:** setting a KNX thermostat preset to `building_protection`
  drives the zone off → cooling consenso drops after a **~1–2 min KNX off-delay**
  (how #10 gates a zone). Note presets and the `temperature` setpoint are
  INDEPENDENT on these climates (changing preset doesn't change `temperature`).
- **#3 reborn as fan PACING (was "dropped"; verified 2026-06-27):** the fancoil
  fan is CONTINUOUS (`percentage_step:1`) and in MANUAL (`switch.fancoil_*_manuale`
  ON) it HOLDS the exact set % — KNX does NOT re-assert it (history: held 33 for
  hours, only changed when commanded, survived an HA restart). So fan % IS a
  per-room cooling-RATE lever *in manual*. #3 = pace each room's fan within #9's
  coalesced run (steady % sized to reach target over the window; two-phase
  approach→maintain past a configurable extended-run threshold). It is the
  per-room EXECUTOR of #9, not a separate feature. (In AUTO the % is noisy and ~100%
  — only manual holds a value; see the manual-override re-assert guardrail below.)
- **A KNX fancoil in AUTO does NOT restart a fan whose switch object was written
  OFF (VERIFIED live 2026-07-12).** Only an explicit ON write (wall press / bus /
  our `fan.turn_on`) revives it — the fancoil controller does NOT re-arm the fan
  on its own when the room calls for cooling. Combined with the interlock (fan OFF
  ⇒ EV valve held CLOSED, proven 2026-07-02/03), any hand-back that releases the
  `manuale` switch but leaves the fan's ON/OFF object OFF strands the zone: it
  silently never cools, and the lever model reads all-satisfied throughout (the
  dead state is INVISIBLE). Padronale was a dead zone 09:31→16:04 on 2026-07-12
  (mild night ⇒ #2b heat-guard never fired ⇒ nothing re-armed the fan at wake).
  ⇒ every path that turns a fan OFF must have a matching re-arm (v0.56.0 fixes the
  #2b release, the fail-safe, + an engine self-heal watchdog — see #2b + Guardrails).
- KNX climates: `hvac_modes: [cool, heat]` (no `off`), `supported_features: 17`
  (target temp + preset), presets `[building_protection, auto, economy, comfort,
  standby]`. Fan speed is a **separate `fan.*` entity**, not on the climate.
- **GOTCHA — season/"are-we-cooling" signal (bit us 2026-06-24):** do NOT gate on
  `sensor.s5a_villa_modo` — it's a *dynamic operating state* that reads `Off` when
  the PdC isn't actively running, so a condition on `== "Raffrescamento"` silently
  fails and the cooling branch is skipped. Use the **thermostat hvac mode**
  (`climate.*` state `cool`/`heat` — local & robust, what #2's season auto-detect
  already does) or `sensor.s5a_stagione` (`Estate`/`Inverno`). This broke the
  legacy `clima_applica_modalita_casa` Via→28 branch; fixed by gating on
  `climate.salotto_termostato_2 == "cool"`. Keep the integration's season-aware
  map on the same robust signal — don't reintroduce `s5a_villa_modo`.

## Cooling actuation — the real signal chain (ETS-verified 2026-06-24)

From `../knx/GroupAddressesReport_2026-03-12` (group 4 VALVOLE):
- **EV FAN water valves = per-room cooling demand/actuator** (on/off OPEN-CLOSE):
  command `4/6/x`, **state `4/7/x`**. Local index x: Salotto 1 · Studio+P1 2 ·
  Rack 3 · Sala Giochi 4 · Cucina 10 · Padronale 11 · Ospiti 12 · Gabriele 13.
  Valve OPEN = that room is actually cooling. **This is the true demand signal**
  (exposed as `binary_sensor.fancoil_*_valvola` via `knx/knx_fancoil_valves.yaml`).
- `consenso_freddo` (2/1/213) ≈ **OR of the EV FAN valves** → PdC chilled water.
- **Central lever: Consenso Freddo BLOCCO `2/2/213`** — force-stop the villa
  cooling call (exposed as `switch.ct_blocco_freddo_villa`). **Polarity VERIFIED
  live 2026-06-30: `on` = BLOCK (consenso dropped to off within ~1 min), `off` =
  ALLOW (consenso recovered) — matches the code (`BLOCCO_BLOCK="on"`).** This is
  #9's real actuator.
- EV HEAT valves (4/0/4/1) are the **winter radiant** testine — not cooling.
- Season changeover per thermostat `7/6/x` (cooling/heating) + global `0/0/5`
  ESTATE / `0/0/6` INVERNO.
- **Mass-bound AND gain-limited at peak (camera_padronale, two tests):**
  - best-case (evening, ~0 sun, fan 100%, setpoint 22): steady **~0.85 °C/h, no
    plateau** (26.6→25.9 / 50 min) → mass-bound, NOT a hard capacity ceiling.
  - peak-sun (2026-06-25 16:00, outdoor 34.5 °C, solar ~300–400 W/m², setpoint 22,
    30 min): **~ZERO net cooling — held 27.1 °C flat** (even drifted up). At peak
    the fancoil only offsets the solar+envelope gain to a draw.
  ⇒ Dominant levers for the hard rooms are **load reduction: solar shading (#6) +
  anticipatory pre-cool (#7)** (bank coolth in cool hours), NOT coalescing/fan
  tricks. (Tests run via a one-shot HA automation; Claude harvest task can't reach
  the connector headless — see [[scheduled-tasks-no-ha-connector]].)

## Summer cooling control plan (valve-based) — supersedes old #3/#9 framing

OBJECTIVE: keep the villa in a summer temperature envelope efficiently (fewer/
longer compressor runs, quieter, mass-aware), driven by the REAL signals —
per-room EV FAN valves + the central Consenso BLOCCO — letting the KNX thermostats
do local bang-bang regulation.

- **Stage 1 — expose signals+lever in HA (KNX yaml).** 8× `binary_sensor` valve
  state (4/7/x) = real demand; 1× `switch` BLOCCO (2/2/213) = central lever. File:
  `knx/knx_fancoil_valves.yaml`; user pastes → reload KNX; then wire entity_ids
  into `villa_hvac` (`cool_valve` per zone, `CONSENSO_BLOCCO`).
- **Stage 2 — measure on the real signals. DONE 2026-06-27** (heatwave window,
  50.2h). Findings: NO compressor short-cycling (consenso = 1 long block/day,
  11–16h, 4 starts/50h); 5 rooms (padronale, gabriele, studio_v, sala_giochi,
  rack) hold their valve OPEN the whole block → gain-limited; only salotto+cucina
  bang-bang the VALVE (~6/h, 192/315 pulses <2min — water-valve chatter, not
  compressor); demand coincident (5–7 valves together, never 1–3); consenso ==
  OR(valves) 99.8%. ⇒ at PEAK coalescing has ~0 headroom (load reduction #6/#7 is
  the lever); in MILD weather demand fragments → sync+rest has headroom. #9 must be
  DUTY-ADAPTIVE, tuned on post-deploy mild-weather data (no mild history yet).
- **Stage 3 — control law (designed; in `MASTER_PLAN.md` + the HTML).** Per-room =
  setpoint/preset (#2, done) + **living-room steady governor #3 v3** (manual,
  continuous nonzero %, v0.64.0 local). Central =
  **run-planner** (compute window start+duration from house+weather) + **room sync**
  (preset alignment) + **BLOCCO** force-off (envelope-rest/peak/night), comfort
  override + anti-short-cycle. Load = pre-cool (#7) + shading (#6).
- **Stage 4 — implement** in the integration: consume valve binary_sensors as
  demand; coalescing/duty controller actuating BLOCCO; envelope+pre-cool. Opt-in,
  guardrailed, tested, versioned.
- **Stage 5 — validate live + tune.**

## Architecture

- `const.py` — DOMAIN, PLATFORMS, call signals, `FANCOILS`, the verified `ZONES`
  map (zone → climate/fancoils/floor/EP device/emitter), `FAN_STAGES`.
- `coordinator.py` — `DataUpdateCoordinator` (30 s): read-only (fan speeds,
  cooling zones, consenso, fused zone temps). The engine ticks off this.
- `supervisor/` — **pure** core PACKAGE (C2 split, v0.34.0; no HA imports),
  re-exported from `supervisor/__init__.py` so `from .supervisor import X` is
  unchanged. Submodules: `arbiter` (`reconcile` override re-assert + `merge_desired`
  + lever keys) · `control_law` (band/fan, `compose_center`, duty, coalesce, PV
  pre-cool) · `thermal` (F2 RLS + blend) · `model` (`HouseState`/`ZoneSnapshot`/
  `CoverInfo` + leader helpers) · `planner` (run-plan, forward sim, precool, solar
  curve, plan view — **home for the F4c unified planner**) · `returnhome` (#8 core).
  Unit-tested in isolation.
- `engine.py` — `SupervisorEngine`: builds `HouseState` each tick/`request_run`,
  runs the policy stack, applies the merged result via `reconcile` one lever at a
  time (preset/temperature/fan/BLOCCO). Gated by `switch.supervisor`; `async_fail_safe`
  releases BLOCCO on unload.
- `policies.py` — pure preset policies (`disabled_zones` #10 > `window_pause` #4 >
  `house_mode` #2a), priority-merged. `PRESET_POLICIES` registered in `__init__`.
- `controller.py`/`window.py`/`switch.py`/`away.py` — **triggers**: they update
  state (paused set, #10 flag, mode) and call `engine.request_run()`; the engine is
  the single writer. `night.py` #2b is now **`NightSilenceController`, a merge
  controller** (C1, v0.33.0) emitting `{switch:manuale, fan:pct}` opinions through
  the arbiter — no more direct writes; `active` is derived from Notte+setback+wake
  latch (`state.night_active`), so a reboot-in-Notte re-silences via the controller.
  **Free-air (v0.50.0)**: `switch.free_air` (manual windows-open) unions the cooled
  fancoil zones into the `paused` set in `build_house_state` — reuses the #4 pause
  stack (band yields, BP preset, #2a skips, fail-safe releases). BACKLOG: evolves
  into per-room "Open windows" attached to to-be-installed window contacts (see #4
  roadmap note + NEXT_SESSION).
- `vmc.py` — **`VmcController` (#5, v0.51.0)**: night free-cooling boost of the two
  VMC units (`VMC_GROUPS`: ground=`switch.10_5_150_27_boost`, living=`switch.vmc_boost`).
  EDGE-TRIGGERED off the coordinator tick, deliberately OUTSIDE the reconcile arbiter
  (writes only on its own decision flip, never re-asserts a manual boost). Pure
  `vmc_boost_decision` (summer + outdoor < cap + outdoor ≤ indoor−margin, hysteresis).
  Opt-in `switch.vmc_auto` + master; releases on disable/unload. **Night-quiet gate
  (v0.52.0):** a `night_quiet` unit (VMC 2, serves the master suite) is hard-vetoed
  during Notte WHILE the house is occupied (reuses #7 `aggregate_presence`); an empty
  house flushes freely at night; VMC 1 (ground floor) is never gated.
  **Duration guards (v0.70.0)** — measured on the living unit 3-10/9: 21% duty, 19
  starts, single automatic stints of 6-11 h, plus 1-16 min cycles on a 23.9/24.2
  outdoor wobble. Two fixes: (a) `VMC_BOOST_OUTDOOR_HYSTERESIS` (0.5) raises the
  keep-on cap so the outdoor threshold is no longer a hard edge (start still needs
  outdoor < cap); (b) pure `vmc_boost_step` + `VmcBoostState` per unit =
  `VMC_BOOST_MAX_ON` (4 h) continuous cap → owed `VMC_BOOST_COOLDOWN` (1 h) rest →
  re-arm, and `VMC_BOOST_MIN_ON` (15 min) anti-flap hold. The night-quiet veto and
  disable/unload bypass MIN_ON (never a loud fan over sleepers) but do NOT clear an
  owed rest. `on_now` is what WE commanded, so a manual boost is neither timed nor
  cut short. State is in-memory like the #9 duty stint → a restart/reload re-arms
  the cap; the 03:00 backup blip is enough to do that. Cap fire/re-arm log at INFO.
  **Year-round speed + humidity (v0.86.0, `STORY_VMC.md`)** — both units now on
  Salda Smarty (`fan.*` 33/66/100, own outdoor/supply/extract temps, filter
  timestamp, alarm). Pure core `supervisor/ventilation.py` (absolute humidity).
  VMC 1 (ground, earth-sheltered rooms) DRIES: room ≥ RH ceiling + outside AH
  ≥1 g/m³ drier → 66 % (100 % ≥75 %, capped 66 by a cantina below the wine
  floor); summer flush VETOED when the outside air is wetter. VMC 2: the
  occupied-Notte veto now flushes at 66 % instead of nothing. Winter: a boost we
  didn't command is cut after 60 min. Speed is raised only, snapshot→restore,
  hand change/OFF conceded, ownership persisted (`villa_hvac_vmc`) so a restart
  can't orphan it; HA stop releases too. Sensors `… stato`/`… recupero calore`/
  air temps (MEASUREMENT). `switch.vmc_alerts` (default ON, master-independent):
  filter/alarm/offline/OFF/damp-room pages. GOTCHA: VMC 1's "outdoor" probe is
  NOT outdoor air (17 °C at 03:00 vs 5 °C) — always decide on gw3000a.
- **Wine cellar (v0.87.0, `STORY_CELLAR.md`)** — `SplitGroupController._cellar`
  owns the cantina head + the circulation fan (`power:` lever, plain on/off,
  `CELLAR_FAN`). VERIFIED live 2026-10-27: with the fan OFF the EP sits in a warm
  stagnant pocket (23.5 °C/42 %) vs the real 19.5 °C/50 % with it ON — so only a
  reading after `CELLAR_MIX_MIN` (8 min) of fan counts (pure `supervisor/cellar.py`,
  held 90 min; VMC 1 uses it too). Fan 20 min/h + always while drying. Season
  windows: setpoint 18 both (unit floor; winter only trims), dry >70 % until 67,
  relax +1.5/+1.0 below 55 % (never above t_high). Nothing heats. v0.88.0: setpoints
  19 both (+1, energy), knobs = `number.cantina_*` (`cellar_settings`), and a GARAGE
  `heat` call (owner working there) switches the wine head + palestra OFF so the
  shared outdoor unit can heat (`cede_al_garage`). Sensors
  `sensor.cantina_vini_*`, `switch.cellar_alerts` (default ON). Deploy gate: retire
  the legacy `circolazione_aria_cantina_vini` / `master_circolazione_aria_cantina`
  / `solo_ventilatore_cantina` automations. v0.91.0: the sample is the MEAN of a
  fan run (the reading swings ±1.5 °C within one run), and above t_high the
  dry-air relax is dropped and the head is pushed 1 °C under the setpoint (≥18;
  its own probe reads ~2 °C low) — reason `troppo_calda`. v0.99.0:
  `switch.cellar_split` "Condizionatore cantina" (default ON, restored): OFF keeps
  the wine head `off` (after min-on) while `split_ac` still runs palestra/garage —
  fan, sampling, view (`head_excluded`, reason `esclusa`) and alerts unchanged;
  the fail-safe does NOT restart an excluded head (snapshot
  `split.cellar_head_excluded`, the switch is gone on unload). Owner: alert only,
  no automatic re-enable.
- **Laundry drying (v0.97.0, `STORY_LAUNDRY.md`)** — `LaundryController`
  (`laundry.py`, pure `supervisor/laundry.py`), edge-triggered, outside the
  arbiter, owns `cover.vasistas_lavanderia`: short PURGES while hung laundry
  raises the room (RH ≥ 55 %, outside ≥ 1 g/m³ drier by absolute humidity, no
  rain, room ≥ 17 °C; cold < 15 °C: 5–15 min open, 20 min rest), ends at RH ≤ 50.
  The #4 window pause SKIPS our purges (`owns_purge`: radiant stays on — the
  25/11 incident was a legacy automation that dropped its close + BP all night).
  A hand opening is closed after 60 min when cold (8 h mild) + page. Default ON
  `switch.laundry_drying`; OFF / HA stop / unload close only OUR purge. Store
  `villa_hvac_laundry`. `sensor.lavanderia_asciugatura`. Deploy gate: disable
  `automation.vasistas_lavanderia_a_c_3` + `close_laundry_vasistas_if_open_too_long`.
- **Palestra damp (v0.90.0, `STORY_GYM_DAMP.md`)** — `GymDampController` (before
  `SplitGroupController`) drives the bagno-palestra dehumidifier plug
  (`switch.shellyplugsg3_9070694d542c`, Shelly-native ONLY — the same plug is also
  in Matter/Apple Home) on `max(sensor.umidita_palestra, sensor.umidita_bagno_palestra)`
  62/55 %, year-round; summer = palestra split `dry` first (read by the split
  controller, the head's single writer), dehumidifier after 120 min / when the split
  yields. v0.92.0: outside summer the split `dry` ALSO joins on a door-dependent
  threshold (`binary_sensor.up_sense_contact` closed 62 % / open 68 %, −4 %
  release, room ≥18 °C, yields to garage heat).
  v0.93.0: the palestra RH is the MEAN of its KNX thermostat and the UP Sense
  on the door (the two swap sides by ~10 points; the KNX one went stale-low
  6/11); `rh_ctrl = max(that mean, bagno KNX)`.
  NEVER control on EP1 3febdc RH (reads 15–25 points low). Opt-in
  `switch.gym_damp`; plug restored to its found state on hand-back. VMC untouched.
- **Band center composition** (F4c Phase 1, v0.33.0): the fancoil band `center` is
  composed by the pure `compose_center` (supervisor.py) — base mode center + AT MOST
  ONE feature (PV bank/coast XOR #9 pre-cool), bounded by a first-class
  **comfort FLOOR** (`OPT_COMFORT_FLOOR`, default house_setpoint−2) symmetric to the
  `duty_comfort_max` ceiling. Named ladder = `COMPOSITION_ORDER` (policies.py);
  per-leader composition on `sensor.hvac_plan.center_compositions` (read-only, incl.
  deploy-dark). The drop-in point the unified planner (Phase 6) replaces.
- `supervisor_config.py` — `SupervisorConfig.from_options()` (C3, v0.35.0): every
  option coerced+clamped ONCE/cycle into a frozen snapshot on `HouseState.config`
  (the clean config half the planner reads). Lives at the villa_hvac level (imports
  const) so the pure `supervisor/` package stays HA-import-free.
- `__init__.py` — wires coordinator + engine (policies=PRESET_POLICIES) + the
  legacy controllers; `async_unload_entry`.
- `sensor.py` — diagnostics: **`Heating call runtime` + `Heating call starts`
  (v0.98.0: consenso_caldo run-hours/starts, total_increasing/restored — the
  binary_sensor has no long-term stats, so heating history only starts here)**,
  `Cooling demand zones`, **`Cooling compressor runtime`
  (#6 KPI, v0.48.0: consenso_freddo run-hours, total_increasing/restored — the #9
  efficiency baseline)**, `hvac_plan` (#11, incl. **`feature_graph`** P4/v0.47.0:
  per-optimizer {enabled, active, inert_reason} — "why did a feature do nothing"),
  per-zone temp/model, `Energy bias`, and `hvac_levers` (B2: per-lever reconcile
  decision log — state = # levers conceded to manual). `config_flow.py` — single-instance.
- **System review 2026-09-30 → v0.71–v0.75** (evidence: live model sensors + the
  Aug–Sep hourly statistics; the recorder only keeps ~7 days raw):
  - `supervisor/telemetry.py` (v0.71.0): per fancoil unit (`UNIT_FANS`, same
    physical swap as `COOL_VALVES`) rolling 60-min **valve duty** + **strokes** +
    **delivered fan** (MEASUREMENT sensors → long-term stats) + restored
    `Cooling compressor starts`. `Cooling demand zones` now counts OPEN VALVES.
  - `supervisor/fan_actuator.py` (v0.72.0): `resolve_fan_units` runs ONCE between
    `merge_desired_owned` (priority merge + provenance) and the reconcile —
    I1 re-arm any fan WE switched off once nobody holds it and the unit goes AUTO
    (deferred while paused/free-cool; leaves `_fans_turned_off` only on a
    CONFIRMED live ON read), I2 write order (manuale on → % → manuale off),
    I3 `engine.fan_owners`. A human wall-press OFF is NOT re-armed (only the
    temperature-gated watchdog may revive that).
  - Model validity (v0.73.0): the live fits were confident but wrong (salotto
    a/b/c all pinned on the old clamps). Tighter clamps + `model_validity`
    (plausibility, saturation, out-of-sample skill on a-priori innovations,
    `DEAD_FANCOILS` ⇒ no k); invalid parts fall back to the priors and are never
    planner-eligible; paused/free-cool windows not learned; k also from AUTO
    windows. `supervisor/house_model.py`: run-hours/day ~ β0+β1·CDH+β2·solar over
    occupied summer days, recovery days (first present day after Via/Vacanza)
    reported as excess → `sensor.cooling_runtime_model` (own Store, NOT in the
    SHA-pinned fail-safe).
  - `supervisor/mass.py` (v0.74.0, both opt-in, default OFF):
    `switch.mass_maintenance` caps the summer Via offset at `mass_via_offset`
    (+2) below `duty_peak_outdoor` (full offset at the peak, 1 °C hysteresis);
    `switch.demand_shedding` = `DemandShedController` (after every lever owner):
    lifts the setpoint of ≤`shed_max_callers` in-comfort rooms that alone hold the
    PdC on (compressor AND the room's valve ≥20 min), releases at comfort_max /
    another caller (after 10 min) / 90 min; 30 min re-arm.
  - `supervisor/explain.py` (v0.75.0): `sensor.<room>_stato_hvac` per cooled
    leader — who drives it (owner state), live vs target, valve/fan, model
    validity, Italian `explanation`.

Control WRITES through the engine's arbiter (idempotent, manual-override-robust),
never by fighting KNX. **Strict deploy-dark (v0.9.0):** nothing actuates until
`switch.supervisor` is on — on deploy, flip it to light up the migrated #2/#4/#10
at once. The new optimization layer (#5/#6/#9/#7) lands on this same engine.

## Roadmap (incremental, small testable PRs)

1. [x] 0.1 Phase 0 — read-only KPI sensor
2. [x] #10 Long-term zone disable — `switch` per **fancoil** zone;
       off → force `building_protection`, keep frost protection (radiant/split-AC
       zones excluded: lever unverified there)
3. [x] #1 Fused zone temperature — `sensor` per zone, **thermostat-primary**:
       `sensor.clima_*` twin → climate `current_temperature` fallback, 30-min
       staleness. EP NOT used for absolute temp (measured ~5 °C, time-correlated
       bias — see `EP_TEMP_OFFSETS`); reserved for occupancy (#2). TODO: circle
       back to EP-primary with time-varying offset.
4. [~] #2 Occupancy / night setback. Integration owns a house-mode `select`
       (Casa/Via/Vacanza since v0.96.0 — was Casa/Via/Notte/Vacanza) → KNX
       presets comfort/standby/building_protection (validated map; replaces legacy
       `automation.clima_applica_modalita_casa`).
       - [x] **v0.96.0 NIGHT BAND (STORY_NIGHT_SCHEDULE.md) — "Notte" is NO
         LONGER a house mode.** The night is (a) a clock band in Casa and (b)
         the HA helper `input_boolean.notte` ("we are sleeping": Buonanotte ON,
         Sveglia / Via / 12:00 OFF; unavailable = OFF). (a) `switch.fascia_notturna`
         (default OFF) + `time.fascia_notturna_inizio/fine` (21:30→07:00) and a
         summer pair `_estate` (23:30→07:00, STORY "Aperto"): every controllable
         room gets `ZoneSnapshot.night_trim` = the season night offset (the old
         `winter_notte_offset` −1 / `summer_notte_offset` +3, keys unchanged),
         summed wherever the MODE target is built (`house_setpoint + mode_offset
         + setpoint_offset + night_trim`: #2a, precool, band center, resolve_center,
         rack/P1, #2b base, mass) — NOT into the comfort target the W1/W2/W4
         advisors aim at (W4 stays inert in Casa). With an HA alarm
         (`input_boolean.wakeup_active` + `input_datetime.wake_up_time`) each room
         leaves the band `lead` before the wake: winter = W1 recovery from
         target−|offset|, clamped [0, `preheat_max_lead_hours` 3 h], cap when
         conf < 0.5 or unreachable; summer = fixed 30 min. The alarm only ENDS the
         band earlier, never stretches it; an alarm > 14 h after the start is
         ignored; a room whose pre-heat started stays out (latch). Pure core
         `supervisor/night_band.py` (UTC arithmetic, DST-safe), HA wiring
         `nightband.py` (in `build_house_state`), `sensor.fascia_notturna`
         (spenta/inattiva/attiva/preriscaldo + per-room lead/end). Edges are a
         desired-value change → arbiter fresh write + v0.94.0 time gate (no
         phantom override). (b) #2b `night_active` = summer ∧ helper ∧ Auto
         setback ∧ not woken; wake latch resets on helper OFF; auto-wake = HA
         alarm if set, else `auto_wake_time`. VMC night-quiet = helper ON. A
         restored "Notte" select comes back as Casa; #2c/alarm escalate from Casa
         only. Options: wake/sleep entities, `preheat_max_lead_hours`. Also pushes set_temperature =
       `number.villa_hvac_house_setpoint` (dashboard slider) + a SEASON-AWARE
       offset so the integration, not ETS, owns setpoints. Offsets editable in the
       options flow; season auto-detected from the reference thermostat's
       cool/heat state (or forced via the `season` option). setpoint = base +
       offset, so summer (cooling) offsets are POSITIVE and winter (heating)
       NEGATIVE. Defaults: summer Via +5 / Notte +3, winter Via -2 / Notte -4
       (Casa +0, Vacanza none).
       - [x] per-room comfort override (v0.49.0): per-zone `number.*_offset`
         (`SETPOINT_OFFSET_*`, ±3 °C) stacks on the house base center, applied at
         resolve_center / house_mode #2a / precool. GATE: not yet folded into
         plan_center_schedule (unified-planner base) — add before enabling
         `switch.unified_planner`.
       Global `Auto setback` switch (default ON); respects #10 (skips disabled
       zones) and #4 (skips window-paused zones).
       - [x] #2a house-mode → preset driver
       - [x] #2b camere silenziose: 2 bedrooms ONLY (Padronale, Gabriele — Ospiti
             is now Studio V office, legacy). Lever = `switch.fancoil_*_manuale`
             + fan off + heat-guard hysteresis; threshold + auto-wake in options
             flow (defaults 26 °C / 08:00). See `night.py`.
             CHILLED WATER (v0.54.0, closed the 2026-07-10 owner backlog): the
             manuale switch holds only the FAN — the EV valve follows the
             thermostat setpoint, so the legacy guard circulated warm air with
             the valve CLOSED in the threshold→Notte-setpoint band (26–27;
             padronale's whole first live night). Guard-active now ALSO emits a
             `temperature:` opinion at threshold−`NIGHT_GUARD_SETPOINT_DROP`
             (0.5), SUMMER only, bounded ≤ the #2a mode target which must be
             COMPUTABLE (never raise — a raw fallback could lift a trim-cooled
             room), skipped on #10-disabled/#4-paused zones AND while
             free-cooling coasts (guard stays fan-only under BP; the free-cool ×
             guard escalation question belongs to the outside-air merge design).
             Controllers merge before pure policies → outranks house_mode on
             that lever. Release: guard below-hysteresis / auto-wake / Notte
             exit (#2a re-asserts in the same merge) + `async_fail_safe`
             restores the base RECORDED AT NUDGE TIME via
             `night.failsafe_setpoints()` — snapshot, NOT live reads: on the
             unload path the select/number entities are torn down before the
             fail-safe runs (adversarial-review MAJOR). Fail-safe SHA pin
             updated per that test's own protocol.
             DEAD-FAN-AT-WAKE (v0.56.0, closed the 2026-07-12 incident): every
             #2b hand-back restored the `manuale` switch but NOT the fan's own
             ON/OFF object, and KNX AUTO does NOT restart an OFF fan (new
             verified fact above) — so a mild night (guard never fired) or a
             window-paused bedroom left the fan DEAD at 08:00 wake, valve
             interlocked shut, INVISIBLY (padronale dead 09:31→16:04,
             hvac_levers=0). Fix: `_release` now emits a one-shot fan turn-on
             (`NIGHT_GUARD_FAN_PCT`; AUTO re-drives the % once alive) for a
             bedroom the silence left OFF, SKIPPING #4-paused / free-cooling
             zones (BP holds them; the watchdog covers them once the pause/coast
             ends). A guard actively cooling at hand-back already has a live fan
             → no turn-on (guard-fired release byte-identical). Belt-and-braces:
             `async_fail_safe` re-arms any fan the supervisor switched off
             (tracked in-memory) + an engine self-heal watchdog (see Guardrails).
       - [x] #2c away auto-escalation (presenza_adulti not_home 18h → Via;
             home → Casa from ANY Via — manual or auto (restore_target checks
             mode==Via only, no origin tracking); Notte/Vacanza never touched.
             BOTH paths gated on `switch.auto_setback` — found OFF 2026-07-08
             (second silent breaker besides the missing presence group, see
             below). Delay in options. See `away.py`.
             GOTCHA (2026-07-08): `group.presenza_adulti` was a volatile
             group.set group — it vanished on HA restart, silently killing #2c.
             FIXED (v0.46.0): away.py now watches the adult person entities
             DIRECTLY (`PRESENCE_PERSONS` in const.py = person.mattia_pontacolone
             + person.ehi) via pure `aggregate_presence`; survives restarts. The
             boot-recreate automation.sistema_ricrea_group_presenza_adulti_all_avvio
             can be retired.
       - [x] #2c-bis Via from the burglar alarm (v0.95.0, STORY_VIA_ANTIFURTO.md):
             `AlarmAwayController` (away.py) — episode = mirror
             `input_select.antifurto_ajax_ultimo_stato` == `Inserito` (NOT the
             Ajax alarm_control_panel: `unknown` after every restart). ONE Via per
             episode after the season delay (`current_season`: summer 30 min /
             winter 8 h, `number.via_da_antifurto_ritardo_*`) with presence
             not_home + Casa/Notte + `switch.via_da_antifurto` (default OFF) +
             Auto setback. A mode change by others before the fire cancels it
             (own writes recognised by Context id); no re-assert after the fire.
             NEVER restore on `Disinserito` (Ajax disarms on a schedule for the
             cleaner) — return stays #2c presence. `armed_since` persisted (Store
             `villa_hvac_alarm_away`), point-in-time timer + 5-min recheck.
             `sensor.via_da_antifurto` = status + `reason`. The 18 h tracker
             escalation stays as the safety net. Automatic Via in 22:00–07:30 →
             "Quando torni?" deferred to 07:30 (`return_quiet_start/end`).
       (Cleanup TODO: delete the now-replaced HA automations/scripts —
       clima_applica_modalita_casa, clima_backup_via_quando_esco,
       clima_rientro_in_casa, clima_risincronizza, notte_guardia_caldo_camera_*,
       notte_sveglia_automatica_camere, buonanotte/sveglia scripts. Then add a
       startup re-sync so a restart in Notte re-enters camere silenziose.)
5. [~] #4 Window pause — mechanism done (`window.py`): open window → zone cooling
       paused (building_protection) after debounce; close → restore current house
       mode; stays paused across mode changes (apply_house_mode skips paused
       zones). Wired: the 3 `cover.vasistas_*` → their radiant zones
       (vasistas_gabriele is in **bagno_gabriele** NOT gabriroom; bagno_sala_giochi
       → bagno_giochi; vasistas_lavanderia → lavanderia) **+ v0.55.0 the 6 Shelly
       BLU window CONTACTS** (owner-installed 2026-07-11; STORY_WINDOWS.md):
       main_bedroom, gabriroom, studio_v (`binary_sensor.aaa_window` = device
       "Finestra V"), office, ingresso (radiant — winter value), and **Porta
       Cucina → the `living_room` LEADER** (kitchen has no thermostat; open
       space = one air volume, so the pause takes Salotto+Cucina together).
       BTHome contacts: `on`=open, `unavailable` ignored (dead battery never
       pauses/un-pauses). The old known edge is CLOSED: the #2b guard now emits
       fan 0 for a paused bedroom (no more warm air into an open window).
       v0.55.0 also added (owner rules 2+3, same story):
       - **Windows→free-cool inference**: opt-in `switch.windows_free_cooling`
         (default OFF) + ≥ `OPT_WINDOWS_FREE_COOL_COUNT` (3) contacts open +
         summer + outdoor ≤ leaders' mean fused temp − `OPT_WINDOWS_FREE_COOL_
         MARGIN` (1.0) → `state.windows_free_cool`, ORed into `_is_free_cooling`
         so the WHOLE #5 coast stack follows (policies `_free_cooling` now
         delegates to the one model predicate — the duplicate is gone).
         Feature-graph row + `windows_open` on sensor.hvac_plan.
       - **Long-open alert**: a contact open ≥ `OPT_WINDOW_ALERT_MINUTES` (30,
         0=off) pages Mattia (`notify.mobile_app_matphone16`) + Ehi
         (`notify.mobile_app_pixel_10`; override via `OPT_WINDOW_ALERT_TARGETS`)
         once per opening episode, in Italian, tagged per zone; suppressed while
         deliberately airing (free_air on, or windows_free_cool armed + count
         met). Vasistas never page. Year-round.
       Still open on #4: sensor-less cooled rooms (salotto own windows, sala
       giochi, rack) keep the global `free_air` switch as the manual fallback;
       per-room manual "Open windows" switches + the full outside-air merge
       (free-cooling × windows × VMC) stay backlog — rule 2 is the merge's
       first concrete piece. `binary_sensor.up_sense_contact` still unmapped;
       `binary_sensor.cantina_impianti_porta_cantina_window` deliberately NOT
       wired (plant-room door).
   NOTE — build is now organized as a **Supervisor / single-organism** refactor
   (one arbiter, priority policy stack, idempotent writes) then features as
   policies. Canonical plan: `../hvac-implementation-plan.html`; build checklist:
   `MASTER_PLAN.md`. Phases: 0 (test-pin) → A (supervisor) → B #5 → C #6 → D #9+#3
   → E #7 → F #8 → G deploy. All land as code+tests (not deployed yet).
6. [~] #9 PdC central control → **duty-cycle via Consenso BLOCCO**, syncing the
       villa (all rooms run, then all rest together). Stage 1+2 DONE.
       DONE (v0.12.0): `DutyController` + pure `duty_decision` — cap the
       continuous cooling stint at `OPT_DUTY_MAX_STINT` (consenso_freddo on-time),
       then force BLOCCO block for `OPT_DUTY_COOLOFF`, then release; a zone above
       `OPT_DUTY_COMFORT_MAX` aborts/prevents the cooloff (comfort wins). Opt-in
       via `switch.duty_cycle` (on top of the master). DUTY-ADAPTIVE (v0.13.0):
       at/above `OPT_DUTY_PEAK_OUTDOOR` (30) `duty_decision` releases — don't
       coalesce at peak, let the PdC run + lean on #6/#7. BLOCCO polarity VERIFIED
       live 2026-06-30 (`on`=block, `off`=allow). FORECAST PLANNER (v0.14.0,
       v0.14.1): engine re-fetches the hourly forecast every 30 min
       (`weather.forecast_home`, option override) and `plan_run` builds a plan
       over a LONG `OPT_PRECOOL_LOOKAHEAD_HOURS` (default 12 — thermal mass needs
       a long lookahead). `precool` when a peak ≥ `OPT_DUTY_PEAK_OUTDOOR` is ahead
       AND now is ≥ `OPT_PRECOOL_MARGIN` cooler than it (bank coolth in the cool
       hours, taper as the peak nears → peak-skip). Pre-cool then (a) suppresses
       the duty cooloff and (b) `precool_policy` nudges fancoil setpoints
       `OPT_PRECOOL_OFFSET` colder. Also covers #7's summer pre-cool path.
7. [x] #3 — was two-phase pacing (v0.13.0), **REWRITTEN as comfort-band control
       + capacity-matched fan (#3 v2, F1, v0.17.0)** after the live data showed the
       old pacing rode the valve bang-bang (gated on `z.demand` → released to AUTO
       100% on every valve close) and never touched the kitchen.
       ROOT CAUSE: the KNX thermostat's internal hysteresis is too narrow (~±0.3 °C)
       → valve chatters ~every 2 min near setpoint. FIX = impose our OWN wide
       hysteresis by slamming the setpoint: `FanBandController` + pure `band_step`.
       Per cooling fancoil **leader** zone (it drives all its `fancoils` at one
       speed — living_room owns Salotto+Cucina): RUN drives setpoint to `center−A`
       (valve forced open) + fan at a **capacity-matched** level; REST drives it to
       `center+A` (valve closed) + fan to `fan_min`; flips at `center±B/2`. Long
       uniform cycles, no chatter; fan quiet where load is low. `center` =
       house_setpoint+mode_offset (− precool_offset when #9 says so). Fan % =
       `capacity_fan((G+pulldown)/k)` quantized to 10 levels; `G=cooling_load(a·(T_out−T)
       +b·S+c)` with PRIOR `COOL_*` constants (F2 learns them per room). Pure:
       `band_step`, `cooling_load`, `capacity_fan`, `fan_level`. Engine merges
       **controllers BEFORE pure policies** so the band setpoint beats house_mode
       on its zones (it yields on disabled/paused/free-cool, which the preset
       policies still own). Skips bedrooms while camere silenziose owns them (no
       emit, no fight); releases manuale on disable/season-flip + in `async_fail_safe`
       (fans→AUTO). Settable: `OPT_BAND_WIDTH` (B, 1.5), `OPT_BAND_SLAM` (A, B/2),
       `OPT_FAN_MIN` (global) + per-zone `number.*_fan_min` override (0=off in REST).
       Opt-in `switch.fan_pacing`.
       F2 (online self-refining model) — design+adversarially-reviewed via a
       workflow → 8 small releases v0.18–v0.25 (spec in this session). Model
       `dT/dt = a(T_out−T)+b·S+c − k·u_eff`. F2a DONE (v0.18.0): pure RLS estimator
       (`supervisor.py`: ThermalParams/ParamBounds, `rls_passive_update`,
       `rls_capacity_update`, `estimate_rate` over ≥15min vs 0.1°C/30s noise,
       `blend_params` prior→learned by confidence) + `ThermalEstimator` OBSERVER
       (`policies.py`, ticked by the engine EVERY cycle incl. deploy-dark, returns
       nothing/never actuates; learns {a,b,c} on w=False windows; k decoupled for
       F2b) + `RoomModelStore` (HA Store, best-effort, persist AFTER lever release
       in fail-safe) + `ZoneSnapshot.model_*` (blended, fed to control only in F2b)
       + diagnostic `sensor.hvac_model_<zone>` (G + a,b,c,k + confidence). Opt-in
       `OPT_MODEL_ENABLED` (default on; observer is read-only).
       F2b DONE (v0.19.0): capacity k learned on w=True + HELD-steady-fan windows
       (manuale on + known %, `MODEL_CAP_FAN_STABILITY` spread cap; never AUTO/
       transient) via `rls_capacity_update`; the BLENDED model_* now FEEDS the fan
       sizing (`FanBandController` uses z.model_{a,b,c,k} else COOL_* prior);
       `capacity_fan` gained level hysteresis (`FAN_LEVEL_HYSTERESIS`) to stop fan
       hunting; ZoneSnapshot gained `fan_pct`/`manuale_on`. Until k converges the
       blend returns the prior → fan sizing == F1.
       F3a DONE (v0.20.0): pure house_load_index + select_regime -> regime
       (peak/medium/low) on sensor.hvac_plan (g_house/k_house/load_ratio), read-only
       / deploy-dark; ratio trusted only for converged-k zones, PEAK keys off
       at_peak on priors. No actuation yet (F3c).
       F3b DONE (v0.21.0): pure simulate_room/schedule_precool/build_room_plans
       (reuse band_step/cooling_load/capacity_fan; Euler sub-step guard; fixed-start
       depth grid-scan precool; shared peak_window) -> sensor.hvac_plan.room_plans
       (downsampled, recorder-excluded), PLAN-ONLY.
       F4a DONE (v0.22.0): clear_sky_solar + solar_forecast_curve (sun elevation ×
       clear-sky × forecast cloud, W/m² matching gw3000a) -> replaces the flat-solar
       prior in build_room_plans; opt-in OPT_SOLAR_FORECAST until validated; plan
       solar_model marker.
       F4a-v2 DONE (v0.26.0): the regional weather cloud is UNRELIABLE here
       (validated 2026-07-01: Met.no `weather.forecast_home` said "rainy" at
       gw3000a 1044 W/m²; Forecast.Solar `sensor.power_production_now` tracks the
       daily shape but mis-scales day-to-day). Fix = NOWCAST-ANCHOR: pure
       `solar_curve_v2`/`solar_nowcast_bias` pin the clear-sky×cloud curve to the
       LIVE gw3000a at step 0 and propagate that bias (clamp [0.4,2.5]) forward, so
       CLEAR_SKY_GHI cancels and the curve self-calibrates — the forecast only needs
       the relative SHAPE. gw3000a is the anchor; Forecast.Solar (×FORECASTSOLAR_
       GHI_FACTOR 0.18) is the fallback anchor when the pyranometer is missing.
       Cloud shape still from the OPT_WEATHER_ENTITY forecast (point it at OWM once
       added — better than Met.no). plan `solar_model` marker gains `nowcast`. Still
       opt-in OPT_SOLAR_FORECAST + plan-only (band uses live gw3000a). See
       [[solar-forecast-regional-mismatch]].
       F4b DONE (v0.23.0): per-room/per-fascia comfort windows -> ZoneSnapshot
       comfort_relax raises the band center OUTSIDE the window (capped at
       duty_comfort_max, never a BP slam, never suppresses a breach); bedrooms use
       the night window, day rooms the day window; opt-in OPT_COMFORT_ENABLED.
       F3c DONE (v0.24.0): RegimeCoordinator + pure coalesce_phase/run_rest_durations
       -> in MEDIUM, syncs all leaders RUN/REST together via an explicit
       phase_override into FanBandController (REST closes valves via setpoint, not
       BLOCCO -> fail-safe clean); REST only when ALL rooms cool (a fast room can't
       force-rest a slow one), comfort breach forces RUN, min compressor on/off 10/10
       guardrail; coordinator BLOCCO opinion merged before DutyController (yields ->
       duty survives). Opt-in OPT_REGIME_ENABLED (default off) AND duty AND fan_pacing.
       F4c UNIFIED PLANNER — Phases 0–6 DONE (v0.32.0–v0.38.0; spec
       `STORY_F4C_UNIFIED_PLANNER.md`). A reference-governor MPC: `plan_center_schedule`
       (`supervisor/planner.py`) jointly schedules a per-leader 12h band-center
       REFERENCE (`CenterSchedule`) composing schedule_precool/energy_precool/
       run_rest_durations/return_lead_time → `sensor.hvac_plan.center_schedule`. Phase 6
       (v0.38.0): `switch.unified_planner` (deploy-dark, default OFF) lets that reference
       DRIVE the band center for planner-ELIGIBLE rooms via the pure `planner_ref` gate
       (clamped into [comfort_floor, duty_comfort_max]; false-safes to the reactive
       compose_center ladder on switch-off / ineligible / stale / deep-setback). The
       schedule is a SLOW-moving CACHED reference (recomputed at the forecast cadence /
       on a mode change, read forward via `.at(zone, now)`), NOT recomputed every 30 s.
       The reactive band keeps the model-free comfort guarantee. Also shipped: comfort
       FLOOR (`OPT_COMFORT_FLOOR`) + `compose_center` (Phase 1), C1 NightSilenceController,
       C2 `supervisor/` package, C3 `SupervisorConfig`, D1 `planner_eligible` (hard rooms
       stay ADVISORY until k converges). **ENABLING `switch.unified_planner` is GATED** on
       mild-weather validation + per-room k-convergence (inert today: no eligible room).
       Phase 7 = validate live + retire the dual-path ladder. TRUE comfort-in-optimizer
       F4c (Phase 8) stays a NON-GOAL. 322 tests.
       Cross-cutting (from review): identifiability gating, hard-room trajectories
       ADVISORY until k learned (4-param model predicts ~0.6°C/h cooling at the
       verified ~0-net 34°C peak), controllers-first merge, recorder-excluded 12h
       trajectory.
8. [x] #5/#6 Outdoor shutoff + solar shading (Ecowitt `gw3000a_*` + sun + facade).
       #5 DONE (v0.10.0): `free_cool_policy` — summer + `gw3000a_outdoor_temperature`
       below `OPT_FREE_COOL_OUTDOOR` (default 22) → force fancoils to
       building_protection (priority disabled>window>free_cool>house_mode).
       v0.53.0: the ENABLE moved from an always-on options toggle to the opt-in
       `switch.free_cooling` (default OFF, restore; unique suffix `free_cool`) —
       owner wants explicit control of the auto-coast. BACKLOG (owner 2026-07-10):
       merge free-cooling with #3 free-air/windows-open into one "outside air"
       concept once live behavior shows how the two intertwine (see NEXT_SESSION).
       #6 DONE (v0.11.0): `shading_policy` shades a sun-facing cover when summer +
       sun above horizon + azimuth in the facade's band + `gw3000a_solar_radiation`
       > `OPT_SHADING_SOLAR` (200). Covers resolved at runtime (`shadeable_covers`:
       device label=orientation, area→floor, skip orphan/unassigned). Releases (no
       force-reopen) otherwise. Options knob.
       PER-ROOM SHADING (v0.16.0): instead of slamming covers fully shut, the
       policy drives each room's blind to a target HA **position** (0=down,
       100=open) via `cover.set_cover_position`. Per room (keyed by the cover's
       area_id): a `number.*_shade_position` override + a `switch.*_shade_block`
       manual override (blocked room = skipped, not reopened); both auto-created
       per shadeable room (`shadeable_zones`). Fallback = `OPT_SHADING_DEFAULT_
       POSITION` (50, gentle). PROPORTIONAL SHADING (v0.30.0, opt-in
       `OPT_SHADING_PROPORTIONAL`, default off): when on, the fallback becomes a
       solar-scaled depth (pure `proportional_shade_position`: open at the solar
       threshold → deepest = the default position at `SHADING_PROP_SOLAR_FULL`
       700 W/m², + a hot-outdoor boost); a per-room number still hard-overrides.
       Engine cover lever now does set_position (numeric)
       / close (legacy "closed"), reads `current_position`, uses a wider
       `SHADE_POSITION_TOLERANCE`. Verified live 2026-06-30: rooms = main_bedroom
       (grande west + piccola south), office (piccola_studio west), studio_v
       (south); all support set_position (supported_features 15/127).
       #6 cover map is RUNTIME (not hardcoded). Resolver per `cover.*`: zone =
       `entity.area_id` else `device.area_id`; orientation =
       `(entity.labels ∪ device.labels) ∩ {north,east,south,west}`; floor =
       `area.floor_id`; SKIP covers with unassigned/`da_trovare` area (orphan
       `cover.tapparella` → drop, don't crash). A zone may own multiple covers w/
       different orientations (main_bedroom: Grande Camera west + Piccola Camera
       south). Verified 2026-06-27: the 6 cooled-room covers are labeled south/west.
       AWAY vs VACATION (v0.69.0, 2026-09-05): **Vacanza** = full close (every
       unblocked shadeable cover → 0, unknown position included — 0 can never
       raise). **Via is NOT a full close**: it gets the ordinary Casa rule (band +
       irradiance + never-raise). Reason: Via is the short-absence mode; v0.41's
       Via full-close slammed 11 covers the instant Via was selected and, after
       each 'Apri Casa', re-closed them exactly 2 h later (arbiter
       `DEFAULT_OVERRIDE_BACKOFF`) — fought the owner live 5/9 08:16–10:18.
9. [ ] #7 Anticipatory (summer pre-cool live + winter radiant pre-heat) — caldo
       consenso mechanism TBD (behind a flag, verify in heating season)
   [x] **WINTER LIGHT (v0.76.0–v0.78.1, 2026-09-30)** — owner rule: heat ONLY
       through the KNX thermostat SETPOINT (never the radiant valves). Winter =
       preset `comfort` for Casa/Via/Notte (Vacanza keeps BP), temperature =
       `number.house_setpoint_winter` (own slider, default 21 — the summer one
       must never be written as a heating setpoint) + mode offset (Notte −1,
       Via −2) + `number.<zone>_offset` + `switch.<zone>_economy` (−3) on ALL 17
       thermostat zones, clamped [15, 25] (`_winter_house_mode`, policies.py).
       Summer-only now: free_air, #2b night_active, #8 return-precond, the F2
       estimator. Season blind fallback = last conclusive → calendar (was
       SUMMER). `switch.winter_sun` (`sungain.py`, default ON): winter +
       Via/Vacanza + sun on the facade → open those covers once/day, sunset
       restores only ours (even after a stop at home); edge-triggered, outside
       the arbiter. Last conclusive season persisted (`villa_hvac_season`). UNVERIFIED
       LIVE until the first heat flip: KNX `comfort`+temperature regulates the
       radiant as expected. Legacy `script.alza/abbassa_riscaldamento` to retire.
       **Fancoils OFF in winter (v0.79.0, owner rule 2026-10-07):** heating is the
       radiant floor ONLY. `WinterFancoilController` holds all 8 fancoil fans OFF
       via the dedicated `fan_power:` lever (the `fan:` % lever reads an ON-at-0 %
       fan as satisfied — every fan sat ON/0 in AUTO after the 7/10 changeover);
       one ON each on leaving winter. BACKLOG: winter rack cooling with the rack
       fan only (exception).
       **Winter brain (STORY_WINTER_BRAIN.md):** W1 v0.80.0 = radiant OBSERVER
       driven by the 15 radiant valve STATES (`HEAT_VALVES`, read-only — never
       commanded): per room a (loss), k_h (heating rate), lag → recovery minutes
       (`sensor.<room>_inverno`, `sensor.tempo_riscaldamento`). W2–W4 v0.81.0:
       `sensor.riduzione_consigliata` (how deep an away setback can go for the
       return ETA + pre-heat start); W3 = #8 in winter (Via at the advised depth,
       Casa from the LIVE optimum start — v0.89.0: key rooms' current temp +
       recovery + 30 min, ≤ max lead; hold past the ETA until presence, max
       `winter_return_max_hold_hours` 6; latch persisted `villa_hvac_return`); W4 PV heating
       (owner rooms → Casa target on a NET Condominio surplus, SoC ≥ 90 start /
       85 stay, opt-in `switch.pv_heat`, needs Auto setback). See STORY "As built".
10. [x] #8 Return-home pre-conditioning (v0.25.0) — was "weekend scenes",
        reframed with the owner: on entering **Via** an actionable notification
        asks *when you're back* (coarse: date + `mattino/pomeriggio/sera`); the
        house sits in **building_protection** (deep setback) until a computed
        pre-cond window, then ramps to comfort so it's ready by arrival (hold &
        wait for presence at the ETA). Implementation = **effective-mode override**
        (NOT new levers): `AwayReturnController.apply` replaces
        `state.house_mode`/`mode_offset` while Via+armed — `Vacanza` (BP, band
        yields to AUTO) while waiting, `Casa` (comfort ramp) inside the window —
        so the whole existing stack follows with zero lever conflict. Pure core in
        `supervisor.py` (`return_eta`/`return_lead_time`/`return_decision` with an
        anti-chatter **latch**); HA wiring in `returnhome.py` (controller +
        `ReturnHomeManager` notification/action). Entities:
        `switch.villa_hvac_return_precond` (opt-in, deploy-dark),
        `switch.villa_hvac_return_armed`, `date.villa_hvac_return_date`,
        `select.villa_hvac_return_daypart`, `sensor.villa_hvac_return_plan`.
        v0.91.0: `return_armed` switches itself off once the ETA has passed
        (at once if the house left Via, else after the 6 h max hold).
        Lead-time is ADVISORY until k converges (gain-limited rooms clamp to
        `OPT_RETURN_MAX_LEAD_HOURS`); fail-safe already covers it (override
        vanishes on unload → native Via). Spec: `STORY_8_RETURN_PRECOND.md`.
11. [x] #11 Plan visualization — DONE (v0.15.0): `sensor.hvac_plan` exposes the
        next-12h PLAN. State = the regime (`pre_cool`/`peak_run`/`duty_rest`/
        `cooling`/`free_cool`/`heating`/`idle`); attributes carry the forecast
        curve + peak (`forecast_peak`/`peak_eta_minutes`/`peak_at`), the duty
        run/rest windows (`stint_start`/`stint_elapsed_minutes`/`cooloff_until`/
        `rest_starts`), per-zone planned setpoints (`zones[].target`), and the
        shading covers (`covers_closing`) — so a dashboard timeline card can
        render the 12h intent. Pure `build_plan` (supervisor.py) + the
        `engine.plan_view` property. CRUCIAL: the plan is computed every cycle
        EVEN WHILE DEPLOY-DARK (engine `_tick`/`_cycle` runs the PURE policies
        read-only; only `_actuate` is master-gated), so the intent is visible
        before actuation lights up. Builds on #9's RunPlan/DutyState/precool. The
        engine now takes pure `policies` + stateful `controllers` separately so
        building the plan never advances the duty/pacing timers.

## Guardrails / domain rules

- **Manual override wins — but detect it ROBUSTLY**: never declare "manual" on a
  single `current != last-written` read. KNX drops telegrams (the salotto write
  loss) and lags attributes (AUTO fan % bounces in sub-second triplets), which look
  identical to a hand change. After writing X, expect X within tolerance (ε on
  setpoint; ignore `unavailable`/`unknown`); if divergent, RE-ASSERT for N cycles
  before concluding; only divergence that survives re-assert → back off. This is
  the #1 robustness risk for a 30 s idempotent writer on this bus.
- **Fail-safe state (define + enforce)**: on unload/crash → release BLOCCO, fans
  AUTO, thermostats local KNX, no lingering building_protection. `async_unload_entry`
  MUST release BLOCCO + hand zones back. Watchdog fails open. Startup re-syncs to the
  safe baseline first. NEVER leave the villa globally blocked without the supervisor alive.
  IMPLEMENTED: `async_fail_safe` releases BLOCCO (unconditional) + fancoil manuale +
  **restores per-zone presets** (B1, v0.31.0: any lingering `building_protection` →
  `auto`, skipping #10-disabled + window-paused). An **epoch counter** invalidates any
  cycle queued behind an in-flight hand-back so it can't re-block/re-slam afterwards
  (esp. the master-OFF path, where nothing else would clear a re-asserted block).
  **"fans → AUTO" must mean a LIVE fan (v0.56.0):** since KNX AUTO won't restart an
  OFF fan, releasing `manuale` alone can strand a zone — so the fail-safe ALSO
  re-arms any fan the supervisor switched off (tracked in `_fans_turned_off`,
  populated in `_dispatch_write`; in-memory, live reads gone on unload). And a
  running **self-heal watchdog** (`_stranded_fan_watchdog`) revives ANY stranded
  fan on actuating cycles: a cooled leader we are NOT managing (`manuale` off) whose
  fan reads OFF + valve CLOSED while genuinely above its LIVE thermostat setpoint
  (summer, enabled, un-paused, not free-cooling, not a Notte bedroom) for
  `STRANDED_FAN_CYCLES` (10) → one `fan.turn_on` (retried every 10 cycles) + WARN
  once. Gated on temp > setpoint so it can NEVER fight a legitimate satisfied-stop.
- **Test on the deploy target**: pin `pytest-homeassistant-custom-component` to HA
  2026.4.3 (the venv was stale at 2025.1.4 — ~1yr API drift). CI on target; supervised
  smoke-test on live 2026.4.3 before lighting up any policy.
- **Anti short-cycling**: min on/off durations — don't pump the compressor.
- **Season split**: summer = fancoils (fast, aggressive setback OK); winter =
  radiant floor (slow, high mass → anticipatory, soft setback, not on/off).
- **Kitchen** has no thermostat → follows the Salotto thermostat (open-space).
- **FAN WIRING — entities physically SWAPPED/shared (owner-verified 2026-07-15,
  v0.65.0):** `fan.fancoil_salotto`+`_valvola`+`_manuale` physically drive the
  KITCHEN unit and `fan.fancoil_cucina`* drive the SALOTTO unit (const.py swaps
  them per-zone; the living_room leader drives both at one speed so control is
  unaffected). `fan.fancoil_studio_pianerottolo_p1` is the OFFICE fan (also vents
  P1). `fan.fancoil_locale_rack` is the RACK fan (also vents P1). **P1 owns NO
  fan** — `stairs_p1.fancoils=[]`, de-listed as a cooling leader; it is a
  SECONDARY trigger (P1 hot → `P1GuardController` forces BOTH the rack + office
  fans, opt-in `switch.p1_guard` default ON). `fan.fancoil_sala_giochi` is DEAD /
  non-responsive (room cools via the open door only) — do not trust its model.
  Full detail: villa-fan-wiring memory.
- **Rack** fancoil cools Rack + Pianerottolo P1 (dual outlet); the rack fan's
  chilled-water valve follows the P1 thermostat. Rack held in temp by
  `RackGuardController` (temp probe > threshold → force the rack fan via a P1
  setpoint nudge). #0b implemented v0.64.0; v0.65.0 fixed its cooldown hand-back.
  v0.66.0: probe → `sensor.rack_temperatura_media` (mean of the two Tuya probes)
  with a per-zone `stale_after` of 180 min (both probes report every ~78–120 min;
  the global 30-min freshness blinded the guard most of every hour); engages in
  ANY house mode incl. Vacanza (lifting the P1 preset to `comfort`, since BP
  ignores setpoints); WIDE band engage 35 → cool to 28 (`rack_temp_release`).
- **A GUARD'S FAN % IS A FLOOR, NEVER A TARGET (v0.67.0; live regression
  2026-08-16).** Asserting `manuale` ON takes a fan OUT of KNX AUTO and pins it at
  exactly what we command — and AUTO runs these fancoils at ~100%. So commanding a
  bare stage constant made *engaging* a guard cool the room LESS than doing
  nothing: returning from vacation on a 35.7 °C peak day, `P1GuardController`
  latched and held the office fan at **67 % with the room at 28.8 °C** while every
  AUTO-driven fan in the house ran 100 % (the rack fan escaped only because the
  rack guard had separately escalated it). Fix = pure `guard_fan_pct(base,
  running, escalated)` in `rack.py`: never command below the airflow already
  running, on the active AND the hand-back path. **Refinement observed while
  verifying the fix (2026-08-16 15:42, everything back in AUTO, `levers=0`):
  AUTO MODULATES across the stages — salotto/cucina/rack sat at 67 % while
  padronale/gabriele/sala_giochi/office sat at 100 %. So "AUTO runs ~constant
  100 %" is an overstatement of the older verified fact; AUTO is ~100 % only
  while the valve is pinned open under load.** The floor rule is robust to this
  either way because it compares against the LIVE reading, never an assumed 100.
  Same release also gave
  `P1GuardController` the escalation ladder it already computed but ignored (it
  shares `rack_guard_step`, so `escalated` was always available) → 100 % at
  P1 ≥ threshold+2 for 3 min, or 20 min without a 0.3 °C improvement. Any future
  controller that takes a fan out of AUTO must respect the same floor rule.
- **A GUARD `manuale` SURVIVES A RESTART; ITS LATCH DOES NOT (v0.68.0).** Found
  while verifying the v0.67.0 deploy: after the restart both guards were inert
  (latches empty by construction) yet `switch.fancoil_locale_rack_manuale` and
  the office one were still ON from the pre-restart episode — so the rack fan
  stayed pinned at 67 % in manual with NO lever claiming it. Each guard's
  `_release` short-circuits on the empty latch (`not active and no snapshot →
  {}`), and `_stranded_fan_watchdog` is deliberately blind while `manuale` is ON,
  so nothing would ever hand it back. Fix = `engine.async_release_orphan_guard_
  manuals()` called from `_startup_resync`: at HA start every guard latch is
  empty, so any ON switch in `GUARD_MANUALE_SWITCHES` is by definition orphaned →
  release it (release-only, fan left alive; a guard that still wants it
  re-asserts next cycle). Scoped to the two guard-owned switches ONLY — the
  governor (living_room) and #2b (bedrooms) can legitimately hold theirs at boot.
  Note `_startup_resync` previously only released BLOCCO + re-applied presets;
  the comments in `engine.py` claiming a broader boot resync overstated it.
- **3 split ACs** (Cantina Vini, Palestra, Garage) share ONE compressor → must run
  in the same mode; treat as a synchronized group.
- Bagni Gabri/Ingresso/Palestra + Lavanderia have no EP → fused temp = thermostat only.
- **Bagno Padronale 01/02 = ONE room (v0.84.0)**: two thermostats installed in
  the same bathroom, one radiant head command (ETS 4/0/27). `ZONE_TWINS` binds
  `_02` (follower) to `_01` (leader): mean temperature, leader's settings and
  winter model, counted once by the return advisor; both thermostats still get
  identical writes. Any new per-zone entity/setting must skip `ZONE_TWINS` and
  read `settings_zone(zone_id)`.

## Open questions to resolve

- ~~#3: does HA hold a fancoil fan stage, or does KNX re-assert?~~ ANSWERED
  2026-06-27: with `switch.fancoil_*_manuale` ON, HA holds the % and KNX does NOT
  re-assert (fan is continuous, `percentage_step:1`). No ETS change needed. STILL
  TO VERIFY LIVE (controlled daytime test): does a held LOW % give smooth cooling
  and stop the valve bang-banging? (All manual history so far is nighttime 0/33.)
- ~~BLOCCO polarity (block vs enable)~~ — VERIFIED live 2026-06-30: `on` = block,
  `off` = allow (one supervised toggle; consenso dropped then recovered).
- Heating (`caldo`) consenso mechanism — radiant zone valves, not fan>0. Verify in
  heating season (#7 winter path stays behind a flag until then).
- ~~Per-zone EP temperature offset calibration values~~ — measured 2026-06-23,
  recorded in `EP_TEMP_OFFSETS`; mostly time-correlated so EP-primary deferred.
- ~~Per-zone EP temp/occupancy entity_ids~~ — resolved & filled into `ZONES`
  (`ep_temp`/`ep_occ`). MEDIUM-confidence room matches flagged inline:
  pianerottolo_p2 (7c59ac), bagno_giochi (5a7d68), bagno_padronale_01/02 (shared
  626788). cantina_vini split AC has no `clima_*` twin / no reliable offset.

## Dev / deploy

- **Code** lives here (git repo root = this folder). Push to GitHub; this also
  enables HACS install.
- **Deploy to HA** (HA OS via Nabu Casa): copy `custom_components/villa_hvac/` into
  `/config/custom_components/` (Samba / Studio Code Server App / git pull) and
  **restart HA**; or install via HACS custom repository + restart.
- **Testing**: use `pytest-homeassistant-custom-component` (add a `tests/` + a dev
  requirements file). Lint with `ruff`.
- Replace `CHANGEME` in `manifest.json` (documentation/issue_tracker) and the
  README badges with the real GitHub path; set `codeowners`.
- Note: `__init__.py` uses a classic alias `VillaHvacConfigEntry = ConfigEntry[...]`
  (works on 3.10–3.14); PEP 695 `type` alias also fine on HA's 3.14.

## Background / planning docs

In the parent folder (`Home Assistant/`), authored during design:
- `hvac-restructure-status.html` — system status, gaps, To-Be user stories
- `hvac-implementation-plan.html` — **the build BACKBONE** (rewritten 2026-06-27
  around the Supervisor / single-organism architecture: policy stack, Stage 2
  results, #9+#3 fusion, fail-safe, build phases A–G, live-verify gates). Repo-local
  build checklist mirror: `villa-hvac/MASTER_PLAN.md`.

These were built with the HA MCP connector (live introspection). Live HA control
during dev can stay in that Cowork session; code + git + deploy live here in
Claude Code.

Repo-local review + hardening backlog:
- `ENGINE_REVIEW.md` — critical multi-agent audit of the logic engine (2026-07-01,
  58 verified findings). The **§9-A safety batch is DONE** (v0.29.0, PR #1:
  fail-open BLOCCO, shutdown/boot/master-off hooks, lock-serialized fail-safe,
  BLOCCO never-concede, `_comfort_breach` scope fix, season corroboration, isfinite
  ingest, `asyncio.Lock` cycle serialization). **Do §9-A before enabling
  `duty`/`regime`.** Remaining §B/§C/§D items are tracked in the *Engine-hardening
  backlog* table in `MASTER_PLAN.md`.
