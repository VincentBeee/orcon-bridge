"""
Thin wrapper around paho-mqtt for talking to the RAMSES_ESP gateway's
MQTT topics. Deliberately dumb — no parsing here, just connect/subscribe/
publish plumbing. See parser.py for decoding rx payloads.
"""

import json
import logging
from typing import Callable

import paho.mqtt.client as mqtt

logger = logging.getLogger(__name__)


class RamsesMqttBridge:
    def __init__(self, host: str, port: int, gateway_id: str,
                 username: str | None = None, password: str | None = None):
        self.gateway_id = gateway_id
        self.rx_topic = f"RAMSES/GATEWAY/{gateway_id}/rx"
        self.tx_topic = f"RAMSES/GATEWAY/{gateway_id}/tx"
        self.presence_topic = f"RAMSES/GATEWAY/{gateway_id}"

        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if username:
            self._client.username_pw_set(username, password)

        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._on_rx_frame: Callable[[str, str], None] | None = None
        # extra (topic -> callback(topic, payload)) subscriptions, e.g. HA
        # command topics. Registered before connect(), (re)subscribed on connect.
        self._extra_subs: dict[str, Callable[[str, str], None]] = {}

        self._host = host
        self._port = port

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        logger.info("Connected to MQTT broker (%s)", reason_code)
        client.subscribe(self.rx_topic)
        client.subscribe(self.presence_topic)
        for topic in self._extra_subs:
            client.subscribe(topic)

    def _on_message(self, client, userdata, msg):
        if msg.topic == self.presence_topic:
            logger.info("Gateway presence: %s", msg.payload.decode())
            return
        if msg.topic == self.rx_topic:
            try:
                data = json.loads(msg.payload.decode())
            except json.JSONDecodeError:
                logger.warning("Non-JSON rx payload: %r", msg.payload)
                return
            frame = data.get("msg", "")
            ts = data.get("ts", "")
            if self._on_rx_frame:
                self._on_rx_frame(frame, ts)
            return
        cb = self._extra_subs.get(msg.topic)
        if cb:
            cb(msg.topic, msg.payload.decode())

    def on_rx_frame(self, callback: Callable[[str, str], None]) -> None:
        """Register a callback(frame: str, ts: str) for every received frame."""
        self._on_rx_frame = callback

    def subscribe(self, topic: str, callback: Callable[[str, str], None]) -> None:
        """Subscribe to an arbitrary topic; callback(topic, payload). Call
        before connect(), or it also subscribes live if already connected."""
        self._extra_subs[topic] = callback
        if self._client.is_connected():
            self._client.subscribe(topic)

    def publish(self, topic: str, payload: str, retain: bool = False) -> None:
        """Publish a raw (non-RAMSES) MQTT message, e.g. HA discovery / state."""
        self._client.publish(topic, payload, retain=retain)

    def send_frame(self, frame: str) -> None:
        """Publish a raw frame to the gateway's tx topic to transmit over RF."""
        payload = json.dumps({"msg": frame})
        logger.info("TX: %s", frame)
        self._client.publish(self.tx_topic, payload)

    def set_will(self, topic: str, payload: str) -> None:
        """Set the MQTT Last-Will (retained). Call before connect()."""
        self._client.will_set(topic, payload, retain=True)

    def connect(self) -> None:
        self._client.connect(self._host, self._port)

    def loop_forever(self) -> None:
        self._client.loop_forever()

    def loop_start(self) -> None:
        self._client.loop_start()

    def loop_stop(self) -> None:
        self._client.loop_stop()
