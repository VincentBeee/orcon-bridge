# orcon-bridge

Standalone Python service to read and control an Orcon HRC ventilation unit
over RAMSES-II RF, via a RAMSES_ESP MQTT gateway. Replaces `ramses_cc` for
control purposes (which has bugs — see `CLAUDE.md` for the full story).

**Read `CLAUDE.md` first** — it has the hardware IDs, known-good commands,
and step-by-step testing instructions.

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # adjust if your broker/IDs differ

# 1. Read-only first — confirms MQTT connectivity, no risk.
#    Filtered to our fan/remote; add --all to see the whole bus.
python src/main.py --read-only

# 2. Try a single known-safe command
python src/main.py --send high          # off|away|low|medium|high
python src/main.py --send bypass_auto   # bypass_open|bypass_close|bypass_auto
python src/main.py --boost 30           # timed 22F3 boost, 30 min @ high
python src/main.py --scan-params        # RQ every known 2411 unit parameter
python src/main.py --set-param 75:21.0  # write a 2411 param + read it back
                                       #   (75 = comfort temp °C; confirmed)

# 3. Run the full bridge (publishes to HA via MQTT discovery)
python src/main.py

# Clear all HA entities again (incl. any retired ones):
python src/main.py --remove-ha
```

The full bridge publishes, via HA MQTT Discovery: a `fan` entity for
ventilation (on/off + preset speeds `away/low/medium/high`; its more-info
popup also carries the live readings via `json_attributes_topic`), a
`select` for bypass, a boost duration `number` + start `button`, a filter
reset `button`, a **`Restart bridge` `button`** (re-execs the process — kick
a wedged bridge from the UI, no SSH), an `event` entity that logs each
command as `command_sent` → `command_confirmed` (with the unit's own
read-back) or `command_unconfirmed` if the fan stays silent, plus passive
mode/bypass changes — visible in the HA logbook, a **`Boost active`
binary_sensor + `Boost ends` timestamp** (HA shows a live countdown), an
**`Airflow imbalance`** sensor (supply − exhaust m³/h) + gross-imbalance
alert, sensors for all 31DA fields (temps, humidity, airflow, fan %, bypass
position, boost countdown) plus CO2 and filter days, 14 unit parameters as read-only
diagnostic sensors, and the **comfort temperature (param 75) as a writable
`number`** entity. Every numeric sensor carries `state_class` so HA keeps
long-term statistics.
The other parameter *writes* aren't wired to HA yet, but `--set-param
PP:VALUE` writes any one 2411 param from the CLI (encoding ported from
`ramses_rf`; RQ → W → RQ, prints before/after). Only param `75` is
live-verified so far; the rest share the encoder but aren't confirmed.

A ready-to-paste Lovelace dashboard and a Recorder retention policy live in
[`homeassistant/`](homeassistant/). The full bridge also writes a rolling
logfile (`LOG_FILE`, default `orcon-bridge.log`).

## Tests

```bash
pip install pytest
pytest tests/
```

(Unit tests only cover frame-building logic — no live hardware needed for
those. There is no automated test for actual RF communication; that's
manual, see `CLAUDE.md`.)

## Deploy

On the Pi it runs as a `systemd` service. Unit file and step-by-step
install / update / log instructions are in [`deploy/`](deploy/).
