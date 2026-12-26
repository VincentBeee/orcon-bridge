"""
Gateway watchdog: hard-reset the RAMSES_ESP stick over USB when it goes silent.

Why: on 2026-11-28 a Wi-Fi access point rebooted, the ESP (firmware 0.4.9)
dropped off MQTT and never reconnected — for a month — while still powered
over the Pi's USB. The bridge kept sending RQs into the void. A USB reset
brought it straight back.

How: the bridge RQs 31DA every STATUS_POLL_SECONDS, and the gateway echoes
every frame it transmits on its rx topic, so a healthy gateway produces rx
traffic at least once a minute. If no rx frame arrives for `silence_seconds`,
we open the stick's USB serial port and pulse RTS (esptool-style hard reset;
on the ESP32-S3 USB-JTAG/serial merely opening the port already resets it).
After a reset we wait a full silence window again before the next attempt,
so a truly dead stick gets reset at most once per window, never in a loop.
"""

import logging
import threading
import time
from typing import Callable

logger = logging.getLogger(__name__)


def reset_esp_over_usb(port: str) -> None:
    """Hard-reset an ESP32 on `port` via RTS (EN). Raises on failure."""
    import serial  # pyserial; imported lazily so tests/CLI don't need the port

    s = serial.Serial()
    s.port = port
    s.baudrate = 115200
    s.dtr = False
    s.rts = False
    s.open()
    try:
        s.rts = True
        time.sleep(0.2)
        s.rts = False
    finally:
        s.close()


class GatewayWatchdog:
    def __init__(self, serial_port: str, silence_seconds: float,
                 reset_fn: Callable[[str], None] = reset_esp_over_usb,
                 clock: Callable[[], float] = time.monotonic,
                 check_interval: float = 30.0):
        self.serial_port = serial_port
        self.silence_seconds = silence_seconds
        self._reset_fn = reset_fn
        self._clock = clock
        self._check_interval = check_interval
        self._last_rx = clock()
        self._resets = 0

    def feed(self) -> None:
        """Call on every rx frame from the gateway."""
        if self._resets:
            logger.warning("Gateway watchdog: rx traffic is back after %d reset(s).",
                           self._resets)
            self._resets = 0
        self._last_rx = self._clock()

    def check(self) -> bool:
        """Reset the stick if it has been silent too long. Returns True if a
        reset was attempted. Called periodically by the background thread."""
        silent = self._clock() - self._last_rx
        if silent < self.silence_seconds:
            return False
        self._resets += 1
        logger.warning("Gateway watchdog: no rx from gateway for %.0f min — "
                       "resetting ESP on %s (attempt %d).",
                       silent / 60, self.serial_port, self._resets)
        try:
            self._reset_fn(self.serial_port)
            logger.warning("Gateway watchdog: reset sent.")
        except Exception:
            logger.exception("Gateway watchdog: USB reset failed")
        # Give it a full window to come back before trying again.
        self._last_rx = self._clock()
        return True

    def start(self) -> None:
        def loop() -> None:
            while True:
                time.sleep(self._check_interval)
                self.check()

        threading.Thread(target=loop, daemon=True, name="gateway-watchdog").start()
        logger.info("Gateway watchdog armed: reset %s after %.0f min without rx.",
                    self.serial_port, self.silence_seconds / 60)
