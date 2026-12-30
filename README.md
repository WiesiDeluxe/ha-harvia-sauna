# Harvia Sauna Integration for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/WiesiDeluxe/ha-harvia-sauna)](https://github.com/WiesiDeluxe/ha-harvia-sauna/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Custom Home Assistant integration for **Harvia sauna heaters** with **Xenio WiFi** (CX110 / CX170 / CX001WIFI) and **Fenix** (FX001XW / FX002XW) control panels, providing real-time monitoring and control through the Harvia cloud APIs.

## Features

- 🌡️ **Climate control** — thermostat with current/target temperature
- 🔌 **Dual controller support** — Xenio WiFi (myHarvia) and Fenix (harvia.io)
- 🌡️ **MyHarvia Smart Sauna Sensor** — temperature, humidity, battery and "target reached" of the battery-powered sensor
- ⚡ **Real-time updates** via WebSocket push — no polling delay
- 📊 **Session tracking** — duration, max temperature, daily count
- 🔋 **Energy monitoring** — power (W) and cumulative energy (kWh), persistent across restarts
- 💡 **Full device control** — power, light, fan, steam, aroma, dehumidifier
- 🎚️ **Configurable setpoints** — session time, target humidity, aroma level
- 🔧 **Custom service** `harvia_sauna.set_session` — configure sessions in one call
- 📡 **HA Events** — `session_start` / `session_end` for automation triggers
- 🔒 **Diagnostics** — anonymized debug export for troubleshooting
- 🌍 **19 languages** — EN, DE, FI, IT, FR, SV, ES, JA, ET, NL, NB, DA, PL, PT-BR, RU, ZH-Hans, KO, CS, HU

## Requirements

- A Harvia sauna heater with **Xenio WiFi** (CX110 / CX170 / CX001WIFI) or **Fenix** (FX001XW / FX002XW) control panel
- An active **MyHarvia** or **MyHarvia 2** app account
- Internet connectivity (cloud API — no local control available)

## Installation

### HACS (recommended)

The integration is in the HACS default list — no custom repository needed.

[![Open your Home Assistant instance and open this repository inside HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=WiesiDeluxe&repository=ha-harvia-sauna&category=integration)

1. Open HACS and search for **Harvia Sauna** (or use the button above)
2. Download it
3. Restart Home Assistant

### Manual

1. Download the [latest release](https://github.com/WiesiDeluxe/ha-harvia-sauna/releases)
2. Copy `custom_components/harvia_sauna/` to your `config/custom_components/`
3. Restart Home Assistant

## Setup

1. **Settings** → **Devices & Services** → **Add Integration** → search "Harvia Sauna"
2. Select your **API Provider**:
   - **myHarvia (Xenio controller)** — for Xenio WiFi panels (CX110 / CX170 / CX001WIFI)
   - **myHarvia 2 - harvia.io (Fenix controller)** — for Fenix panels (FX001XW / FX002XW)
3. Enter your credentials (same email/password as in the app)
4. Select heater model and power rating (auto-detection attempted for the model). If your rating is not in the list, type it in, e.g. `7.5` (since 2.11.0)

To change model/power later: **⋮** → **Reconfigure**

## Entities

### Climate
| Entity | Description |
|--------|-------------|
| Thermostat | Set target temperature, operating mode. The heater takes whole °C. With Home Assistant set to °F a request is rounded to the nearest °C, and a step that would round back to the current target moves it by 1 °C in the direction asked for (since 2.11.0; before, raising by 1 °F had no effect) |

### Switches
Power, Light, Fan, Steamer, Aroma, Auto Light, Auto Fan, Dehumidifier, Next session armed, Device schedule armed *(Xenio, v2.9.0+)*

### Date and time
| Entity | Description |
|--------|-------------|
| Next session | When the sauna should be ready. Home Assistant works out the start and switches the heater on, so it has to be running then. Setting a future time arms it directly, and a start that is due at once waits a minute so the time can still be changed. A minute after the start it is checked that the heater runs, and the start is repeated up to twice if not; a heater that came on and was switched off again in that minute is left off. While nothing is planned, a date at 00:00 is only shown; to plan exactly midnight, turn on **Next session armed**. The switch turns the plan off and on again and keeps the time until Home Assistant restarts |
| Device schedule *(Xenio)* | Ready time of the schedule stored in the heater, which starts by itself. A new time is stored disarmed; turn on **Device schedule armed** to use it. See [Device schedule](#device-schedule-xenio-v290) |

The two are separate. If both are armed, both can start the heater.

### Sensors
| Entity | Description |
|--------|-------------|
| Temperature | Current cabin temperature |
| Humidity | Current humidity level |
| Target temperature | Configured target |
| Remaining time | Session countdown |
| Estimated heat-up time | Minutes from the current temperature to the target, from the learned heating model (since 2.11.0) — see [below](#estimated-heat-up-time-since-2110) |
| Planned start | When Home Assistant will switch the heater on for **Next session**. The attributes `ready_at` and `target_temp` show the ready time and the target temperature of the plan |
| Power (estimated) | Current power draw estimate (W) — see Energy Dashboard note |
| Energy (estimated) | Cumulative kWh estimate (persisted, Energy Dashboard compatible) |
| Last session duration | Duration of most recent session |
| Last session max temp | Peak temperature of most recent session |
| Sessions today | Daily session counter |
| Temperature trend | Heating rate in °C/min (disabled by default) |
| WiFi signal | RSSI (diagnostic) |
| Status codes | Device status (diagnostic) |
| Relay counters | Phase 1/2/3, heater, steam cycle counters (diagnostic) |

### Binary Sensors
Door, Heating active, Steam active, Remote control allowed *(diagnostic; on Xenio since 2.11.0, see [status codes](#xenio-status-codes-bit-map))*

### Number Controls
Target humidity, Aroma level, Session time *(Xenio; on Fenix a read-only sensor — see [Session time](#session-time))*

### Sauna sensor (since 2.11.0)

A **MyHarvia Smart Sauna Sensor** on a MyHarvia 2 account is a device of its own. It measures and has nothing to switch, so it gets only these entities, and no command is ever sent to it:

| Entity | Description |
|--------|-------------|
| Temperature | Cabin temperature at the sensor |
| Humidity | Humidity at the sensor |
| Target temperature | The target set for the sensor in the MyHarvia app (read-only for now) |
| Time to ready | The sensor's own estimate of the time to the target, taken as minutes like a heater's |
| Ready | On once the sensor reports that the target is reached |
| Battery voltage | Volts (diagnostic) |
| WiFi signal | RSSI (diagnostic) |
| Cloud connection | Whether the cloud says the sensor is connected (diagnostic) |

Measured on one sensor (firmware 3.0.138, issue #18): while the cabin is warm it sends one measurement a minute, connecting for about a second each time. In a cold cabin it sends nothing, most likely because it sleeps below its wake-up temperature of 40 °C; that is read from two diagnostics files, not from Harvia's documentation. Its entities turn **unavailable** about ten minutes after the last measurement and return with the next one. What *Ready* and the estimate show once the target is reached has not been seen yet.

Sessions, the energy estimate, presets, **Next session**, light sync and Ambilight belong to a heater and ignore the sensor. On an account with only a sensor, the heater model and power asked for during setup are not used.

## Options (v2.6.0+)

Open **Settings → Devices & Services → Harvia Sauna → Configure** to access:

**Light sync** — Link HA light entities (e.g. Hue strips) to the light button
on the Harvia panel, even if no light is physically wired to the power unit.
Modes: disabled, panel → HA only, or bidirectional (panel ↔ HA with loop
protection and any-on aggregation across multiple lights).

**Session end behavior** — By default a session ends when the heater turns
off. The *cooldown* mode keeps the session running until the temperature
drops below the target temperature (frozen at heater-off) minus a
configurable hysteresis — designed for stone-heavy heaters (e.g. Legend with
100 kg of stones) that keep the cabin sauna-hot long after power-off. An
optional external HA temperature sensor can be used as the reference (and
for the session max temperature) instead of the slower internal Harvia
sensor. A maximum cooldown duration acts as a safety net.

## Start guard (since 2.11.0)

A start from Home Assistant is refused while the controller reports the door open or remote start not allowed. The action fails with an error that names the reason, and nothing is sent. This applies to every command that switches the heater on at once: the power switch, the thermostat, the smart preheat and the `set_session` service. The Xenio device schedule is not checked; there the panel starts by itself and applies its own rule. Before a start is refused the state is read once more, so a door closed a moment ago does not block it. Switching off always works, and a heater that already runs is left alone.

**Why:** the Harvia cloud does not check this. On a Fenix with the door open and remote use not activated on the panel, turning on the power switch in Home Assistant started the heater at about 10.4 kW (measured by a user, issue #22). A Xenio panel was seen to refuse such a start itself; there the guard tells you so instead of showing the switch *on* while nothing heats.

What counts:

| | Refused when |
|---|---|
| Fenix | `remoteAllowed` was reported as 0, or the door sensor shows *open* |
| Xenio | the door sensor shows *open* (status bit 1), or *Remote control allowed* is *off* (status bit 3) |

A controller that reports neither a door nor a remote setting is not blocked. The guard can be switched off under **Configure** → *Only start when the door is closed and remote control is allowed*; do that only if your unit reports one of these values wrongly, and please open an issue with a diagnostics download.

After every start command the state is read again a minute later, so a heater that did not come on is shown *off* then instead of at the next poll.

## Ambilight & Ready Detection (v2.7.0+)

**Ambilight** — temperature-driven light color in up to two independent
zones (e.g. ceiling strip = full spectrum from cool white to deep red,
bench strip = warm-only), each with an optional temperature offset. Only
the color is driven; brightness stays under your control. A manual color
change pauses Ambilight until the session ends or the integration's
**Ambilight switch** is toggled. When the session ends, the configured
everyday standard (color temperature + brightness) is restored.

**Ready detection** — a latched `Ready` binary sensor plus the
`harvia_sauna_ready` event, fired once per session when the reference
temperature reaches the threshold (target temperature, or a fixed value —
useful for stone-heavy heaters you enter before the target is reached).
Companion sensors: **Time to ready** (minutes, using the native Fenix
estimate when available, otherwise the reference-sensor heating trend)
and **Ready at** (timestamp) for notifications like
"Sauna ready at 17:42".

**Fenix ready-time estimate** — Harvia telemetry's `timeToTarget` supplies
the same remaining minutes as MyHarvia. It is used with target-temperature
readiness and the internal sensor. Custom fixed thresholds and configured
external reference sensors retain the trend calculation. Invalid values,
changed targets/profiles, stopped sessions and estimates older than ten
minutes discard the previous native estimate. Partial updates without
this field do not refresh its age. Zero is a valid estimate, but the
temperature-based Ready flag/event and Xenio scheduling are unchanged.

**Combi safety** — `target temperature + target humidity` is clamped to
140 (the MyHarvia app enforces this limit, the raw API does not). On Fenix
the clamp also checks the active profile's temperature and humidity, because
the session values are empty or stale while the heater is off (measured,
issue #9).

### Estimated heat-up time (since 2.11.0)

The sensor **Estimated heat-up time** shows how many minutes the sauna is expected to need from its current temperature to the target. It is the estimate Smart Preheat plans with, without the preheat buffer, and uses the external reference sensor if one is configured. While the heater is off it tells how long a start now would take; while it heats, the value counts down with the temperature. At or above the target it is 0.

The integration learns the heating rate in steps of 5 °C from your own heat-ups. Attributes:

- `learned_percent`: how much of the way from the current temperature to the target is covered by learned steps. The rest uses defaults for the heater type or is extrapolated. The last degrees before the target are not learned, because the thermostat already regulates there, so the value often stays below 100 and drops towards the end of a heat-up. It is empty at or above the target.
- `model_samples`: how many steps have been learned in total.

Until a few heat-ups have been learned the estimate rests on defaults for the heater type and can be well off. In a replay of five recorded heat-ups on one Xenio (issue #24), the estimate before the start was 10 to 12 minutes off for the first three and 3 to 4 minutes for the last two. *Heat-up time* is a different sensor: it shows the fixed value set in the Harvia app (Xenio; Fenix reports 0).

## Cooldown End Mode (v2.8.1+)

The cooldown phase can now end either by **hysteresis** below the frozen
target (original behavior) or at a **fixed reference temperature**
(`cooldown_end_mode` option). In fixed-temperature mode the session ends
when the reference sensor drops below the configured value — and this is
the same point at which Ambilight restores the everyday standard, so the
session and the lights end together.

With an external reference sensor configured, the integration keeps its
5-minute fallback poll running during cooldown. Up to 2.10.0b7 every update
of that sensor re-armed the poll timer, so a sensor reporting every minute
(BLE H&T) silenced polling entirely; the heater then counted as stale 10
minutes after its last own push and every entity went *unavailable* for a few
minutes at a time until the next push (measured 2026-09-26).

A **flicker guard** requires several consecutive readings below the
threshold before ending (since 2.10.0b8 each sensor report counts once,
however often it is evaluated), so a BLE reference sensor (e.g. Shelly BLU H&T)
briefly dropping to `unavailable` can no longer end the session early.

While the external sensor is `unavailable`, the integration **waits up to 10
minutes** for it (since 2.11.0) — cooldown, ready detection, max temperature,
the heat-up trend, Ambilight and smart preheat keep their state instead of
switching to the heater's own sensor — and only then falls back to the
internal sensor (logged once). Up to 2.11.0b5 the fallback was immediate, so
a single BLE gap could end a cooldown on the internal reading.

## Custom Services

### `set_session`

```yaml
action: harvia_sauna.set_session
data:
  device_id: "your_device_id"
  target_temp: 80        # 40–110 °C
  duration: 60           # 1–720 minutes; on Fenix 30 or more in steps of 5, written to the active profile (see Session time)
  active: true           # start/stop
```

### `set_schedule` / `clear_schedule` *(Xenio, v2.9.0+)*

Program the heater's **own** one-shot schedule. The plan is stored in the panel — it survives Home Assistant restarts and network outages, and the heater ignites by itself.

```yaml
action: harvia_sauna.set_schedule
data:
  device_id: "your_device_id"
  ready_at: "2026-09-01 18:00:00"   # when the sauna should be at temperature
  duration: 90                      # minutes AFTER ready_at, in 15-minute steps
  target_temp: 75                   # 40–110 °C
  enabled: true                     # optional, arm (true) or store disarmed (false)
```

`harvia_sauna.clear_schedule` (only `device_id`) removes the plan completely. See [Device schedule](#device-schedule-xenio-v290) for the measured behaviour and limitations.

## Automation Events

```yaml
# Session started
trigger:
  - trigger: event
    event_type: harvia_sauna_session_start
# Event data: device_id, target_temp

# Session ended
trigger:
  - trigger: event
    event_type: harvia_sauna_session_end
# Event data: device_id, duration_min, max_temp
```

## Energy Dashboard

The energy sensor uses `state_class: total_increasing` and works with the HA Energy Dashboard.

> **⚠️ Power and energy are estimates.** No cloud field reports the heating element itself, so the integration counts the heater's rated power only while it is most likely running.
> - **Xenio** (since 2.11.0): rated power while the panel reports heating demand (status bit 8) and the target has not yet been reached (bit 5 clear), i.e. during heat-up. Bit 8 alone stays set for the whole session, which is what 2.10 and earlier counted. Measured against a meter on one session: **11.9 kWh estimated vs 12.8–13.1 kWh real** (2.10 counted 27.4 kWh). Not visible to the estimate: the element cycling while it holds the temperature, and re-heating after the target was first reached (bit 5 stays set).
> - **Fenix**: rated power while `heatOn`; the telemetry field `heaterPower` would be used if a unit ever reported it (it has been 0 on every unit seen so far). On the one Fenix compared with a meter, `heatOn` stayed set for the whole session and the estimate was about twice the real use (28.6 kWh estimated, about 12.5 kWh measured, issue #16). A heat-up estimate like the Xenio one is planned.
>
> For exact figures use an external meter (e.g. Shelly 3EM, CT clamp) on the heater circuit.
>
> **Do not use *Power* to detect a running sauna.** Since 2.11.0 it drops to 0 once the target is reached, while the session goes on. For "sauna is on" use the *Power* switch or the thermostat's state; for "element is heating" the thermostat's `hvac_action`.

## Device schedule (Xenio, v2.9.0+)

Everything below was measured on a Xenio CX110 before the feature was implemented (see issue #6).

- **Ignition** happens at `ready_at − heat-up time` (the *Vorwärmzeit* configured in the app), verified to the second. With a 60 min heat-up time and `ready_at` 18:00 the heater starts at 17:00.
- **Duration counts from `ready_at`**, not from ignition. `remainingTime` at ignition = heat-up time + duration.
- The sensor **Device schedule** shows the ready time only while the plan is armed and in the future. The switch **Device schedule armed** toggles byte 0 of the plan exactly like the app's *Aktivieren* toggle — the stored plan is kept.
- The field **Device schedule** sets the ready time. The duration and target temperature are kept from the stored plan, or taken from the heater's own settings if there is none. Changing the time disarms the plan.
- **A consumed schedule is not cleared by the heater.** After ignition the plan stays armed with a past ready time; the sensor reports it as *not planned* (`expired: true`).
- **Rest period:** the panel can silently refuse a scheduled start (the app shows *Ruhezeitraum*). This state is **not visible** in the cloud data, so the sensor may show a plan that will not fire. Observed once after a manual stop shortly before the scheduled ignition; a manual start always works.
- Duration is stored in 15-minute units, so 90 min works here although the session-duration number is floored to whole hours by the heater (see below).

## Xenio status codes (bit map)

The `Status codes` sensor value is a bit field. Since v2.8.7 it is decoded into attributes (`door_open`, `heat_demand`, `light`, …, `unknown_bits`, `raw_hex`). Verified across three devices by the community in issue #6:

| Bit | Meaning | Verified on |
|---|---|---|
| 1 | safety circuit / door contact open | 2 devices |
| 3 | remote start allowed | 1 device switched at the panel; idle values of 2 more fit |
| 5 | target temperature reached (maintaining) | 2 devices |
| 8 | heating **demand** — stays set through thermostat pauses, *not* the element duty cycle | 3 devices |
| 11 | cabin light | 3 devices |
| 17 | session active (not present on every unit) | 2 devices |
| 18 | heating stopped / interrupted (also on a normal stop) | 2 devices |
| 2, 12, 16, 19 | baseline / device-specific, meaning unknown | — |

**Remote control allowed** (since 2.11.0, discussion #21): some panels only accept a remote start after remote control was switched on at the panel, and drop it again when the door is opened or the heater is switched off at the panel. On such a panel bit 3 followed that setting in every test, and the *Remote control allowed* binary sensor shows it. On a CX110 that accepts a remote start without enabling anything, and on a second unit that is started remotely, bit 3 is set in every reading, also with the door open, so the sensor stays *on*. Not settled: bit 19 was set on the first kind of panel while remote control was off and the door closed, and one more unit reports it all the time, but its owner has not said how that unit is started. If your sensor is *off* although remote starts work, please report it. What the cloud answers to a start while remote control is off has not been measured.

The inherited "2nd decimal digit == 9" door rule was an artefact of bit 1 on some baselines; the integration uses the bit since v2.8.7. Captures of unexplained bits are welcome in issue #6.

## Measured device behaviour (Xenio)

- **Session duration is normalised to whole hours by the heater** (90 → 60, measured on two devices, firmware 2.3.4). Non-hour values also break the MyHarvia app's editor. The number entity therefore steps by 60 and preset durations are floored — use the device schedule for 15-minute granularity.
- **Switching the heater off at the panel is reflected within a second** (`active` → 0, status bits update). The cabin light is independent of the session state and stays on until switched off.
- **Duration in the device schedule is honoured at 15-minute granularity** (90 min → `remainingTime` = heat-up + 90, measured), and the schedule's target temperature is applied at ignition and reverts to the previous setpoint when the session stops.
- The panel reports its state roughly every 14 minutes while idle; the integration polls every 5 minutes in addition to the push feed, so idle devices are not flagged stale.
- **A single failed poll no longer blanks the entities** (since 2.11.0). A DNS timeout or a cloud hiccup used to mark every entity *unavailable* until the next poll five minutes later. The last data is now kept; entities go *unavailable* after three failed polls in a row, or when nothing — poll or push — has been heard from the device for 10 minutes.
- **An offline Fenix turns unavailable** (since 2.11.0). The cloud keeps answering the poll with the last stored state while the panel is offline, so its entities used to stay available. The cloud also reports whether the panel is connected (`connectionState`), and the entities now follow that. A new frame from the panel within the last 10 minutes outweighs it.
- **An offline Xenio turns unavailable** (since 2.11.0, #32 by @pissten). The cloud reports the same for a Xenio, as `online` in the state: on a Virta (firmware 2.3.4) it turned `false` 7.5 minutes after the panel's last frame and `true` as soon as the panel was back. The entities follow it under the same rule as on a Fenix: unavailable once the cloud says offline and no frame has arrived for 10 minutes. If a panel does not report `online`, the age of its last frame decides: 10 minutes while heating, 40 minutes while idle. While a heater is offline the energy estimate stands still.
- **A lost state message is corrected** (since 2.11.0). The 5-minute fallback poll now also runs while pushes arrive (it used to be postponed by every push, so during a session it never ran), and if telemetry reports heating while the state has said *off* for a minute, the state is re-read right away (at most once per 5 minutes). Seen on a Fenix started at the panel: the switch and thermostat stayed *off* for 42 minutes of heat-up.

## Heating profiles (Fenix, v2.10.0+)

Fenix panels store four profiles of their own (name, target temperature, humidity, duration). The **Heating profile** select shows them under the names configured on the panel and switches between them; the active profile is mirrored back, so choosing one at the panel updates Home Assistant too.

**Target temperature on Fenix** (since 2.11.0): the thermostat shows the target the heater reports. The device state's own `targetTemp` does not follow profile changes (measured), so with the heater off the value comes from the active profile, and while it runs from the live telemetry (a profile change arrives there within about half a minute). Humidity is handled the same way.

> **Changes during a session:** on the one Fenix where the room temperature was measured, a profile switch or a new target sent from Home Assistant while the heater was running changed the reported target but not the heating; only a change at the panel did (issue #11). Until that is settled, choose the profile or target before you start the heater.

- The integration **selects** a profile. The only content it edits is the `duration` of the active one, with `harvia_sauna.set_session` (see [Session time](#session-time)). Profile contents are written through the raw state API — the MyHarvia app writes the complete profile object to `profiles.<n>` via `devicesStatesUpdate` (`shadowName: "C1"`) and the panel applies it within about a second (verified by @fasdav, issue #9). Note the pitfall: the server wraps the `state` argument into `desired` itself, so passing `{"desired": {...}}` lands at `desired.desired.…` and is silently ignored. The whole object is read right before the write, so only a panel-side change made between that read and the write could be overwritten. Editing the other profile contents from the integration is not implemented.
- **Selecting a profile applies its target temperature**, so the climate setpoint follows it. This is why a setpoint written from HA can appear to be overwritten shortly afterwards (issue #9).
- Changes take 10–15 s to be reflected; send one at a time.
- The three climate presets are unrelated and unchanged — they are a Home Assistant convenience on both controllers.
- Xenio panels have no device profiles, so the entity is not created there.

Fenix run state (measured, issue #9): while a scheduled start is pending, the panel already reports `heater.on`, `heatOn` and `steamer.on` as 1 — only `saunaStatus` distinguishes *waiting* (5) from *heating* (1). The integration uses it so the sauna is not shown as on/heating during the wait. Fenix clears its `timer` at ignition, so the schedule sensor returns to *not planned* then (Xenio keeps a consumed plan, shown as expired). Seen once: writing target temperature and humidity while a schedule was pending made the panel drop the schedule for ~2 s before restoring it.

### Reading diagnostics exports

Payloads captured from a push are *partial*: the `onStateUpdated` shape carries only what changed, so fields like `heater`/`steamer` appear in poll captures (or raw in `last_websocket_messages`). Keys that look like secrets, unit identifiers or a location — SSIDs, tokens, credentials, MAC and Bluetooth addresses, serial number, coordinates, city — are redacted wherever they appear, including inside the JSON-encoded strings the cloud nests its payloads in (up to 2.10.0b5 those strings were skipped, so an SSID could still show up). Coordinates, city and the Bluetooth address are redacted since 2.11.0b17; before that, the entry of a sauna sensor under `unreadable_devices` showed them. The device ID is kept, because it is the key the payloads are grouped by. Still read an export before you post it.

`login` shows how the login has gone since the integration was last loaded: the number of logins, of token renewals and of failed renewals, the time of the last renewal, and when the current tokens were issued and expire (times in UTC; no token is included). On a Xenio account each renewal also writes `MyHarvia tokens renewed, the new ones are valid for … min` to the debug log (since 2.11.0; before, a renewal that worked left no trace). A renewal that fails writes `Token refresh failed, re-authenticating`, followed by a new login.

Each raw payload in an export carries `captured_at` and `source` (`poll` or `push`), and the export itself carries `generated_at`. Check them before drawing conclusions: on an active device almost all data arrives by push, and before v2.10.0 the raw payloads were recorded on the polling path only — exports from older versions can be frozen at the last poll while the entities were perfectly up to date.

### Session time

The **Session time** number sets how long a session runs — **on Xenio only**. Xenio firmware normalises `onTime` to whole hours (measured on two devices, and non-hour values break the MyHarvia app's editor), so the number steps by 60.

**Fenix has no such setpoint.** Its session duration belongs to the heating profile (`profiles.<n>.duration`), the shadow carries no top-level `onTime`, and the cloud rejects the command outright: `Command 'ADJUST_DURATION' is not supported for device type 'Fenix'` (measured, issue #9). On Fenix the integration therefore shows the active profile's duration as a read-only **Session time** sensor; change it on the panel, in the app, or with `harvia_sauna.set_session`. The service writes the `duration` into the active heating profile, and it stays stored there. A session that is already running keeps its original duration (measured on one Fenix). The service takes only what the panel's own editor offers, 30 minutes or more in steps of 5 (seen on one panel), and nothing above the limit the panel reports as `settings.maxOnTime` (360 on the two panels seen); anything else is refused and nothing is written. On that one panel the editor's largest duration was 4:50 at a limit of 6:00, with a heat-up estimate of 1:09 shown beside it. Nobody has tried the values in between. A preset's duration is skipped there. *2.10.0b5/b6 shipped a Fenix session-time number that could never write and displayed 360 — a default, not a device value. It is removed automatically on upgrade.*

## Controller support matrix

| | Xenio (myHarvia) | Fenix (harvia.io) |
|---|---|---|
| Monitoring & control | ✅ verified (CX110, CX170) | ✅ verified (SW90S Combi) |
| Door sensor | ✅ status-code bit 1 | ⚠️ derived from `remoteAllowed` (safety-circuit proxy) |
| Heating profiles | n/a (no device profiles) | ✅ select entity |
| Device schedule | ✅ read/write | ✅ read-only (`timer`) — scheduling fields unknown; a v2.8.8+ diagnostics export from a Fenix unit would help |
| Status-code bit map | ✅ | n/a (Fenix delivers named fields) |
| Real heater power | ❌ estimate (heat-up phase, see Energy Dashboard) | ❌ estimate (`heaterPower` reported as 0 so far) |

Fenix note: remote control on MyHarvia 2 is a paid *Control* tier after a trial. If reading works but starting does not, check the licence in the app before filing a bug.

**MyHarvia Smart Sauna Sensor:** supported as a measuring device since 2.11.0, see [Sauna sensor](#sauna-sensor-since-2110) (issue #18). Up to 2.10.0 a sensor on the account made the whole setup fail. A sensor whose state the cloud does not return at all is skipped, listed in the diagnostics download under `unreadable_devices` with what the cloud returns for it, and added by itself once it can be read.

## Development

```bash
pip install -r requirements_test.txt
pytest
```

The tests set the integration up against a fake cloud client and assert that every platform loads and every described entity is created for both providers — the failure modes that only show up at runtime. They run in CI on every push.

## Architecture

```
Xenio WiFi Panel ──MQTT/TLS──▶ AWS IoT Core (eu-west-1)
                                     ▲
This Integration ──Cognito──▶ AWS AppSync (GraphQL + WebSocket)

Fenix Panel ──MQTT/TLS──▶ AWS IoT Core (eu-central-1)
                                  ▲
This Integration ──REST──▶ harvia.io API (REST + GraphQL + WebSocket)
```

**IoT class:** `cloud_push` — real-time WebSocket subscriptions with REST polling fallback every 5 minutes. Both providers use the same coordinator, entities, and session tracking.

## Troubleshooting

**Download diagnostics:** Settings → Devices & Services → Harvia Sauna → ⋮ → Download diagnostics

| Issue | Solution |
|-------|----------|
| Cannot connect | Verify MyHarvia app credentials, check internet |
| Xenio: setup or start takes minutes | Up to 2.10.0 the login waited 60 s for every address of Amazon's login server that does not answer. On a network that hands out IPv6 addresses it cannot reach, that added up to minutes, at every start and whenever the login was renewed. Since 2.11.0 the login goes through Home Assistant's own HTTP client, which does not wait for dead addresses. On older versions: update, repair IPv6 on the network or switch it off for Home Assistant (#30) |
| Entities unavailable | Check Xenio WiFi panel LED, verify WiFi; a warning `Polling failed (n/3)` in the log means Home Assistant could not reach the Harvia cloud (DNS, internet) |
| Stale data | Check diagnostics for WebSocket status |

## Companion Card

[sauna-card](https://github.com/krissen/sauna-card) by [@krissen](https://github.com/krissen) is a custom Lovelace card built specifically for this integration. It shows and controls the sauna in a single card — current/target temperature with a stepper, start/stop a session, and toggles for power, light, fan and steamer — plus a live temperature graph while the sauna runs, and a companion badge. It auto-detects the device through this integration (no entity IDs to enter) and follows the HA locale.

Install via HACS as a custom repository — see the [sauna-card README](https://github.com/krissen/sauna-card) for details.

## License

MIT License. This project is not affiliated with Harvia Oyj.

---

<p align="center"><i>Scripted in Austria 🇦🇹 — Happy Schwitzing! 🧖‍♂️🔥</i></p>
