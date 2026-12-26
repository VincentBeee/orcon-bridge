# Orcon Bridge — Project Context for Claude Code

## What this project is

A standalone Python service that replaces `ramses_cc` (the buggy Home
Assistant custom integration) for controlling and reading an Orcon HRC-series
mechanical ventilation unit over the RAMSES-II RF protocol.

It uses the `ramses_rf` Python library directly (just the parsing/protocol
engine, not the HA integration layer) and talks to a RAMSES_ESP gateway
stick over MQTT. It publishes decoded state to Home Assistant via **MQTT
Discovery**, so no custom HA integration is needed — HA's built-in MQTT
integration will auto-create entities.

## Why this exists (context from prior debugging)

We spent an evening getting `ramses_cc` (HACS custom integration) working
for read-only monitoring, which works fine. But *control* (changing fan
speed, bypass) via `ramses_cc`'s own services was broken in multiple ways:

1. `ramses_cc.bind_device` had a code bug (`ratify_cmd` vs `ratify_command`
   keyword mismatch between `ramses_cc` and `ramses_rf` — we patched this
   locally in the Docker container, but it's not a real fix).
2. Even after binding, the `climate`/`number` entities send commands from
   the HGI gateway's own ID instead of the bound REM's ID, which the fan
   ignores (Orcon only accepts commands from a device ID it recognizes as
   a paired remote).
3. `ramses_cc.send_command` only accepts pre-defined named commands, and
   the place you'd define those names (YAML `known_list` config) is
   deprecated in the version we're on (ramses_rf 0.60.1 / ramses_cc same
   era).

**What we proved works**: publishing a raw RAMSES frame directly to the
gateway's MQTT `tx` topic, with the sender ID spoofed as our own bound
remote (`37:014452`), makes the fan respond immediately. This project
formalizes that into a proper service, using `ramses_rf`'s parsing engine
for anything we haven't manually reverse-engineered yet.

## Hardware / network facts (don't re-discover these)

- **Orcon unit (FAN)**: `32:153651`
- **Physical remote (REM, already bound to the fan)**: `37:014452`
- **Our RAMSES_ESP gateway stick (HGI)**: `18:153896`
- **MQTT broker**: `192.168.1.221:1883` (was `10.74.1.122` until the LAN
  was renumbered on 2026-08-30 — see note below). Mosquitto, running in
  Docker on the Raspberry Pi that also runs Homebridge. No auth
  (`allow_anonymous true`).
- **Home Assistant**: also Docker on the same Pi, reachable at
  `192.168.1.221:8123`. It already has the native MQTT integration
  configured against the same broker.
- **MQTT topics from the RAMSES_ESP gateway**:
  - `RAMSES/GATEWAY/18:153896/rx` — JSON `{"msg": "<raw frame>", "ts": "..."}`
    for every RF packet received (includes our own echoed sends).
  - `RAMSES/GATEWAY/18:153896/tx` — same JSON shape; **publish here to
    transmit** a raw frame over RF.
  - `RAMSES/GATEWAY/18:153896` — `online`/`offline` (LWT-style presence).
  - `RAMSES/GATEWAY/18:153896/info/firmware`, `/info/version` — retained info.
- Do **not** reintroduce `ramses_cc` — this project replaces it. It's fine
  to leave `ramses_cc` installed read-only in HA in parallel for now (it's
  not doing anything harmful), but it should not be relied on going forward.

## RF facts (reverse-engineered & confirmed live 2026-08-27 — don't re-derive)

### Frame format on the `rx` topic
```
084  I 129 37:014452 32:153651 --:------ 22F1 003 000404
RSSI verb seq addr0     addr1     addr2   code len payload
```
RX frames carry a leading **RSSI** number (absent on TX / echoes). The
**seq** field is `---` for almost everything, or a 0–255 number for codes
that fragment (e.g. 31D9). `parser.split_frame()` tolerates both. On
transmits the sender must be `37:014452` (our bound remote) or the fan
ignores it.

### Fan mode — code 22F1, verb I
Payload `00 <index> <max>`, `max` = `04`, index 0–4. **The fan keys off the
index byte and ignores the max byte** — the old `...07` table below drove
the wrong speed (`000307` = index 3 = medium, not high).

| `--send` | payload | fan does (`31DA fan_info`) |
|---|---|---|
| `off`    | `000004` | "off" |
| `away`   | `000104` | "away", fans 0% |
| `low`    | `000204` | "speed 1" |
| `medium` | `000304` | "speed 2, medium" |
| `high`   | `000404` | "speed 3, high" (~85% fan) |

No "auto" command exists on the wire. The 15RF remote's two auto positions
(economisch 1150 ppm / BuitenGewoonGoed 950 ppm) both just send `22F1
000404`; the *remote* then does the CO2 regulation itself (streams `31E0`
demand). The eco/BGG setpoint lives in the remote, not in any frame.

### Bypass — code 22F7, verb W
`00C8EF` open · `0000EF` close · `00FFEF` auto. Confirmed: `--send
bypass_open` moved `31DA bypass_position` 0.0 → 0.91. Authoritative *mode*
is param `4B` (0=auto/1=open/2=closed) — position alone can't tell auto
from forced.

### Boost / timed override — code 22F3, verb I
`00 <unit> <count> <target> 04 04 04` — `unit` 0x12 = minutes / 0x52 =
hours; `target` uses the **same 0..4 index as 22F1** (0=off 1=away 2=low
3=medium **4=high**), NOT a 0..3 scheme. **LIVE-CONFIRMED 2026-08-28** via
`31DA fan_info` read-back: target 2 → "speed 1" (19 %), 3 → "speed 2"
(40 %), 4 → "speed 3, high" (100/85 %). The old 0..3 mapping made
`build_boost(..., "high")` send index 3, so a "high" boost only reached
medium — that's why Vincent's boost "did nothing". Fixed in
`commands._BOOST_TARGETS`. The 15RF Stand 1/2/3 buttons send 22F3 (not
22F1); only the 60 min / 13 h *durations* are remote-capture-verified.
`RQ 31DA 00` → the fan replies `RP 31DA` immediately (`commands.REQUEST_STATUS`)
— used to confirm a boost/mode command actually landed.

### Filter counter — code 10D0
`RQ 0000` → `RP 00 <rem_days> <life_days> <rem_pct> 0000`; `W 00FF` = reset
the counter (payload from ramses_rf source; frame built, not fired yet).

### Unit parameters — code 2411 (read CONFIRMED, write CONFIRMED for param 75)
`RQ` payload is `0000<PP>` (2-hex param id). `ramses_rf` decodes the `RP`
(`value` / `min_value` / `max_value` / `precision`) and ships
`_2411_PARAMS_SCHEMA` with the 15 params this unit exposes: filter interval
`31`, per-mode supply/exhaust fan % `3D`–`44`, bypass valve `4B`, moisture
scenario `4E`, sensor sensitivity `52`, moisture overrun `54`, comfort
temperature `75`, boost fan % `95`. Live values captured via `--scan-params`.
**Writing**: `commands.build_param_write()` builds the 23-byte `W` payload
(`00 | id(u16) | 00 | dtype | value | min | max | precision | trailer`), with
the per-datatype value scaling + trailer bytes **ported from `ramses_rf`
`build_set_fan_param` / `HvacFanParamPayload`**. For param `75` (dtype `92`,
°C) the built payload round-trips exactly through `ramses_rf`'s decoder (see
`test_parser.py`).

**LIVE-CONFIRMED 2026-08-27**: `--set-param 75:21.0` moved comfort temp
`20.0 → 21.0 °C`, read back on the next RQ. So (a) the `W 2411` encoding is
right and (b) **this fan accepts `W 2411` from our plain bound REM
`37:014452`** — the "VMI only?" hedge in `ramses_rf`'s protocol table does
NOT apply here. Only param `75` is verified so far; the other 14 use the same
encoder but the `01`/`0F` (%) and `00`/`10`/`90` (int) datatype branches are
untested, and for the int params our recomputed `precision` field differs
from what the fan reports (should splice the RQ response's raw
min/max/precision bytes rather than recompute — do this before writing the
non-°C params). Note Vincent has **no Orcon app / no param-capable remote**,
so `--set-param` (RQ → W → RQ, prints before/after) is the only way to
verify each one.

### Decoding
`parser.decode_frame()` calls `ramses_rf.payloads.PAYLOAD_REGISTRY[code]
.from_bytes(bytes.fromhex(payload)).to_dict()` — no Gateway/transport stack
required. Cleanly decodes 22F1, 22F3, 22F7, 31D9, 31DA (temps, humidity,
airflow, bypass position, boost countdown, filter-dirty/fault flags), 1298
(CO2), 2411, 10D0, 3EF0, 1FD4, and more.

## Architecture

```
src/
  mqtt_bridge.py   # paho wrapper: rx/presence sub, tx publish, arbitrary
                   #   topic sub (HA command topics), publish(), LWT
  parser.py        # split_frame() (RSSI/seq-aware) + decode_frame()
                   #   (ramses_rf PAYLOAD_REGISTRY) + CODE_NAMES + parse_frame()
  commands.py      # confirmed 22F1/22F7 templates, build_boost() (22F3),
                   #   FILTER_RESET (10D0), REQUEST_STATUS (RQ 31DA), PARAMS
                   #   schema + build_param_read()/build_param_write() (W 2411)
  activity.py      # ActivityLog: command_sent/confirmed/unconfirmed +
                   #   mode/bypass_changed + bridge_restart -> python logger
                   #   + MQTT JSON topic (-> HA `event` entity)
  discovery.py     # HA MQTT Discovery: `fan` (+ json_attributes_topic) +
                   #   `select` + `event` + ~34 sensors + comfort-temp
                   #   `number` (param 75) + `Restart bridge` button, HA
                   #   command -> frame + RQ read-back -> command_confirmed
                   #   /_unconfirmed activity, decoded frame -> state topic
  main.py          # entrypoint + modes (see below) + rolling logfile +
                   #   15-min 2411 param poll + STATUS_POLL_SECONDS 31DA poll
homeassistant/     # HA-side bits the bridge can't auto-create:
  lovelace-orcon.yaml  # full dashboard view (core cards, no HACS)
  recorder.yaml        # history-retention policy (30 d + long-term stats)
  README.md            # entity map + how to apply the above
tests/
  test_commands.py # frame building
  test_parser.py   # split_frame / decode_frame against real captured frames
  test_discovery.py# config publish, command->frame, decode->state (fake bridge)
  test_activity.py # activity event shape / templates
```

CLI modes: `--read-only [--all]`, `--send <cmd>`, `--boost MIN[:TARGET]`,
`--scan-params`, `--set-param PP:VALUE` (write one 2411 param, RQ→W→RQ,
report before/after — confirmed for param `75`), `--remove-ha` (clear all
retained discovery configs incl. retired entities), (no flag) = full HA bridge.

## Current status (2026-08-27)

Confirmed working live:
- **Read**: all state via `--read-only` (RSSI/seq-aware, ramses_rf decode).
- **Control**: `--send off|away|low|medium|high`, `--send bypass_open|
  bypass_close|bypass_auto`, `--boost`. `--send filter_reset` frame is
  correct but has not been fired.
- **`--scan-params`**: reads all 15 unit parameters + ranges.
- **`--set-param PP:VALUE`** (2411 write, RQ→W→RQ, prints before/after):
  confirmed on param `75` (comfort temp 20→21 °C). Other params share the
  encoder but their datatype branch is unverified — see "Still to do" #5.

Live-confirmed on the Pi (2026-08-28):
- **Full HA bridge** (`python src/main.py`): publishes ~40 MQTT-Discovery
  entities — `fan` ventilation (on/off + preset speeds, replaced the mode
  `select`), `select` bypass, boost `number` + start `button`, filter-reset
  `button`, **`Restart bridge` button**, `event` activity log, 13 `31DA`
  sensors, CO2, filter days, ventilation-mode + filter-dirty/fault
  diagnostics, 14 read-only parameter sensors + comfort-temp as a writable
  `number` (param 75) — maps HA commands to frames, RQs a read-back after
  each and logs confirmed/unconfirmed, polls params every 15 min, sets
  an LWT availability topic. Every numeric sensor ships
  `state_class: measurement` for HA long-term statistics. The `fan` entity
  also carries a `json_attributes_topic`
  (temps/humidity/CO2/bypass/airflow/filter) so its more-info popup is
  useful on its own (Vincent's chosen shape — a `climate` mirror for the
  round thermostat card was tried and dropped). Writes a rolling logfile
  (`LOG_FILE`).  *Post-restart the `fan/attributes` blob is briefly sparse
  until the next 31DA — `_attrs` starts empty; not worth fixing.*
- **Activity log** (`activity.py`): `command_sent` → `command_confirmed`
  /`command_unconfirmed` for every bridge command (see #8), plus passive
  `mode_changed` / `bypass_changed` (incl. from the physical remote) and
  `bridge_restart` — logged to the python logger *and* published as JSON to
  `orconbridge/<slug>/event`, which the `event` entity surfaces in the HA
  logbook.

The full bridge has been run against Vincent's HA — item 1 below confirmed
(entities appear, populate, config changes take).

**HA entity-id gotcha (don't be surprised again):** Vincent's HA *ignores*
the discovery `object_id` and auto-generates entity ids from the device
name **+ the entity's friendly `name`** (so `name: "Restart bridge"` →
`button.woonkamer_orcon_hrc_restart_bridge`, NOT `…_restart`). Entities
that existed before the device was renamed in the UI ("Woonkamer Orcon
HRC") are `*.orcon_hrc_<name>`; everything added after is
`*.woonkamer_orcon_hrc_<name>` (e.g. `fan.woonkamer_orcon_hrc_ventilation`,
`event.woonkamer_orcon_hrc_activity`, `binary_sensor.woonkamer_orcon_hrc_boost_active`,
`sensor.woonkamer_orcon_hrc_airflow_imbalance`). `lovelace-orcon.yaml` uses
these real ids (Developer Tools → States, filter "orcon"). If the
device/entities are renamed again, re-dump that list and update the yaml.
There are also stale `script.orcon_*` entities from the old ramses_cc setup
— unused now, safe to delete. A short-lived
`climate.woonkamer_orcon_hrc_ventilation` may linger as an orphan —
`--remove-ha` clears it (it's in `_LEGACY_ENTITY_OBJECTS`).

## Still to do

1. **Get it into HA & verify.** ✅ DONE — Vincent confirmed entities appear,
   populate, and config changes take. `--remove-ha` now clears every
   retained discovery config (current + retired) if a clean slate is
   needed; the old mode `select` is in its legacy list.
2. **Make it visually better.** ✅ DONE (built + applied on Vincent's HA):
   - ventilation is a real HA `fan` entity (on/off + preset speeds),
     replacing the mode `select`; live readings ride on its
     `json_attributes_topic` so the more-info popup is useful with no
     dashboard. (A `climate` mirror for the round `thermostat` ring was
     tried, then dropped — Vincent's call: one entity, use the popup. It's
     in `_LEGACY_ENTITY_OBJECTS` so `--remove-ha` clears the orphan.)
   - icons, friendlier names, `suggested_display_precision`, device
     classes and sane entity categories (metrics primary; fan_info / mode
     / binary_sensors / params → diagnostic; filter_reset → config);
   - dashboard shipped as `homeassistant/lovelace-orcon.yaml` (core cards,
     hero = `fan` tile, wired to Vincent's real entity ids). The auto
     "Home"/Overview view can't take a custom card without taking control
     of the whole dashboard — so there it's just the plain toggle + a
     separate bypass `select`, with the sensors in the toggle's popup.
   Applied on Vincent's HA and iterated with him: dashboard pasted,
   entities confirmed populating, fan control tested from the UI, entity-id
   mismatch (`object_id` ignored — see note above) fixed, the `climate`
   ring removed at his request. Nothing outstanding here.
3. **History of behaviour over time.** ✅ DONE in code:
   - `state_class: measurement` on every numeric sensor (31DA fields,
     flows, fan %, bypass %, CO2, filter days, numeric params) → HA keeps
     long-term statistics;
   - `activity.py` + `event.orcon_activity` + rolling logfile record
     mode/bypass/boost/filter changes (incl. from the physical remote);
   - retention recommendation in `homeassistant/recorder.yaml` (30 d
     detailed + rely on long-term stats). Left for Vincent: merge that
     into `configuration.yaml` and settle on the final `purge_keep_days`.
4. **CO2 is unclear — investigate and document.** 🔶 PARTLY DONE.
   - Confirmed: the fan's own `31DA co2_level` is **always `None`** (no CO2
     sensor). CO2 only arrives from the **remote** (`37:014452`) as periodic
     `1298` broadcasts (~451–463 ppm seen). The bridge trusts `1298` *only*
     from the remote (`main.py` `trusted` map) and the HA sensor is labelled
     **"CO₂ (from remote)"** in discovery + on the dashboard gauge — so the
     "be honest about the source" point is handled.
   - The CO2 state topic is published **retained** with `expire_after: 10800`
     (3 h) so a bridge/HA restart shows the last value instead of `unknown`
     (which made the `gauge` card show "entity is not numeric"); it flips to
     `unavailable` only if the remote goes quiet for 3 h. Same treatment for
     `filter_days` (`expire_after: 3600`, refreshed by the ~15 min poll).
     `publish_state(..., retain=True)` — fast 31DA fields stay non-retained.
   - Still open: broadcast interval? (3 h expiry is a guess — tighten once
     measured.) stable enough to graph / automate on? does anything act on
     it (the remote's own auto loop only?) can the remote be `RQ`'d for it?
5. **Parameter writes.** 🔶 MOSTLY DONE for comfort temp.
   `commands.build_param_write()` + `--set-param PP:VALUE` work, `--set-param
   75:21.0` is live-confirmed (20→21 °C, read back), and **param `75` is now a
   writable HA `number` entity** (`number.<device>_comfort_temperature_param_75`,
   `entity_category: config`, 0–30 °C, 0.5 step). `discovery._on_param_write_cmd`
   sends the `W 2411` then an immediate `RQ` so the entity reflects the fan's
   real value within a second; the 15-min poll re-confirms.
   Remaining, to extend past `75`:
   - **Splice, don't recompute** the RQ response's raw min/max/precision
     bytes into the `W` payload — needed before writing the non-`92` params
     (int-type `precision` currently mismatches the fan's value).
   - Live-verify one `01`/`0F` (%) param and one `00`/`10`/`90` (int) param
     with `--set-param`, then add each to `discovery._WRITABLE_PARAMS`.
   - Hold the fan-rate params (`3D`–`44`, `95`) and filter interval (`31`)
     until their datatype branch is verified. Read-back confirm every write.
6. **Boost durations.** ✅ target-index bug fixed (see 22F3 section — "high"
   was reaching medium). `--boost 5` at each target live-confirmed 2026-08-28
   via `31DA fan_info`. Arbitrary *durations* other than 5/60 min / 13 h still
   not individually checked, but the encoding is the same; low risk.
7. **Deploy to the Pi.** ✅ DONE — running on the Pi as a systemd service
   (`orcon-bridge.service`), `enabled` (starts on boot), verified live
   2026-08-28.
   - Repo `git init`'d (branch `main`), pushed to
     `https://github.com/VincentBeee/orcon-bridge`. Commits carry **no
     `Co-Authored-By: Claude` trailer** (Vincent's rule).
   - Pi = host `Homebridge` (`192.168.1.221`, was `10.74.1.122` — see LAN
     renumbering note above), user `vincentbee`, checkout
     `/home/vincentbee/orcon-bridge`, `.venv` (system Python 3.13),
     Debian 13. `.env` copied from `.env.example` (identical, no secrets),
     lives only on the Pi.
   - `deploy/orcon-bridge.service` (runs `.venv/bin/python src/main.py`,
     `WorkingDirectory` = checkout so `load_dotenv()` finds `.env`,
     `Restart=on-failure`) + `deploy/README.md` (clone → venv → install →
     `.env` → verify decoder → smoke test → install unit → `enable --now`
     + update/logs/one-shot notes).
   - **piwheels gotcha (cost an hour):** Raspberry Pi OS `/etc/pip.conf`
     adds `piwheels.org` as an extra index; piwheels serves a **broken
     `ramses_rf` 0.60.1 wheel** (3.9 kB, `.dist-info` only, no package).
     pip preferred it → `import ramses_rf` failed → `parser._PAYLOADS`
     silently `None` → bridge ran but decoded **nothing** (HA showed only
     stale retained values from earlier Mac runs). Fixes applied:
     `requirements.txt` pins `ramses_rf` to the real PyPI wheel **by URL**;
     `parser.py` exposes `PAYLOADS_AVAILABLE` + `payloads_import_error()`;
     `main.py` `_require_payloads()` makes every mode abort loudly
     (CRITICAL, exit 1) instead of running blind.
   - Live-verified after the fix: service `active`, MQTT connected,
     31DA/1298/2411 frames decoding, ~42 discovery configs + live state
     published, HA "Start boost" button → 22F3 to the fan works
     end-to-end.
   - **HA restart button** (`button.<device>_restart`, `diagnostic`):
     publishes to `orconbridge/<slug>/restart`; `main._restart_process()`
     re-execs the process in place (`os.execv`, same PID — systemd not
     involved, `NRestarts` stays 0). Verified live 2026-08-28: press →
     ~1.7 s → fresh "Full bridge running". So Vincent never needs SSH to
     kick a wedged bridge. (Won't help if the process is fully dead — that
     still needs SSH, but a crash-loop → `failed` is a real fault anyway.)
8. **Activity log: split "sent" from "confirmed".** ✅ DONE, verified live
   2026-08-28. Every command the bridge issues logs `command_sent` (→ "signal
   sent to unit"), then fires an RQ read-back and logs `command_confirmed`
   (✓, with the unit's own words — e.g. "speed 3, high" / "…, 29 min
   remaining") or `command_unconfirmed` (⚠ "NO confirmation from unit after
   20 s"). Confirm probes: mode/boost → `RQ 31DA`; bypass → `RQ 2411 4B`;
   param write → `RQ 2411 <pid>`; filter reset → `RQ 10D0`. `EVENT_TYPES`
   reworked (`command_sent`/`command_confirmed`/`command_unconfirmed`,
   `mode_changed`, `bypass_changed`, `bridge_restart` — dropped `mode_set`
   /`bypass_set`/`boost_start`/`filter_reset`); update any HA automation that
   keyed on the old names. CLI `--send`/`--boost` also RQ afterwards and
   print what the unit reports.
   - **Note on the "confirmed" line during an active boost:** it shows the
     fan's real `fan_info`, so `Ventilation → low` while a boost is running
     confirms as *"speed 3 temporary override"* — correct, not a bug (the
     22F1 doesn't cancel a live 22F3 override).
9. **Boost visible in status with a countdown.** ✅ DONE 2026-08-28.
   `binary_sensor` **`boost_active`** (`device_class: running`, at-a-glance
   yes/no) + `sensor` **`boost_ends_at`** (`device_class: timestamp` = HA
   renders a live "in 24 min" countdown, no updates needed). `discovery.
   _update_boost(remaining_mins)` drives both from every 31DA; both retained,
   `expire_after: 300` + an empty-payload clear on boost end. Kept fresh by a
   new **`STATUS_POLL_SECONDS`** loop (default 60 s) in `main.run_full_bridge`
   that RQs 31DA on a timer — also un-stales the other 31DA sensors (temps,
   airflow, fan %, bypass pos), which the fan otherwise broadcasts only
   sparsely. `--send`/`--boost` CLI now print "until ~HH:MM" too.
10. **Airflow amount + imbalance on the dashboard.** ✅ DONE 2026-08-28.
   The fan reports real m³/h in 31DA (`supply_flow` / `exhaust_flow` — e.g.
   boost = 139 supply / 118 exhaust). New `sensor` **`airflow_imbalance`**
   (supply − exhaust, signed m³/h) + `binary_sensor`
   **`airflow_imbalance_alert`** (`problem`, diagnostic). This unit runs a
   *deliberate* per-mode supply/exhaust offset (params 3D–44 differ), so the
   alert only trips on a GROSS mismatch — `discovery._IMBALANCE_FLAG_ABS`
   (45 m³/h) / `_FRAC` (35 % of mean) / `_MIN_FLOW` (30) — a failed fan or
   blocked duct, not the normal ~15–20 % offset. Dashboard: new "Airflow"
   glance (supply / exhaust / imbalance) + imbalance on the airflow history
   graph + the alert in Diagnostics.

11. **Gateway watchdog (USB reset of a silent RAMSES_ESP).** ✅ DONE 2026-12-26.
   Incident: 2026-11-28 03:37 a Wi-Fi AP rebooted; the ESP (firmware
   0.4.9) dropped off MQTT and **never reconnected for a month** while still
   powered — the bridge kept RQ'ing into the void, HA showed stale values.
   Root cause = 0.4.9 doesn't retry Wi-Fi after a disconnect (fixed upstream
   in v0.5.3, issues #27/#47). Even healthy, 0.4.9 reconnected 8–13×/day
   ("session taken over" in mosquitto).
   **Firmware: stick is on 0.4.9 — DON'T go to v0.5.3.** Tried 2026-12-26:
   v0.5.3 fixed Wi-Fi reconnect but its **radio RX stalls** within ~10 min
   (upstream #48/#50, open; triggered by bursts of host requests — our 15×
   `RQ 2411` poll). MQTT stays "online", rx goes silent. Rolled back to
   0.4.9 the same evening; the watchdog covers 0.4.9's Wi-Fi bug. Revisit
   when a *non-prerelease* after v0.5.3 ships (v0.5.3-testd/-teste
   reportedly fix the stall). OTA over USB console: `ota version vX.Y.Z` +
   `ota start` (lines end `\r`; downloads the release's `ramses_esp.bin`
   from GitHub; keeps NVS Wi-Fi/MQTT config). Stop `orcon-bridge` first.
   The stick is plugged into the **Pi's USB** (`/dev/ttyACM0`, ESP32-S3
   USB-JTAG/serial, by-id path in `.env.example`). Merely *opening* that
   serial port hard-resets it (`rst:0x15 USB_UART_CHIP_RESET`) — so reading
   its console destroys the state you wanted to look at.
   `src/gateway_watchdog.py`: every rx frame (incl. echoes of our 60 s
   `RQ 31DA`) feeds it; after `GATEWAY_WATCHDOG_MINUTES` (15) of silence it
   pulses RTS over USB, logs a WARNING, then waits a full window before the
   next attempt (never a tight loop). Vincent's call: no logger, no HA
   sensor — "I'll notice when it's broken".

## Style / conventions

- Keep `commands.py`'s known-good frames as plain, well-commented string
  templates — don't abstract them into cleverness until there are enough
  of them to justify it.
- Prefer reading `ramses_rf`'s own source for message-code parsing over
  reverse-engineering byte offsets from scratch; only hand-roll a parser
  for a code once you've confirmed `ramses_rf` doesn't already expose it
  cleanly.
- No secrets in code — MQTT broker has no auth currently, but leave room
  for a username/password in config in case that changes later.

192.168.1.221:1883 = HA + MQTT broker (LAN renumbered 2026-08-30, was
10.74.1.122; Pi's own deployed `.env` uses `MQTT_HOST=localhost` so the
systemd service on the Pi was unaffected — only the Mac dev `.env`,
`.env.example`, `main.py`'s fallback default, and the SSH alias `orcon-pi`
needed the new IP. If MQTT/HA ever move off this Pi, `localhost` on the
service would need to change too.)