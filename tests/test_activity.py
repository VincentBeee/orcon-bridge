import json
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from activity import EVENT_TYPES, ActivityLog  # noqa: E402


class FakeBridge:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, retain=False):
        self.published.append((topic, payload, retain))


def test_record_publishes_json_event_unretained():
    b = FakeBridge()
    ActivityLog(b, "orconbridge/32_153651").record(
        "command_sent", command="Ventilation → high", source="ha")
    (topic, payload, retain), = b.published
    assert topic == "orconbridge/32_153651/event"
    assert retain is False
    data = json.loads(payload)
    assert data["event_type"] == "command_sent"
    assert data["command"] == "Ventilation → high"
    assert data["source"] == "ha"
    assert data["message"] == "→ Ventilation → high — signal sent to unit"
    assert "ts" in data


def test_confirmed_and_unconfirmed_templates():
    b = FakeBridge()
    a = ActivityLog(b, "orconbridge/x")
    a.record("command_confirmed", command="Boost 30 min @ high",
             detail="speed 3, high, 30 min remaining")
    a.record("command_unconfirmed", command="Boost 30 min @ high", timeout=20)
    msgs = [json.loads(p)["message"] for _t, p, _r in b.published]
    assert msgs[0] == "✓ Boost 30 min @ high — unit confirmed: speed 3, high, 30 min remaining"
    assert msgs[1] == "⚠ Boost 30 min @ high — NO confirmation from unit after 20s"


def test_unknown_event_type_is_dropped(caplog):
    b = FakeBridge()
    with caplog.at_level(logging.WARNING):
        ActivityLog(b, "orconbridge/x").record("frobnicate", foo=1)
    assert b.published == []
    assert "frobnicate" in caplog.text


def test_missing_template_field_falls_back_to_type_name():
    b = FakeBridge()
    ActivityLog(b, "orconbridge/x").record("command_sent")  # no `command` field
    assert json.loads(b.published[0][1])["message"] == "command_sent"


def test_human_templates_cover_every_event_type():
    from activity import _HUMAN
    assert set(_HUMAN) == set(EVENT_TYPES)
