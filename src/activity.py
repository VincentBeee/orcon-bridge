"""
Activity log for the Orcon bridge — a running record of *what the bridge did*
and *what the unit did on its own*: mode changes, bypass moves, boosts,
filter resets. (CLAUDE.md "Still to do" #3.)

Three independent sinks, all cheap:
  - Python logging  -> console + the rotating logfile main.py sets up
  - an MQTT JSON topic  orconbridge/<slug>/event  (retain=False; a stream,
    not a state to restore)
  - which discovery.py exposes as an HA `event` entity, so the entries show
    up in the HA logbook with no extra HA-side config.

Kept deliberately small: one class, one public method (`record`).
"""

import json
import logging
import time

logger = logging.getLogger("orcon.activity")

# Must stay in sync with the `event_types` list on the HA MQTT `event`
# entity (discovery.py). HA drops any payload whose event_type isn't here.
#
# Commands the bridge issues are logged in TWO steps so it's obvious when the
# unit ignored one (Vincent's ask): `command_sent` when the RF frame goes
# out, then `command_confirmed` (with what the fan reported back) or
# `command_unconfirmed` if no read-back arrives before the timeout.
EVENT_TYPES = [
    "command_sent",         # RF frame transmitted (what we asked for)
    "command_confirmed",    # the unit's read-back matched / came through
    "command_unconfirmed",  # no read-back from the unit before the timeout
    "mode_changed",         # the fan's reported speed changed on its own (incl. physical remote)
    "bypass_changed",       # the bypass mode (param 4B) changed on its own
    "bridge_restart",       # the bridge was asked to restart (from HA)
]

_HUMAN = {
    "command_sent": "→ {command} — signal sent to unit",
    "command_confirmed": "✓ {command} — unit confirmed: {detail}",
    "command_unconfirmed": "⚠ {command} — NO confirmation from unit after {timeout}s",
    "mode_changed": "Ventilation changed to {mode} (was {previous})",
    "bypass_changed": "Bypass changed to {mode} (was {previous})",
    "bridge_restart": "Bridge restart requested from Home Assistant",
}


class ActivityLog:
    def __init__(self, bridge, base_topic: str):
        self._bridge = bridge
        self._topic = f"{base_topic}/event"

    def record(self, event_type: str, **fields) -> None:
        """Log one activity entry to all sinks. `fields` become both message
        template values and MQTT/HA event attributes."""
        if event_type not in EVENT_TYPES:
            logger.warning("unknown activity event_type %r", event_type)
            return
        try:
            human = _HUMAN.get(event_type, event_type).format(**fields)
        except (KeyError, IndexError):
            human = event_type
        logger.info("%s", human)
        payload = {
            "event_type": event_type,
            "message": human,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            **fields,
        }
        self._bridge.publish(self._topic, json.dumps(payload), retain=False)
