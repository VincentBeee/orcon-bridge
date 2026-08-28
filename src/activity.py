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
EVENT_TYPES = [
    "mode_set",        # we asked the fan to change speed
    "mode_changed",    # the fan's reported speed changed (incl. physical remote)
    "bypass_set",      # we asked the bypass to move
    "bypass_changed",  # the bypass mode (param 4B) changed
    "boost_start",     # we started a timed boost
    "filter_reset",    # we reset the filter counter
]

_HUMAN = {
    "mode_set": "Ventilation set to {mode}",
    "mode_changed": "Ventilation changed to {mode} (was {previous})",
    "bypass_set": "Bypass set to {mode}",
    "bypass_changed": "Bypass changed to {mode} (was {previous})",
    "boost_start": "Boost started: {minutes} min @ {target}",
    "filter_reset": "Filter counter reset",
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
