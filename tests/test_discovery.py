import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from discovery import HaDiscoveryPublisher  # noqa: E402

FAN_ID = "32:153651"
REMOTE_ID = "37:014452"


class FakeBridge:
    def __init__(self):
        self.published = []          # (topic, payload, retain)
        self.subs = {}               # topic -> callback
        self.frames = []             # raw RAMSES frames "sent"

    def publish(self, topic, payload, retain=False):
        self.published.append((topic, payload, retain))

    def subscribe(self, topic, callback):
        self.subs[topic] = callback

    def send_frame(self, frame):
        self.frames.append(frame)


def make(on_restart=None):
    b = FakeBridge()
    d = HaDiscoveryPublisher(b, "homeassistant", FAN_ID, REMOTE_ID,
                             on_restart=on_restart)
    d.setup_all()
    return b, d


def _fire(b, d, topic, payload):
    """Invoke a command topic callback, then kill the confirmation timer so
    it doesn't linger past the test."""
    b.subs[topic](topic, payload)
    if d._pending_timer is not None:
        d._pending_timer.cancel()


def config_for(b, needle):
    """The parsed discovery config whose topic contains `needle`."""
    for topic, payload, _r in b.published:
        if topic.endswith("/config") and needle in topic:
            return json.loads(payload)
    raise AssertionError(f"no discovery config matching {needle!r}")


def events(b):
    """Parsed JSON activity events published to the event topic."""
    return [json.loads(p) for t, p, _r in b.published
            if t == "orconbridge/32_153651/event"]


def state(b):
    return {t: p for t, p, _r in b.published}


def test_setup_publishes_configs_and_subscribes_commands():
    b, _ = make()
    cfgs = [t for t, _p, _r in b.published if t.endswith("/config")]
    assert any("/fan/orcon_32_153651/fan/config" in t for t in cfgs)
    assert any("/select/orcon_32_153651/bypass/config" in t for t in cfgs)
    assert any("/button/orcon_32_153651/filter_reset/config" in t for t in cfgs)
    assert any("/button/orcon_32_153651/restart/config" in t for t in cfgs)
    assert any("/number/orcon_32_153651/param_75/config" in t for t in cfgs)
    assert any("/sensor/orcon_32_153651/param_31/config" in t for t in cfgs)
    assert any("/event/orcon_32_153651/activity/config" in t for t in cfgs)
    assert set(b.subs) == {
        "orconbridge/32_153651/fan/set",
        "orconbridge/32_153651/fan/preset/set",
        "orconbridge/32_153651/bypass/set",
        "orconbridge/32_153651/boost_minutes/set",
        "orconbridge/32_153651/boost_start",
        "orconbridge/32_153651/filter_reset",
        "orconbridge/32_153651/restart",
        "orconbridge/32_153651/param/75/set",
    }
    # every config must be valid JSON with a device block
    for topic, payload, retain in b.published:
        if topic.endswith("/config"):
            assert retain is True
            assert json.loads(payload)["device"]["identifiers"] == ["orcon_32_153651"]


def test_fan_entity_exposes_preset_speeds():
    b, _ = make()
    fan = config_for(b, "/fan/orcon_32_153651/fan/config")
    assert fan["preset_modes"] == ["away", "low", "medium", "high"]
    assert fan["command_topic"] == "orconbridge/32_153651/fan/set"
    assert fan["preset_mode_command_topic"] == "orconbridge/32_153651/fan/preset/set"


def test_no_climate_entity_is_published():
    b, _ = make()
    cfgs = [t for t, _p, _r in b.published if t.endswith("/config")]
    assert not any("/climate/" in t for t in cfgs)


def test_fan_exposes_json_attributes_topic():
    b, _ = make()
    fan = config_for(b, "/fan/orcon_32_153651/fan/config")
    assert fan["json_attributes_topic"] == "orconbridge/32_153651/fan/attributes"


def test_decoded_frames_accumulate_into_attributes_blob():
    b, d = make()
    b.published.clear()
    d.on_decoded("31DA", FAN_ID, {"indoor_temp": 24.0, "indoor_humidity": 0.66,
                                  "supply_flow": 55.5, "co2_level": None})
    d.on_decoded("1298", FAN_ID, {"co2_level": 463})
    d.on_decoded("2411", FAN_ID, {"parameter": "4B", "value": 1})
    blobs = [json.loads(p) for t, p, _r in b.published
             if t == "orconbridge/32_153651/fan/attributes"]
    assert blobs, "no attributes published"
    latest = blobs[-1]
    assert latest["indoor_temperature"] == 24.0
    assert latest["indoor_humidity"] == 66.0
    assert latest["supply_airflow"] == 55.5
    assert latest["co2"] == 463
    assert latest["bypass_mode"] == "open"
    # published retained so the popup is filled after an HA restart
    assert all(r for t, p, r in b.published
               if t == "orconbridge/32_153651/fan/attributes")


def test_event_entity_declares_activity_types():
    b, _ = make()
    ev = config_for(b, "/event/orcon_32_153651/activity/config")
    assert "mode_changed" in ev["event_types"]
    assert {"command_sent", "command_confirmed", "command_unconfirmed"} <= set(ev["event_types"])
    assert ev["state_topic"] == "orconbridge/32_153651/event"


def test_every_numeric_sensor_carries_state_class():
    b, _ = make()
    for needle in ("supply_flow", "exhaust_flow", "bypass_position",
                   "supply_fan_speed", "indoor_temp", "co2", "filter_days",
                   "param_31"):
        cfg = config_for(b, f"/sensor/orcon_32_153651/{needle}/config")
        assert cfg.get("state_class") == "measurement", needle
    # free-text / enum-ish ones must NOT claim to be a measurement
    assert "state_class" not in config_for(b, "/sensor/orcon_32_153651/fan_info/config")
    assert "state_class" not in config_for(b, "/sensor/orcon_32_153651/param_4B/config")
    assert config_for(b, "/sensor/orcon_32_153651/fan_info/config")[
        "entity_category"] == "diagnostic"


def test_preset_command_sends_frame_then_status_probe_and_logs_sent():
    b, d = make()
    _fire(b, d, "orconbridge/32_153651/fan/preset/set", "high")
    assert b.frames[0] == " I --- 37:014452 32:153651 --:------ 22F1 003 000404"
    assert b.frames[1] == " RQ --- 37:014452 32:153651 --:------ 31DA 001 00"  # confirmation probe
    ev = events(b)[-1]
    assert ev["event_type"] == "command_sent"
    assert ev["command"] == "Ventilation → high"


def test_command_sent_then_confirmed_by_status_frame():
    b, d = make()
    _fire(b, d, "orconbridge/32_153651/fan/preset/set", "high")
    d.on_decoded("31DA", FAN_ID, {"fan_info": "speed 3, high"})
    conf = [e for e in events(b) if e["event_type"] == "command_confirmed"][-1]
    assert conf["command"] == "Ventilation → high"
    assert conf["detail"] == "speed 3, high"
    assert d._pending is None


def test_command_unconfirmed_when_unit_stays_silent():
    b, d = make()
    b.subs["orconbridge/32_153651/fan/preset/set"]("t", "high")
    label = d._pending[0]
    d._confirmation_timeout(label)          # simulate the timer firing
    unconf = [e for e in events(b) if e["event_type"] == "command_unconfirmed"][-1]
    assert unconf["command"] == "Ventilation → high"
    assert d._pending is None


def test_boost_target_high_is_index_4_and_confirms_on_remaining_mins():
    b, d = make()
    _fire(b, d, "orconbridge/32_153651/boost_start", "PRESS")
    assert b.frames[0] == " I --- 37:014452 32:153651 --:------ 22F3 007 00121E04040404"
    d.on_decoded("31DA", FAN_ID, {"fan_info": "speed 3 temporary override",
                                  "remaining_mins": 30})
    conf = [e for e in events(b) if e["event_type"] == "command_confirmed"][-1]
    assert "30 min remaining" in conf["detail"]


def test_restart_button_calls_hook_and_marks_offline():
    calls = []
    b, d = make(on_restart=lambda: calls.append(1))
    b.subs["orconbridge/32_153651/restart"]("t", "PRESS")
    assert calls == [1]
    assert ("orconbridge/32_153651/availability", "offline", True) in b.published
    assert events(b)[-1]["event_type"] == "bridge_restart"


def test_bad_preset_sends_nothing():
    b, _ = make()
    b.subs["orconbridge/32_153651/fan/preset/set"]("t", "ludicrous speed")
    assert b.frames == []


def test_fan_onoff_off_then_on():
    b, d = make()
    # each acting command sends the 22F1 frame then a 31DA confirmation probe
    _fire(b, d, "orconbridge/32_153651/fan/set", "OFF")
    assert b.frames[-2] == " I --- 37:014452 32:153651 --:------ 22F1 003 000004"
    # with no prior preset seen, "ON" falls back to low
    _fire(b, d, "orconbridge/32_153651/fan/set", "ON")
    assert b.frames[-2] == " I --- 37:014452 32:153651 --:------ 22F1 003 000204"
    # already running -> a second "ON" is a no-op
    d._last_mode = "low"
    n = len(b.frames)
    _fire(b, d, "orconbridge/32_153651/fan/set", "ON")
    assert len(b.frames) == n


def test_bypass_and_filter_reset_commands():
    b, d = make()
    _fire(b, d, "orconbridge/32_153651/bypass/set", "closed")
    _fire(b, d, "orconbridge/32_153651/filter_reset", "PRESS")
    assert b.frames == [
        " W --- 37:014452 32:153651 --:------ 22F7 003 0000EF",
        " RQ --- 37:014452 32:153651 --:------ 2411 003 00004B",   # confirm bypass via param 4B
        " W --- 37:014452 32:153651 --:------ 10D0 002 00FF",
        " RQ --- 37:014452 32:153651 --:------ 10D0 002 0000",     # confirm filter counter
    ]
    assert ("orconbridge/32_153651/bypass", "closed", False) in b.published
    cmds = [e["command"] for e in events(b) if e["event_type"] == "command_sent"]
    assert cmds == ["Bypass → closed", "Filter counter reset"]


def test_bypass_mode_state_comes_from_param_4b():
    b, d = make()
    b.published.clear()
    d.on_decoded("2411", FAN_ID, {"parameter": "4B", "value": 0})
    assert state(b)["orconbridge/32_153651/bypass"] == "auto"
    assert state(b)["orconbridge/32_153651/param/4B"] == "0"


def test_boost_minutes_then_start():
    b, d = make()
    b.subs["orconbridge/32_153651/boost_minutes/set"]("t", "45")
    _fire(b, d, "orconbridge/32_153651/boost_start", "PRESS")
    assert b.frames[0] == " I --- 37:014452 32:153651 --:------ 22F3 007 00122D04040404"
    assert b.frames[1] == " RQ --- 37:014452 32:153651 --:------ 31DA 001 00"
    ev = events(b)[-1]
    assert ev["event_type"] == "command_sent"
    assert ev["command"] == "Boost 45 min @ high"


def test_boost_active_and_end_time_from_remaining_mins():
    import datetime as _dt
    b, d = make()
    b.published.clear()
    d.on_decoded("31DA", FAN_ID, {"remaining_mins": 30, "indoor_temp": 22.0})
    s = state(b)
    assert s["orconbridge/32_153651/boost_active"] == "ON"
    ends = _dt.datetime.fromisoformat(s["orconbridge/32_153651/boost_ends_at"])
    secs = (ends - _dt.datetime.now(_dt.timezone.utc)).total_seconds()
    assert 30 * 60 - 90 < secs <= 30 * 60 + 5
    # both retained so a restart mid-boost still shows the countdown
    assert {r for t, _p, r in b.published
            if t.endswith(("/boost_active", "/boost_ends_at"))} == {True}


def test_boost_clears_when_no_remaining_mins():
    b, d = make()
    d.on_decoded("31DA", FAN_ID, {"remaining_mins": 30})   # boost on
    b.published.clear()
    d.on_decoded("31DA", FAN_ID, {"remaining_mins": None, "indoor_temp": 21.0})
    s = state(b)
    assert s["orconbridge/32_153651/boost_active"] == "OFF"
    assert s["orconbridge/32_153651/boost_ends_at"] == ""   # retained value cleared


def test_boost_visibility_configs():
    b, _ = make()
    ba = config_for(b, "/binary_sensor/orcon_32_153651/boost_active/config")
    assert ba["device_class"] == "running"
    be = config_for(b, "/sensor/orcon_32_153651/boost_ends_at/config")
    assert be["device_class"] == "timestamp"
    assert be["expire_after"] == 300


def test_airflow_imbalance_number_and_normal_offset_not_flagged():
    b, d = make()
    b.published.clear()
    # the unit's own designed boost offset: 139 supply / 118 exhaust
    d.on_decoded("31DA", FAN_ID, {"supply_flow": 139.0, "exhaust_flow": 118.0})
    s = state(b)
    assert s["orconbridge/32_153651/airflow_imbalance"] == "21.0"
    assert s["orconbridge/32_153651/airflow_imbalance_alert"] == "0"


def test_airflow_gross_imbalance_is_flagged():
    b, d = make()
    b.published.clear()
    d.on_decoded("31DA", FAN_ID, {"supply_flow": 140.0, "exhaust_flow": 60.0})
    assert state(b)["orconbridge/32_153651/airflow_imbalance"] == "80.0"
    assert state(b)["orconbridge/32_153651/airflow_imbalance_alert"] == "1"


def test_airflow_imbalance_not_flagged_when_unit_near_off():
    b, d = make()
    b.published.clear()
    d.on_decoded("31DA", FAN_ID, {"supply_flow": 12.0, "exhaust_flow": 2.0})  # tiny flows
    assert state(b)["orconbridge/32_153651/airflow_imbalance_alert"] == "0"


def test_airflow_imbalance_configs():
    b, _ = make()
    n = config_for(b, "/sensor/orcon_32_153651/airflow_imbalance/config")
    assert n["unit_of_measurement"] == "m³/h"
    assert n["state_class"] == "measurement"
    a = config_for(b, "/binary_sensor/orcon_32_153651/airflow_imbalance_alert/config")
    assert a["device_class"] == "problem"


def test_31da_decode_scales_and_publishes_state():
    b, d = make()
    b.published.clear()
    d.on_decoded("31DA", FAN_ID, {
        "indoor_temp": 24.06, "indoor_humidity": 0.66, "bypass_position": 1.0,
        "exhaust_fan_speed": 0.85, "supply_flow": 55.5, "fan_info": "speed 3, high",
        "co2_level": None,
    })
    s = state(b)
    assert s["orconbridge/32_153651/indoor_temp"] == "24.06"
    assert s["orconbridge/32_153651/indoor_humidity"] == "66.0"
    assert s["orconbridge/32_153651/bypass_position"] == "100.0"
    assert s["orconbridge/32_153651/exhaust_fan_speed"] == "85.0"


def test_param_75_is_a_writable_number_entity():
    b, _ = make()
    cfg = config_for(b, "/number/orcon_32_153651/param_75/config")
    assert cfg["command_topic"] == "orconbridge/32_153651/param/75/set"
    assert cfg["state_topic"] == "orconbridge/32_153651/param/75"
    assert (cfg["min"], cfg["max"], cfg["step"]) == (0.0, 30.0, 0.5)
    assert cfg["unit_of_measurement"] == "°C"
    assert cfg["device_class"] == "temperature"


def test_param_75_set_command_sends_w2411_and_reads_back():
    b, d = make()
    _fire(b, d, "orconbridge/32_153651/param/75/set", "21.5")
    assert b.frames == [
        " W --- 37:014452 32:153651 --:------ 2411 023 "
        "0000750092000008660000000000000BB8000000010001",
        " RQ --- 37:014452 32:153651 --:------ 2411 003 000075",
    ]
    assert ("orconbridge/32_153651/param/75", "21.5", False) in b.published
    assert events(b)[-1]["command"] == "Comfort temperature (param 75) → 21.5°C"


def test_param_75_set_rejects_out_of_range_without_sending():
    b, _ = make()
    b.subs["orconbridge/32_153651/param/75/set"](
        "orconbridge/32_153651/param/75/set", "45")
    assert b.frames == []


def test_param_decode_percent_scaling():
    b, d = make()
    b.published.clear()
    d.on_decoded("2411", FAN_ID, {"parameter": "3F", "value": 0.19})   # 0F type -> %
    d.on_decoded("2411", FAN_ID, {"parameter": "75", "value": 20.0})   # temp, as-is
    s = state(b)
    assert s["orconbridge/32_153651/param/3F"] == "19.0"
    assert s["orconbridge/32_153651/param/75"] == "20.0"


def test_co2_and_filter_days_configs_carry_expire_after():
    b, _ = make()
    assert config_for(b, "/sensor/orcon_32_153651/co2/config")["expire_after"] == 10800
    assert config_for(
        b, "/sensor/orcon_32_153651/filter_days/config")["expire_after"] == 3600


def test_sparse_sources_publish_state_retained():
    b, d = make()
    b.published.clear()
    d.on_decoded("1298", FAN_ID, {"co2_level": 512})
    d.on_decoded("10D0", FAN_ID, {"remaining_days": 174})
    d.on_decoded("2411", FAN_ID, {"parameter": "31", "value": 180})
    retained = {t: r for t, _p, r in b.published}
    assert retained["orconbridge/32_153651/co2"] is True
    assert retained["orconbridge/32_153651/filter_days"] is True
    # a fast 31DA field stays non-retained (fan re-broadcasts it constantly)
    d.on_decoded("31DA", FAN_ID, {"indoor_temp": 22.0})
    assert {r for t, _p, r in b.published
            if t == "orconbridge/32_153651/indoor_temp"} == {False}


def test_31d9_fan_index_maps_to_mode_and_fan_entity():
    b, d = make()
    b.published.clear()
    d.on_decoded("31D9", FAN_ID, {"fan_mode": "04", "filter_dirty": False,
                                  "has_fault": False})
    s = state(b)
    assert s["orconbridge/32_153651/mode"] == "high"
    assert s["orconbridge/32_153651/fan/state"] == "ON"
    assert s["orconbridge/32_153651/fan/preset"] == "high"
    assert s["orconbridge/32_153651/filter_dirty"] == "0"


def test_entity_registry_matches_setup():
    """_ENTITY_OBJECTS must list exactly what setup_all() publishes, so
    --remove-ha clears every config."""
    from discovery import HaDiscoveryPublisher as H
    b, d = make()
    published = {t for t, _p, _r in b.published if t.endswith("/config")}
    assert published == set(d.config_topics(include_legacy=False))


def test_remove_all_clears_configs_with_empty_retained_payload():
    b, d = make()
    b.published.clear()
    d.remove_all()
    cleared = {t for t, p, r in b.published if t.endswith("/config")}
    assert cleared == set(d.config_topics(include_legacy=True))
    assert "homeassistant/select/orcon_32_153651/mode/config" in cleared  # legacy
    for t, p, r in b.published:
        if t.endswith("/config"):
            assert p == "" and r is True
    assert ("orconbridge/32_153651/availability", "offline", True) in b.published


def test_observed_mode_change_records_activity_but_first_sighting_does_not():
    b, d = make()
    d.on_decoded("22F1", FAN_ID, {"fan_mode": "low"})    # first sighting
    assert [e for e in events(b) if e["event_type"] == "mode_changed"] == []
    d.on_decoded("22F1", FAN_ID, {"fan_mode": "high"})   # real change
    changed = [e for e in events(b) if e["event_type"] == "mode_changed"][-1]
    assert changed["mode"] == "high" and changed["previous"] == "low"
