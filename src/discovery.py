"""
Home Assistant MQTT Discovery for the Orcon bridge.

Publishes retained discovery configs so HA auto-creates entities (no custom
integration), subscribes to the HA command topics, and turns decoded RAMSES
frames into state-topic updates.

  discovery config : <prefix>/<component>/orcon_<slug>/<obj>/config   (retained)
  state            : orconbridge/<slug>/<key>
  command (HA->us) : orconbridge/<slug>/<key>/set
  activity stream  : orconbridge/<slug>/event   (JSON, -> HA `event` entity)

Every command the bridge issues is logged twice on the activity stream:
`command_sent` when the RF frame goes out, then `command_confirmed` (with
what the unit reported back — the bridge fires an RQ straight after) or
`command_unconfirmed` if nothing comes back before `_CONFIRM_TIMEOUT`, so an
ignored command is obvious. A `Restart bridge` button (-> on_restart hook in
main.py) lets HA kick the process without SSH.

The ventilation control is a real HA `fan` entity (on/off + preset speeds),
not a `select` — one control that HA renders as a fan card and drives by
voice. Live readings ride along on `orconbridge/<slug>/fan/attributes`
(json_attributes_topic) so the fan's more-info popup is useful on its own.
Every numeric sensor carries `state_class` so HA keeps long-term statistics
(CLAUDE.md "Still to do" #3). A `climate` mirror was tried for the round
thermostat card and dropped — see _LEGACY_ENTITY_OBJECTS.

Needs HA >= 2023.8 for the MQTT `event` platform.
See https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery
"""

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from activity import EVENT_TYPES, ActivityLog
from commands import (
    KNOWN_COMMANDS,
    PARAMS,
    FILTER_RESET,
    REQUEST_FILTER_STATUS,
    REQUEST_STATUS,
    build_boost,
    build_param_read,
    build_param_write,
)

logger = logging.getLogger(__name__)

FAN_MODES = ["off", "away", "low", "medium", "high"]
FAN_PRESETS = ["away", "low", "medium", "high"]  # "off" is the fan's off state
BYPASS_MODES = ["auto", "open", "closed"]
_BYPASS_CMD = {"auto": "bypass_auto", "open": "bypass_open", "closed": "bypass_close"}
_BYPASS_BY_PARAM = {0: "auto", 1: "open", 2: "closed"}

# Airflow imbalance (supply − exhaust, m³/h). An HRV should move roughly
# equal air both ways. This unit runs a *deliberate* per-mode offset (the
# supply/exhaust fan-rate params 3D–44 differ — e.g. boost is 100 % supply /
# 85 % exhaust ≈ +21 m³/h), so the `airflow_imbalance_alert` binary only
# trips on a GROSS mismatch — a failed fan, a blocked duct, one filter far
# more clogged than the other — not that normal offset. Tune if it nags.
_IMBALANCE_FLAG_ABS = 45.0    # m³/h
_IMBALANCE_FLAG_FRAC = 0.35   # of the mean of supply & exhaust
_IMBALANCE_MIN_FLOW = 30.0    # below this the unit is basically off — don't flag

# 31DA fields we surface as sensors:
#   key -> (name, unit, device_class, icon, display_precision, scale)
# scale multiplies the ramses_rf value before publish (fractions -> %).
_SENSORS_31DA = {
    "indoor_temp":      ("Indoor temperature",  "°C",   "temperature", "mdi:home-thermometer",         1,    1),
    "outdoor_temp":     ("Outdoor temperature", "°C",   "temperature", "mdi:sun-thermometer",          1,    1),
    "supply_temp":      ("Supply temperature",  "°C",   "temperature", "mdi:thermometer-chevron-up",   1,    1),
    "exhaust_temp":     ("Exhaust temperature", "°C",   "temperature", "mdi:thermometer-chevron-down", 1,    1),
    "indoor_humidity":  ("Indoor humidity",     "%",    "humidity",    "mdi:water-percent",            0,  100),
    "outdoor_humidity": ("Outdoor humidity",    "%",    "humidity",    "mdi:water-percent",            0,  100),
    "bypass_position":  ("Bypass position",     "%",    None,          "mdi:valve",                    0,  100),
    "supply_fan_speed": ("Supply fan",          "%",    None,          "mdi:fan",                      0,  100),
    "exhaust_fan_speed":("Exhaust fan",         "%",    None,          "mdi:fan",                      0,  100),
    "supply_flow":      ("Supply airflow",      "m³/h", None,          "mdi:weather-windy",            0,    1),
    "exhaust_flow":     ("Exhaust airflow",     "m³/h", None,          "mdi:weather-windy",            0,    1),
    "remaining_mins":   ("Boost remaining",     "min",  "duration",    "mdi:timer-sand",               0,    1),
    "fan_info":         ("Fan status",          None,   None,          "mdi:information-outline",    None,    1),
}
# 0F/90 param types come off ramses_rf as a 0..1 fraction; show them as %.
_PCT_PARAM_TYPES = {"0F", "90"}

# 2411 params exposed as writable HA `number` entities rather than read-only
# sensors. Only params whose W 2411 encoding is live-verified belong here
# (see CLAUDE.md "Still to do" #5). `75` = comfort temperature (dtype 92, °C),
# confirmed 2026-08-27. The rest stay read-only until each datatype branch is
# verified and the min/max/precision byte-splice is done.
_WRITABLE_PARAMS = {"75"}

# 31DA state-key -> attribute name on the fan entity. These ride along in
# `json_attributes_topic` so the entity's more-info popup (e.g. the auto
# "Home" view card) shows the useful readings without opening the full
# dashboard.
_ATTR_KEYS_31DA = {
    "indoor_temp": "indoor_temperature",
    "outdoor_temp": "outdoor_temperature",
    "supply_temp": "supply_temperature",
    "exhaust_temp": "exhaust_temperature",
    "indoor_humidity": "indoor_humidity",
    "outdoor_humidity": "outdoor_humidity",
    "bypass_position": "bypass_position",
    "supply_fan_speed": "supply_fan",
    "exhaust_fan_speed": "exhaust_fan",
    "supply_flow": "supply_airflow",
    "exhaust_flow": "exhaust_airflow",
    "remaining_mins": "boost_remaining",
    "fan_info": "fan_status",
}

# (component, object) for every entity setup_all() creates. Kept in sync
# with setup_all() by test_discovery.test_entity_registry_matches_setup.
# Used by remove_all() / `--remove-ha` to clear the retained configs.
_ENTITY_OBJECTS = [
    ("fan", "fan"),
    ("select", "bypass"),
    ("number", "boost_minutes"),
    ("button", "boost_start"),
    ("button", "filter_reset"),
    ("button", "restart"),
    ("event", "activity"),
    ("sensor", "co2"),
    ("sensor", "filter_days"),
    ("sensor", "mode"),
    ("sensor", "boost_ends_at"),
    ("sensor", "airflow_imbalance"),
    ("binary_sensor", "filter_dirty"),
    ("binary_sensor", "fault"),
    ("binary_sensor", "boost_active"),
    ("binary_sensor", "airflow_imbalance_alert"),
    *[("sensor", key) for key in _SENSORS_31DA],
    *[("number" if pid in _WRITABLE_PARAMS else "sensor", f"param_{pid}")
      for pid in PARAMS],
]

# Entities we used to publish under a different component — `--remove-ha`
# clears these orphaned retained configs too. An entity that changed
# component (e.g. param 75 sensor -> number) leaves its old config retained
# on the broker; HA keeps showing the stale entity until it's cleared.
_LEGACY_ENTITY_OBJECTS = [
    ("select", "mode"),      # replaced by the `fan` entity (2026-08)
    ("climate", "climate"),  # tried the thermostat-ring look, dropped it —
                             # one `fan` entity + its attributes popup (2026-08)
    *[("sensor", f"param_{pid}") for pid in _WRITABLE_PARAMS],  # now `number`s
]


class HaDiscoveryPublisher:
    # How long to wait for the unit's read-back before logging a command as
    # unconfirmed. The fan answers RQ 31DA / RQ 2411 in well under a second;
    # 20 s is slack for RF retries + a busy bus.
    _CONFIRM_TIMEOUT = 20

    def __init__(self, bridge, prefix: str, fan_id: str, remote_id: str,
                 activity: ActivityLog | None = None, on_restart=None):
        self._bridge = bridge
        self.prefix = prefix
        self.fan_id = fan_id
        self.remote_id = remote_id
        self.slug = fan_id.replace(":", "_")
        self.base = f"orconbridge/{self.slug}"
        self.avail_topic = f"{self.base}/availability"
        self._boost_minutes = 30
        self._last_mode: str | None = None    # for mode-change activity entries
        self._last_preset: str | None = None  # restore target when HA toggles "on"
        self._last_bypass: str | None = None
        self._attrs: dict = {}                 # -> fan json_attributes_topic
        self._activity = activity or ActivityLog(bridge, self.base)
        self._on_restart = on_restart
        # One in-flight command awaiting the unit's read-back:
        #   (label, predicate(code, decoded) -> detail str | None)
        self._pending: tuple | None = None
        self._pending_timer: threading.Timer | None = None
        self._pending_lock = threading.Lock()

        self._device = {
            "identifiers": [f"orcon_{self.slug}"],
            "name": "Orcon HRC",
            "manufacturer": "Orcon",
            "model": "HRC (RAMSES-II)",
        }

    # ---- discovery config publishing -------------------------------------

    def _cfg(self, component: str, obj: str, config: dict) -> None:
        topic = f"{self.prefix}/{component}/orcon_{self.slug}/{obj}/config"
        base = {
            "device": self._device,
            "availability_topic": self.avail_topic,
            "unique_id": f"orcon_{self.slug}_{obj}",
            "object_id": f"orcon_{obj}",
        }
        self._bridge.publish(topic, json.dumps({**base, **config}), retain=True)

    def config_topics(self, include_legacy: bool = True) -> list[str]:
        objs = list(_ENTITY_OBJECTS)
        if include_legacy:
            objs += _LEGACY_ENTITY_OBJECTS
        return [f"{self.prefix}/{comp}/orcon_{self.slug}/{obj}/config"
                for comp, obj in objs]

    def remove_all(self, include_legacy: bool = True) -> None:
        """Delete every retained discovery config (current + legacy) by
        publishing an empty retained payload. HA then drops the entities."""
        for topic in self.config_topics(include_legacy):
            self._bridge.publish(topic, "", retain=True)
        self._bridge.publish(self.avail_topic, "offline", retain=True)

    def setup_all(self) -> None:
        self._bridge.publish(self.avail_topic, "online", retain=True)

        # --- ventilation control: one HA `fan` entity (on/off + preset
        # speeds). The live readings ride along on json_attributes_topic so
        # the entity's more-info popup is useful without a dashboard.
        self._cfg("fan", "fan", {
            "name": "Ventilation",
            "state_topic": f"{self.base}/fan/state",
            "command_topic": f"{self.base}/fan/set",
            "preset_mode_state_topic": f"{self.base}/fan/preset",
            "preset_mode_command_topic": f"{self.base}/fan/preset/set",
            "preset_modes": FAN_PRESETS,
            "json_attributes_topic": f"{self.base}/fan/attributes",
            "icon": "mdi:hvac",
        })
        self._cfg("select", "bypass", {
            "name": "Bypass",
            "state_topic": f"{self.base}/bypass",
            "command_topic": f"{self.base}/bypass/set",
            "options": BYPASS_MODES,
            "icon": "mdi:valve",
        })
        self._cfg("number", "boost_minutes", {
            "name": "Boost duration",
            "state_topic": f"{self.base}/boost_minutes",
            "command_topic": f"{self.base}/boost_minutes/set",
            "min": 5, "max": 720, "step": 5,
            "unit_of_measurement": "min",
            "icon": "mdi:timer-cog-outline",
        })
        self._cfg("button", "boost_start", {
            "name": "Start boost",
            "command_topic": f"{self.base}/boost_start",
            "icon": "mdi:fan-plus",
        })
        self._cfg("button", "filter_reset", {
            "name": "Reset filter counter",
            "command_topic": f"{self.base}/filter_reset",
            "entity_category": "config",
            "icon": "mdi:air-filter",
        })
        # Kick the bridge from the HA UI when it's misbehaving, so Vincent
        # doesn't have to SSH in. The process re-execs itself (see main.py
        # on_restart) — systemd isn't involved.
        self._cfg("button", "restart", {
            "name": "Restart bridge",
            "command_topic": f"{self.base}/restart",
            "entity_category": "diagnostic",
            "device_class": "restart",
            "icon": "mdi:restart",
        })

        # --- activity / logbook -----------------------------------------
        self._cfg("event", "activity", {
            "name": "Activity",
            "state_topic": f"{self.base}/event",
            "event_types": EVENT_TYPES,
            "entity_category": "diagnostic",
            "icon": "mdi:history",
        })

        # --- sensors ---------------------------------------------------
        for key, (name, unit, dev_cls, icon, prec, _scale) in _SENSORS_31DA.items():
            cfg = {"name": name, "state_topic": f"{self.base}/{key}", "icon": icon}
            if unit:
                cfg["unit_of_measurement"] = unit
            if dev_cls:
                cfg["device_class"] = dev_cls
            if prec is not None:
                cfg["suggested_display_precision"] = prec
            if key == "fan_info":
                cfg["entity_category"] = "diagnostic"   # free-text, not a metric
            else:
                cfg["state_class"] = "measurement"       # keep long-term stats
            self._cfg("sensor", key, cfg)

        # CO2 comes only from the remote's occasional 1298 broadcast (the fan
        # has no CO2 sensor — CLAUDE.md #4). State is published retained so it
        # survives a bridge/HA restart; expire_after marks it unavailable if
        # the remote genuinely goes quiet. 3 h is a conservative guess — the
        # real broadcast interval is still unverified (#4); tighten once known.
        self._cfg("sensor", "co2", {
            "name": "CO₂ (from remote)",
            "state_topic": f"{self.base}/co2",
            "unit_of_measurement": "ppm",
            "device_class": "carbon_dioxide",
            "state_class": "measurement",
            "expire_after": 10800,
            "icon": "mdi:molecule-co2",
        })
        # filter_days is refreshed by the ~15 min param poll; retained + a
        # 1 h expiry (≈4 missed polls) so a restart shows the last value.
        self._cfg("sensor", "filter_days", {
            "name": "Filter days remaining",
            "state_topic": f"{self.base}/filter_days",
            "unit_of_measurement": "d",
            "device_class": "duration",
            "state_class": "measurement",
            "expire_after": 3600,
            "icon": "mdi:air-filter",
        })
        self._cfg("sensor", "mode", {
            "name": "Ventilation mode",
            "state_topic": f"{self.base}/mode",
            "entity_category": "diagnostic",
            "icon": "mdi:fan",
        })
        # Timed-boost visibility. `Boost active` is the at-a-glance yes/no;
        # `Boost ends` is a `timestamp` sensor, which HA renders as a live
        # "in 24 minutes" countdown with no further updates needed. Both are
        # refreshed by the STATUS_POLL_SECONDS RQ 31DA loop; expire_after
        # ends the countdown if the fan goes silent (or the boost is over).
        self._cfg("binary_sensor", "boost_active", {
            "name": "Boost active",
            "state_topic": f"{self.base}/boost_active",
            "payload_on": "ON", "payload_off": "OFF",
            "device_class": "running",
            "expire_after": 300,
            "icon": "mdi:fan-plus",
        })
        self._cfg("sensor", "boost_ends_at", {
            "name": "Boost ends",
            "state_topic": f"{self.base}/boost_ends_at",
            "device_class": "timestamp",
            "expire_after": 300,
            "icon": "mdi:timer-sand",
        })
        # Supply − exhaust airflow. 0 = balanced; + = more supply (slight
        # over-pressure), − = more extract (under-pressure). See the
        # _IMBALANCE_* note above for what the alert flags.
        self._cfg("sensor", "airflow_imbalance", {
            "name": "Airflow imbalance",
            "state_topic": f"{self.base}/airflow_imbalance",
            "unit_of_measurement": "m³/h",
            "state_class": "measurement",
            "suggested_display_precision": 1,
            "icon": "mdi:scale-unbalanced",
        })
        self._cfg("binary_sensor", "airflow_imbalance_alert", {
            "name": "Airflow imbalance alert",
            "state_topic": f"{self.base}/airflow_imbalance_alert",
            "payload_on": "1", "payload_off": "0",
            "device_class": "problem",
            "entity_category": "diagnostic",
            "icon": "mdi:scale-unbalanced",
        })
        self._cfg("binary_sensor", "filter_dirty", {
            "name": "Filter dirty",
            "state_topic": f"{self.base}/filter_dirty",
            "payload_on": "1", "payload_off": "0",
            "device_class": "problem",
            "entity_category": "diagnostic",
        })
        self._cfg("binary_sensor", "fault", {
            "name": "Fault",
            "state_topic": f"{self.base}/fault",
            "payload_on": "1", "payload_off": "0",
            "device_class": "problem",
            "entity_category": "diagnostic",
        })

        # Unit parameters. Read-only diagnostic sensors, except the ones in
        # _WRITABLE_PARAMS (verified W 2411) which become `number` entities.
        # Numeric read-only ones get state_class for long-term statistics.
        for pid, (desc, mn, mx, _step, dtype, unit) in PARAMS.items():
            if pid in _WRITABLE_PARAMS:
                cfg = {
                    "name": f"{desc} (param {pid})",
                    "state_topic": f"{self.base}/param/{pid}",
                    "command_topic": f"{self.base}/param/{pid}/set",
                    "min": mn, "max": mx,
                    "step": 0.5 if dtype == "92" else _step,
                    "mode": "box",
                    "entity_category": "config",
                    "icon": "mdi:home-thermometer",
                }
                if unit:
                    cfg["unit_of_measurement"] = unit
                if dtype == "92":
                    cfg["device_class"] = "temperature"
                self._cfg("number", f"param_{pid}", cfg)
                continue
            cfg = {
                "name": f"{desc} (param {pid})",
                "state_topic": f"{self.base}/param/{pid}",
                "entity_category": "diagnostic",
                "icon": "mdi:tune-variant",
            }
            if unit:
                cfg["unit_of_measurement"] = unit
                cfg["state_class"] = "measurement"
            self._cfg("sensor", f"param_{pid}", cfg)

        self._subscribe_commands()

    # ---- HA -> us : command topics -------------------------------------

    def _subscribe_commands(self) -> None:
        b, base = self._bridge, self.base
        b.subscribe(f"{base}/fan/set", self._on_fan_onoff_cmd)
        b.subscribe(f"{base}/fan/preset/set", self._on_fan_preset_cmd)
        b.subscribe(f"{base}/bypass/set", self._on_bypass_cmd)
        b.subscribe(f"{base}/boost_minutes/set", self._on_boost_minutes_cmd)
        b.subscribe(f"{base}/boost_start", self._on_boost_start_cmd)
        b.subscribe(f"{base}/filter_reset", self._on_filter_reset_cmd)
        b.subscribe(f"{base}/restart", self._on_restart_cmd)
        for pid in _WRITABLE_PARAMS:
            b.subscribe(f"{base}/param/{pid}/set", self._on_param_write_cmd)

    def _send(self, cmd) -> None:
        self._bridge.send_frame(cmd.build(self.remote_id, self.fan_id))

    # ---- command -> "sent" / "confirmed" / "unconfirmed" -----------------

    def _expect(self, label: str, probe: str | None, want, timeout: float | None = None):
        """Log `label` as sent, fire `probe` (an RQ that pulls the unit's
        read-back), and arm a timer. `want(code, decoded)` returns a detail
        string once a frame proves the command landed, else None. If no frame
        satisfies it before `timeout`, the command is logged as unconfirmed.
        Vincent's ask: make an ignored command obvious."""
        with self._pending_lock:
            if self._pending_timer is not None:
                self._pending_timer.cancel()
            self._pending = (label, want)
            t = threading.Timer(timeout or self._CONFIRM_TIMEOUT,
                                self._confirmation_timeout, args=(label,))
            t.daemon = True
            self._pending_timer = t
            t.start()
        self._activity.record("command_sent", command=label)
        if probe:
            self._bridge.send_frame(probe)

    def _note_confirmation(self, code: str, decoded: dict) -> None:
        """Called for every decoded fan frame — resolves a pending command."""
        with self._pending_lock:
            if self._pending is None:
                return
            label, want = self._pending
            try:
                detail = want(code, decoded)
            except Exception:  # a predicate must never break frame routing
                detail = None
            if detail is None:
                return
            if self._pending_timer is not None:
                self._pending_timer.cancel()
            self._pending = None
            self._pending_timer = None
        self._activity.record("command_confirmed", command=label, detail=str(detail))

    def _confirmation_timeout(self, label: str) -> None:
        with self._pending_lock:
            if self._pending is None or self._pending[0] != label:
                return
            self._pending = None
            self._pending_timer = None
        self._activity.record("command_unconfirmed", command=label,
                              timeout=int(self._CONFIRM_TIMEOUT))

    @staticmethod
    def _want_fan_info(code: str, d: dict):
        return d.get("fan_info") if code == "31DA" and d.get("fan_info") else None

    @staticmethod
    def _want_boost(code: str, d: dict):
        if code == "31DA" and d.get("remaining_mins"):
            return f"{d.get('fan_info') or 'override'}, {d['remaining_mins']} min remaining"
        return None

    @staticmethod
    def _want_param(pid: str, unit: str):
        def _w(code: str, d: dict):
            if code == "2411" and str(d.get("parameter", "")).upper() == pid.upper():
                return f"{d.get('value')} {unit}".strip()
            return None
        return _w

    # ---- HA -> us : command handlers ----------------------------------

    def _on_fan_onoff_cmd(self, _topic: str, payload: str) -> None:
        on = payload.strip().upper() in ("ON", "1", "TRUE")
        if on:
            if self._last_mode not in (None, "off"):
                return  # already running; a preset change comes separately
            mode = self._last_preset or "low"
        else:
            mode = "off"
        logger.info("HA -> fan %s (-> %s)", payload.strip(), mode)
        self._send(KNOWN_COMMANDS[mode])
        self._expect(f"Ventilation → {mode}",
                     REQUEST_STATUS.build(self.remote_id, self.fan_id),
                     self._want_fan_info)

    def _on_fan_preset_cmd(self, _topic: str, payload: str) -> None:
        mode = payload.strip().lower()
        if mode not in FAN_PRESETS:
            logger.warning("Ignoring unknown ventilation preset %r", payload)
            return
        logger.info("HA -> set ventilation preset: %s", mode)
        self._last_preset = mode
        self._send(KNOWN_COMMANDS[mode])
        self._expect(f"Ventilation → {mode}",
                     REQUEST_STATUS.build(self.remote_id, self.fan_id),
                     self._want_fan_info)

    def _on_bypass_cmd(self, _topic: str, payload: str) -> None:
        mode = payload.strip().lower()
        if mode not in _BYPASS_CMD:
            logger.warning("Ignoring unknown bypass mode %r", payload)
            return
        logger.info("HA -> set bypass: %s", mode)
        self._send(KNOWN_COMMANDS[_BYPASS_CMD[mode]])
        self._last_bypass = mode
        self.publish_state("bypass", mode)  # optimistic; param 4B confirms below
        self._attrs["bypass_mode"] = mode
        self._publish_attrs()
        def _want_bypass(code: str, d: dict):
            if code == "2411" and str(d.get("parameter", "")).upper() == "4B":
                return _BYPASS_BY_PARAM.get(d.get("value"), d.get("value"))
            return None

        self._expect(f"Bypass → {mode}",
                     build_param_read(self.remote_id, self.fan_id, "4B"), _want_bypass)

    def _on_boost_minutes_cmd(self, _topic: str, payload: str) -> None:
        try:
            self._boost_minutes = int(float(payload))
        except ValueError:
            return
        self._bridge.publish(f"{self.base}/boost_minutes", str(self._boost_minutes),
                             retain=True)

    def _on_boost_start_cmd(self, _topic: str, _payload: str) -> None:
        mins = self._boost_minutes
        logger.info("HA -> start boost: %s min @ high", mins)
        self._bridge.send_frame(
            build_boost(self.remote_id, self.fan_id, mins, "high"))
        self._expect(f"Boost {mins} min @ high",
                     REQUEST_STATUS.build(self.remote_id, self.fan_id),
                     self._want_boost)

    def _on_filter_reset_cmd(self, _topic: str, _payload: str) -> None:
        logger.info("HA -> reset filter counter")
        self._send(FILTER_RESET)

        def _want(code: str, d: dict):
            if code == "10D0" and d.get("remaining_days") is not None:
                return f"{d['remaining_days']} days remaining"
            return self._want_param("31", "days")(code, d)

        self._expect("Filter counter reset",
                     REQUEST_FILTER_STATUS.build(self.remote_id, self.fan_id), _want)

    def _on_restart_cmd(self, _topic: str, _payload: str) -> None:
        logger.warning("HA -> restart bridge requested")
        self._activity.record("bridge_restart", source="ha")
        self._bridge.publish(self.avail_topic, "offline", retain=True)
        if self._on_restart:
            self._on_restart()
        else:
            logger.warning("no restart hook wired; ignoring")

    def _on_param_write_cmd(self, topic: str, payload: str) -> None:
        # topic: orconbridge/<slug>/param/<pid>/set
        pid = topic.rsplit("/", 2)[1].upper()
        if pid not in _WRITABLE_PARAMS:
            return
        try:
            value = float(payload)
            frame = build_param_write(self.remote_id, self.fan_id, pid, value)
        except ValueError as err:
            logger.warning("HA -> param %s: rejected %r (%s)", pid, payload, err)
            return
        logger.info("HA -> write param %s = %s", pid, value)
        self._bridge.send_frame(frame)
        self.publish_state(f"param/{pid}", value)  # optimistic
        desc, _mn, _mx, _st, _dt, unit = PARAMS[pid]
        # The RQ read-back flows through on_decoded() -> republishes param/<pid>
        # from the fan, and satisfies the confirmation predicate.
        self._expect(f"{desc} (param {pid}) → {value}{unit}",
                     build_param_read(self.remote_id, self.fan_id, pid),
                     self._want_param(pid, unit))

    # ---- us -> HA : state from decoded RAMSES frames -------------------

    def publish_state(self, key: str, value, retain: bool = False) -> None:
        # retain=True for slow/sparse sources (CO2 from the remote, filter
        # days from the poll) so the value survives a restart instead of
        # going `unknown` until the next update. Fast 31DA fields stay
        # non-retained — the fan re-broadcasts them every few seconds.
        self._bridge.publish(f"{self.base}/{key}", str(value), retain=retain)

    def publish_online(self) -> None:
        self._bridge.publish(self.avail_topic, "online", retain=True)
        self._bridge.publish(f"{self.base}/boost_minutes", str(self._boost_minutes),
                             retain=True)

    def _set_mode(self, mode: str) -> None:
        """Publish ventilation state to the mode sensor + fan entity, and log
        an activity entry when it actually changes (catches the physical
        remote too)."""
        if mode not in FAN_MODES:
            return
        if mode != self._last_mode:
            if self._last_mode is not None:
                self._activity.record("mode_changed", mode=mode,
                                      previous=self._last_mode)
            self._last_mode = mode
        if mode != "off":
            self._last_preset = mode
        # Retained: the fan only reports its mode sparsely (31D9/22F1), so
        # without retain HA shows the fan entity `unknown` after a restart.
        self.publish_state("mode", mode, retain=True)
        self._bridge.publish(f"{self.base}/fan/state", "OFF" if mode == "off" else "ON",
                             retain=True)
        if mode != "off":
            self._bridge.publish(f"{self.base}/fan/preset", mode, retain=True)

    def _set_bypass(self, mode: str) -> None:
        if mode and mode != self._last_bypass:
            if self._last_bypass is not None:
                self._activity.record("bypass_changed", mode=mode,
                                      previous=self._last_bypass)
            self._last_bypass = mode
        if mode:
            self.publish_state("bypass", mode, retain=True)
            self._attrs["bypass_mode"] = mode
            self._publish_attrs()

    def _publish_attrs(self) -> None:
        """Push the accumulated readings to the fan entity's
        json_attributes_topic (retained, so the more-info popup is
        populated straight after an HA restart)."""
        if self._attrs:
            self._bridge.publish(f"{self.base}/fan/attributes",
                                 json.dumps(self._attrs), retain=True)

    def _update_boost(self, remaining_mins) -> None:
        """From a 31DA's `remaining_mins`: drive the `Boost active` binary
        sensor and the `Boost ends` timestamp (now + remaining), so the HA
        UI shows a live countdown. Both retained; on boost end the timestamp
        is set to unknown ("None")."""
        active = isinstance(remaining_mins, (int, float)) and remaining_mins > 0
        self.publish_state("boost_active", "ON" if active else "OFF", retain=True)
        self._attrs["boost_active"] = active
        if active:
            ends = datetime.now(timezone.utc) + timedelta(minutes=float(remaining_mins))
            iso = ends.isoformat(timespec="seconds")
            self.publish_state("boost_ends_at", iso, retain=True)
            self._attrs["boost_ends_at"] = iso
        else:
            # "None" = HA MQTT's explicit "unknown"; an empty payload is
            # rejected by a timestamp sensor ("Invalid state message ''").
            self._bridge.publish(f"{self.base}/boost_ends_at", "None", retain=True)
            self._attrs.pop("boost_ends_at", None)

    def _update_airflow_balance(self, supply, exhaust) -> None:
        """Publish supply−exhaust airflow (m³/h) and flag a gross imbalance."""
        if not (isinstance(supply, (int, float)) and isinstance(exhaust, (int, float))):
            return
        delta = round(supply - exhaust, 1)
        mean = (supply + exhaust) / 2
        self.publish_state("airflow_imbalance", delta)
        self._attrs["airflow_imbalance"] = delta
        flagged = mean >= _IMBALANCE_MIN_FLOW and (
            abs(delta) >= _IMBALANCE_FLAG_ABS
            or abs(delta) >= _IMBALANCE_FLAG_FRAC * mean)
        self.publish_state("airflow_imbalance_alert", "1" if flagged else "0")

    def on_decoded(self, code: str, src: str, decoded: dict) -> None:
        """Route one decoded frame's fields to state topics."""
        self._note_confirmation(code, decoded)

        if code == "22F1" and decoded.get("fan_mode"):
            self._set_mode(decoded["fan_mode"])

        elif code == "31D9":
            if "fan_mode" in decoded:
                self._set_mode(_fan_index_name(decoded["fan_mode"]))
            if "filter_dirty" in decoded:
                self.publish_state("filter_dirty", int(bool(decoded["filter_dirty"])))
            if "has_fault" in decoded:
                self.publish_state("fault", int(bool(decoded["has_fault"])))

        elif code == "31DA":
            for key, (_n, _u, _dc, _ic, _p, scale) in _SENSORS_31DA.items():
                if key not in decoded or decoded[key] is None:
                    continue
                val = decoded[key]
                if scale != 1 and isinstance(val, (int, float)):
                    val = round(val * scale, 1)
                self.publish_state(key, val)
                self._attrs[_ATTR_KEYS_31DA[key]] = val
            self._update_boost(decoded.get("remaining_mins"))
            self._update_airflow_balance(decoded.get("supply_flow"),
                                         decoded.get("exhaust_flow"))
            self._publish_attrs()
            # NB: the bypass *mode* select is driven by param 4B (auto/open/
            # closed) — position alone can't tell "auto" from "forced".

        elif code == "1298" and decoded.get("co2_level") is not None:
            self.publish_state("co2", decoded["co2_level"], retain=True)
            self._attrs["co2"] = decoded["co2_level"]
            self._publish_attrs()

        elif code == "10D0" and decoded.get("remaining_days") is not None:
            self.publish_state("filter_days", decoded["remaining_days"], retain=True)
            self._attrs["filter_days_remaining"] = decoded["remaining_days"]
            self._publish_attrs()

        elif code == "2411" and "value" in decoded:
            pid = decoded.get("parameter")
            if pid not in PARAMS:
                return
            val = decoded["value"]
            if PARAMS[pid][4] in _PCT_PARAM_TYPES and isinstance(val, (int, float)):
                val = round(val * 100, 1)
            self.publish_state(f"param/{pid}", val)
            if pid == "31":
                # param 31 is the configured filter *interval*, used as a
                # fallback for the "days remaining" sensor until a real 10D0
                # (remaining_days) arrives. Retained to match that path.
                self.publish_state("filter_days", decoded["value"], retain=True)
                self._attrs["filter_days_remaining"] = decoded["value"]
                self._publish_attrs()
            elif pid == "4B":  # authoritative bypass mode: 0=auto 1=open 2=closed
                self._set_bypass(_BYPASS_BY_PARAM.get(decoded["value"]))


def _fan_index_name(idx) -> str:
    return {"00": "off", "01": "away", "02": "low",
            "03": "medium", "04": "high"}.get(str(idx), str(idx))
