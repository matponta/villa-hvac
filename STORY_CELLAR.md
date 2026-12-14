# STORY — Wine cellar year-round (v0.87.0, 2026-10-28)

The cantina vini keeps red wine for years (whites are in a separate fridge).
Tools: the Daikin split head (`climate.aircon_cantina_vini_2`, cool-side only,
floor **18 °C**, one outdoor unit shared with palestra + garage), a circulation
fan on a Shelly plug (`fan.wine_cellar_shelly_plug_cantina`), and VMC 1's
supply/extract. Two walls are against the earth.

## Facts found live (2026-10-27/28)

- **Stagnant air lies.** Fan OFF: the EP reads ~23.5 °C / 42 %. Within 10 min of
  the fan going ON: ~19.5 °C / 50 %. Same water content (~8.7 g/m³) — the fan
  doesn't change the air, it brings the real air to the sensor. The old "EP is
  +3.5 °C warm-biased" note was this pocket, not a sensor offset.
- So the cellar is really **~19.5 °C / ~50 %**: a bit warm, a bit dry.
- Three legacy automations fought the split every 1–2 h
  (`circolazione_aria_cantina_vini`: `dry` 1 h then `off`;
  `master_circolazione_aria_cantina`: `off` at 00:01; `solo_ventilatore_cantina`:
  fan 1 h at 03/07/11/14/17/19/21/23). With `switch.split_ac` on, each pulse was
  undone a minute later.

## The window

Wine wants 12–14 °C and 60–70 % RH, and above all stability. The unit can't go
below 18 °C, so:

| | Summer | Winter |
|---|---|---|
| split setpoint | 19 °C (v0.88.0: floor +1, less run time) | 19 °C — trims only |
| temperature OK | 16–21 °C | 12–20 °C (the cellar cools by itself) |
| humidity OK | 55–70 % | 55–70 % |
| too dry (<55 %) | setpoint +1.5 (max 21) | setpoint +1.0 (max 20) |
| too damp (>70 %) | `dry` (or `cool` if warm) until 67 % | same |

Nothing heats: a `heat` call would fight the shared outdoor unit. Below the
low edge we only warn. Temperature beats humidity: the relax never leaves the
window.

## What it does

1. **Circulation fan** (`power:` lever): the first 20 min of every hour, and
   continuously while drying.
2. **Mixed reading**: a temperature/RH pair counts only once the fan has run
   8 min; it is held until the next run and expires after 90 min. With no
   reading the head simply holds `cool` at the setpoint on its own probe.
3. **Head**: hold / dry / relax with 3 % hysteresis (`supervisor/cellar.py`).
4. **VMC 1** now judges the cantina on the mixed reading only (the raw value
   looked dry and capped the ground unit's drying for nothing).
5. **Sensors**: `sensor.cantina_vini_stato` (ok / calda / fredda / umida /
   secca / sconosciuta + window, mode, reason), `…_temperatura`, `…_umidita`
   (MEASUREMENT, mixed air).
6. **Alerts** (`switch.cellar_alerts`, default ON, independent of the master):
   warm 3 h, cold 6 h, RH > 75 % for 6 h, RH < 50 % for 24 h, no mixed reading
   for 3 h while we drive the fan.

Actuation needs `switch.supervisor` + `switch.split_ac` (and, for the head,
`switch.cellar_split` ON — v0.99.0, below).

> ⚠️ **Deploy gate:** disable the three legacy automations above, or they keep
> overriding the split and the fan (the arbiter would concede for 2 h each time).

## v0.88.0 — editable, garage heat

- **Knobs = number entities** (dashboard): `number.cantina_temperatura_estate`
  / `_inverno` (18–24, default 19), `number.cantina_umidita_minima` (55) /
  `_massima` (70), `number.cantina_ventilatore_minuti_per_ora` (20; 60 = always).
  `controller.cellar_settings` reads number → option → default; the VMC's
  cantina band reads the same.
- **Garage heat wins the outdoor unit.** The garage head is owner-manual; when
  it is in `heat` (or `auto` in winter) the wine head goes `off` (after its
  5 min min-on), reason `cede_al_garage`; the fan keeps circulating. Palestra
  yields too. Back to `cool` after the garage stops (3 min min-off). Without
  this a cooling cantina head would have blocked the garage heating.

## v0.91.0 — a cellar that read "calda" half the time (2026-11-02)

Live 31/10–2/11: `sensor.cantina_vini_stato` was `calda` 21 h of 48 (winter
setpoint 20, t_high 21; sample 21.95 °C, RH 46 %). Two causes:

- **The sample was one noisy point.** Within a single 20-min fan run the EP swings
  19.7 ↔ 23 °C in a few minutes (the head's cold jet passing the sensor); the
  sample was the run's LAST reading. Now `cellar_sample` averages every mixed
  reading of the run (same `fan_since`; moving average past 40 readings for a
  long drying run). `sample_n` on the sensor.
- **Dry air beat warm air.** Below the RH floor the setpoint was raised to
  t_high even with the cellar ABOVE t_high, and the head's own probe reads ~2 °C
  under the mixed air (19 vs 21–22, integer) — it sat idle. Now above t_high
  (until 0.5 °C under it) the relax is dropped and the setpoint goes
  `WARM_PUSH` (1 °C) under the window setpoint, never below the unit's 18 °C;
  reason `troppo_calda`.

## v0.99.0 — the wine head can be excluded, the trio stays managed (2026-12-14)

Winter: with `switch.split_ac` ON the mixed cellar RH averaged ~40 %, well under
the 55 % floor — the coil keeps drying even at the relaxed setpoint. The only
way to stop it was `switch.split_ac` OFF, which drops palestra and garage too.
Forcing the head `off` from an HA automation does not work: the arbiter
re-asserts its value, concedes a 2 h "manual override", then starts again — mode
changes on the shared outdoor unit every cycle of that game.

- **`switch.cellar_split`** "Condizionatore cantina" (default ON, restored,
  area Cantina vini). With `switch.split_ac` ON and this OFF the wine head gets
  `hvac_mode: off` only — no setpoint, no fan_mode — once its min-on (5 min) is
  served; back ON, it returns to the normal law after its min-off (3 min).
- **Unchanged while excluded:** the circulation fan duty
  (`number.cantina_ventilatore_minuti_per_ora`), the mixed reading,
  `sensor.cantina_vini_stato`, VMC 1's cantina band and every cellar alert.
- **Diagnostics:** `head_excluded: true`, reason `esclusa`, mode `off` on
  `sensor.cantina_vini_stato`; `head_held: true` while the min-on still holds
  the head on after the switch went OFF (also for `cede_al_garage`).
- **No automatic protection (owner, 14/12):** a cellar out of its window while
  excluded only pages. The warm and damp pages say the head is excluded.
- **Fail-safe:** an excluded wine head is not restarted as the `cool` dead-man
  (split_ac OFF, master OFF, HA stop/reload) — it stays off. The controller
  snapshots the switch every cycle, because on unload the switch entity is gone
  before the fail-safe runs.
- `switch.split_ac` OFF is unchanged: nothing is written in steady state.
- Palestra, garage, the heat-call yield: unchanged.

Measured 14/12 (head switched off by hand at 11:01): the outdoor unit
(`sensor.shellyproem50_441d647549cc_energy_meter_0_power`) did ~200 W pulses of
~1:45 min every 11–25 min until 10:43, and none after 11:01 (hourly max 8 W
11–12, 33 W 12–13) — those pulses were the wine head. Careful:
`binary_sensor.cantina_split_compressore_attivo` is "power > 100 W **and** head
in cool/dry", so it reads off by construction while the head is off; judge on
the raw power.

## Open

- A cellar that stays below 55 % needs a humidifier: the split can only dry.
