"""
Entrypoint. See CLAUDE.md "How Vincent will test this" before running
anything other than --read-only.

Usage:
    python src/main.py --read-only        # subscribe + print only, never sends
    python src/main.py --send high        # send one known command and exit
    python src/main.py                    # full bridge: read + HA discovery
"""

import argparse
import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(__file__))

from mqtt_bridge import RamsesMqttBridge  # noqa: E402
from parser import (  # noqa: E402
    decode_frame, split_frame, CODE_NAMES,
    PAYLOADS_AVAILABLE, payloads_import_error,
)
from commands import (  # noqa: E402
    KNOWN_COMMANDS, PARAMS, REQUEST_STATUS,
    build_boost, build_param_read, build_param_write,
)
from discovery import HaDiscoveryPublisher  # noqa: E402
from activity import ActivityLog  # noqa: E402
from gateway_watchdog import GatewayWatchdog  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def load_config() -> dict:
    load_dotenv()
    return {
        "mqtt_host": os.environ.get("MQTT_HOST", "192.168.1.221"),
        "mqtt_port": int(os.environ.get("MQTT_PORT", "1883")),
        "mqtt_username": os.environ.get("MQTT_USERNAME") or None,
        "mqtt_password": os.environ.get("MQTT_PASSWORD") or None,
        "gateway_id": os.environ.get("GATEWAY_ID", "18:153896"),
        "fan_id": os.environ.get("FAN_ID", "32:153651"),
        "remote_id": os.environ.get("REMOTE_ID", "37:014452"),
        "ha_discovery_prefix": os.environ.get("HA_DISCOVERY_PREFIX", "homeassistant"),
        # RQ 31DA this often to keep the live 31DA sensors (temps, airflow,
        # fan %, bypass position, boost countdown) fresh — the fan broadcasts
        # them only sparsely on its own. 0 disables (rely on broadcasts).
        "status_poll_seconds": int(os.environ.get("STATUS_POLL_SECONDS", "60")),
        "log_file": os.environ.get("LOG_FILE", "orcon-bridge.log"),
        "log_max_bytes": int(os.environ.get("LOG_MAX_BYTES", str(1_000_000))),
        "log_backups": int(os.environ.get("LOG_BACKUPS", "5")),
        # USB-reset the RAMSES_ESP stick (plugged into this Pi) when no rx
        # frame arrives for this many minutes. 0 or empty port disables.
        "gateway_serial": os.environ.get(
            "GATEWAY_SERIAL",
            "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_98:A3:16:E6:59:28-if00"),
        "gateway_watchdog_minutes": float(os.environ.get("GATEWAY_WATCHDOG_MINUTES", "15")),
    }


def add_file_logging(cfg: dict) -> None:
    """Attach a rolling logfile alongside the console output. Holds the
    activity log (mode/bypass/boost changes) plus everything else — see
    CLAUDE.md "Still to do" #3. Disabled with LOG_FILE= (empty)."""
    path = cfg["log_file"]
    if not path:
        return
    handler = RotatingFileHandler(path, maxBytes=cfg["log_max_bytes"],
                                  backupCount=cfg["log_backups"])
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.getLogger().addHandler(handler)
    logger.info("Logging to %s (%d x %d bytes)",
                path, cfg["log_backups"], cfg["log_max_bytes"])


def _activity_for(cfg: dict, bridge) -> ActivityLog:
    return ActivityLog(bridge, f"orconbridge/{cfg['fan_id'].replace(':', '_')}")


def _probe_and_report(cfg: dict, bridge, label: str, wait: float = 4.0) -> None:
    """After a one-shot command: RQ the fan's status and report what it says
    back, as a log line + a command_confirmed / command_unconfirmed activity
    entry. So `--send high` / `--boost` tell you whether the unit actually
    took the command, not just that a frame went out."""
    seen: dict = {}

    def on_frame(frame: str, _ts: str) -> None:
        f = split_frame(frame)
        if f and f.src == cfg["fan_id"] and f.code == "31DA":
            d = decode_frame(frame) or {}
            if d.get("fan_info"):
                seen["d"] = d

    bridge.on_rx_frame(on_frame)
    bridge.send_frame(REQUEST_STATUS.build(cfg["remote_id"], cfg["fan_id"]))
    deadline = time.time() + wait
    while time.time() < deadline and "d" not in seen:
        time.sleep(0.1)

    act = _activity_for(cfg, bridge)
    d = seen.get("d")
    if not d:
        logger.warning("NO confirmation from the unit — no 31DA came back. "
                       "The fan may have ignored the command.")
        act.record("command_unconfirmed", command=label, timeout=int(wait))
        return
    detail = d["fan_info"]
    if d.get("remaining_mins"):
        ends = time.strftime("%H:%M", time.localtime(time.time() + d["remaining_mins"] * 60))
        detail += f", {d['remaining_mins']} min remaining (until ~{ends})"
    if d.get("bypass_position") is not None:
        detail += f", bypass {round(d['bypass_position'] * 100)}%"
    logger.info("Unit confirms: %s", detail)
    act.record("command_confirmed", command=label, detail=detail)


def _require_payloads() -> None:
    """The bridge is useless without ramses_rf's decoders — refuse to run
    (loudly) rather than connect and publish nothing. See parser.py /
    requirements.txt for the piwheels-serves-a-broken-wheel case."""
    if PAYLOADS_AVAILABLE:
        return
    logger.critical("ramses_rf payload decoders are NOT importable (%s). Every "
                    "frame would decode to nothing. Fix the install "
                    "(pip install -r requirements.txt) and restart. Aborting.",
                    payloads_import_error() or "unknown import error")
    sys.exit(1)


def run_read_only(cfg: dict, show_all: bool = False) -> None:
    _require_payloads()
    bridge = RamsesMqttBridge(cfg["mqtt_host"], cfg["mqtt_port"], cfg["gateway_id"],
                               cfg["mqtt_username"], cfg["mqtt_password"])

    # By default only show frames involving our fan or remote — the shared
    # RAMSES bus also carries a lot of unrelated boiler / OpenTherm / zone
    # chatter (incl. ramses_cc in HA polling). --all disables the filter.
    ours = {cfg["fan_id"], cfg["remote_id"]}

    def on_frame(frame: str, ts: str) -> None:
        f = split_frame(frame)
        if not show_all and not (f and ours & {f.src, f.dst}):
            return
        logger.info("RX %s | %s", ts, frame.strip())
        if f:
            logger.info("   %s %s  %s -> %s",
                        f.code, CODE_NAMES.get(f.code, "?"), f.src, f.dst)
        decoded = decode_frame(frame)
        if decoded:
            logger.info("   decoded: %s", decoded)

    bridge.on_rx_frame(on_frame)
    bridge.connect()
    logger.info("Read-only mode: subscribed, printing decoded frames. Ctrl+C to stop.")
    bridge.loop_forever()


def run_send_once(cfg: dict, command_name: str) -> None:
    if command_name not in KNOWN_COMMANDS:
        logger.error("Unknown command '%s'. Known: %s", command_name, list(KNOWN_COMMANDS))
        sys.exit(1)
    _require_payloads()

    bridge = RamsesMqttBridge(cfg["mqtt_host"], cfg["mqtt_port"], cfg["gateway_id"],
                               cfg["mqtt_username"], cfg["mqtt_password"])
    bridge.connect()
    bridge.loop_start()
    time.sleep(1)  # let the connection settle before publishing

    frame = KNOWN_COMMANDS[command_name].build(cfg["remote_id"], cfg["fan_id"])
    label = f"{command_name} (cli)"
    _activity_for(cfg, bridge).record("command_sent", command=label)
    bridge.send_frame(frame)
    logger.info("Sent '%s' (%s).", command_name, frame.strip())

    if command_name in ("off", "away", "low", "medium", "high") \
            or command_name.startswith("bypass_"):
        _probe_and_report(cfg, bridge, label)
    else:
        logger.info("Confirm via a follow-up --read-only run — see CLAUDE.md.")

    time.sleep(0.5)
    bridge.loop_stop()


def run_boost(cfg: dict, spec: str) -> None:
    """--boost 30 or --boost 30:high  (minutes[:target])"""
    _require_payloads()
    minutes, _, target = spec.partition(":")
    target = target or "high"
    frame = build_boost(cfg["remote_id"], cfg["fan_id"], int(minutes), target)

    bridge = RamsesMqttBridge(cfg["mqtt_host"], cfg["mqtt_port"], cfg["gateway_id"],
                               cfg["mqtt_username"], cfg["mqtt_password"])
    bridge.connect()
    bridge.loop_start()
    time.sleep(1)
    label = f"Boost {minutes} min @ {target} (cli)"
    _activity_for(cfg, bridge).record("command_sent", command=label)
    bridge.send_frame(frame)
    logger.info("Sent boost (%s).", frame.strip())
    _probe_and_report(cfg, bridge, label)
    time.sleep(0.5)
    bridge.loop_stop()


def run_scan_params(cfg: dict) -> None:
    """RQ every known 2411 parameter and print the decoded RP. Read-only / safe."""
    _require_payloads()
    bridge = RamsesMqttBridge(cfg["mqtt_host"], cfg["mqtt_port"], cfg["gateway_id"],
                               cfg["mqtt_username"], cfg["mqtt_password"])

    def on_frame(frame: str, ts: str) -> None:
        f = split_frame(frame)
        if not f or f.code != "2411" or f.verb not in ("RP", "I"):
            return
        decoded = decode_frame(frame) or {}
        logger.info("param %s: %s", decoded.get("parameter", "?"), decoded)

    bridge.on_rx_frame(on_frame)
    bridge.connect()
    bridge.loop_start()
    time.sleep(1)
    for pid in PARAMS:
        bridge.send_frame(build_param_read(cfg["remote_id"], cfg["fan_id"], pid))
        time.sleep(1.0)
    time.sleep(2)
    bridge.loop_stop()
    logger.info("Scan done. Paste the 'param ...' lines back.")


def run_set_param(cfg: dict, spec: str) -> None:
    """--set-param PP:VALUE  (e.g. --set-param 75:21.0)

    EXPERIMENTAL — the W 2411 encoding is ported from ramses_rf but not yet
    confirmed against a real capture (CLAUDE.md "Still to do" #5). This RQs
    the param, writes it, RQs it again, and reports whether it took. Comfort
    temperature (75) is the safe one to try first: benign, known range,
    reversible by just writing it again.
    """
    pid, _, raw = spec.partition(":")
    pid = pid.strip().upper()
    if not raw:
        logger.error("usage: --set-param PP:VALUE, e.g. --set-param 75:21.0")
        sys.exit(1)
    if pid not in PARAMS:
        logger.error("unknown parameter %s. Known: %s", pid, list(PARAMS))
        sys.exit(1)
    target = float(raw)
    _require_payloads()
    desc, _min, _max, precision, _dtype, unit = PARAMS[pid]

    try:
        frame = build_param_write(cfg["remote_id"], cfg["fan_id"], pid, target)
    except ValueError as err:
        logger.error("%s", err)
        sys.exit(1)

    bridge = RamsesMqttBridge(cfg["mqtt_host"], cfg["mqtt_port"], cfg["gateway_id"],
                               cfg["mqtt_username"], cfg["mqtt_password"])
    seen: dict[str, float | None] = {}

    def on_frame(rx: str, ts: str) -> None:
        f = split_frame(rx)
        if not f or f.code != "2411" or f.verb != "RP" or f.src != cfg["fan_id"]:
            return
        d = decode_frame(rx) or {}
        if str(d.get("parameter", "")).upper() == pid:
            seen["value"] = d.get("value")
            logger.info("   RP param %s: value=%s (min=%s max=%s precision=%s)",
                        pid, d.get("value"), d.get("min_value"),
                        d.get("max_value"), d.get("precision"))

    bridge.on_rx_frame(on_frame)
    bridge.connect()
    bridge.loop_start()
    time.sleep(1)

    logger.info("Param %s (%s): reading current value...", pid, desc)
    bridge.send_frame(build_param_read(cfg["remote_id"], cfg["fan_id"], pid))
    time.sleep(2.5)
    before = seen.get("value")

    if before is not None and abs(float(before) - target) <= (precision or 0.5):
        logger.error("Param %s is already ~%s %s. Pick a different --set-param "
                     "value so the read-back actually proves something.",
                     pid, before, unit)
        bridge.loop_stop()
        sys.exit(1)

    logger.info("Writing param %s = %s %s  via  %s",
                pid, target, unit, frame.strip())
    seen.pop("value", None)
    bridge.send_frame(frame)
    time.sleep(3)

    logger.info("Reading param %s back...", pid)
    bridge.send_frame(build_param_read(cfg["remote_id"], cfg["fan_id"], pid))
    time.sleep(2.5)
    after = seen.get("value")
    bridge.loop_stop()

    logger.info("RESULT param %s (%s): before=%s  target=%s  after=%s %s",
                pid, desc, before, target, after, unit)
    if after is None:
        logger.warning("No RP came back after the write. The fan likely ignored "
                       "the W 2411 — a plain REM may not be allowed to write "
                       "params (the Orcon app / a display unit may be required).")
    elif before is not None and abs(float(after) - float(before)) < (precision or 1) / 2:
        logger.warning("FAIL: value did not move (before == after). Encoding is "
                       "wrong, or the fan rejected the write.")
    else:
        logger.info("CHANGED: %s -> %s. Param writes work from this remote. "
                    "Verify it stuck with `--scan-params`, then we can wire the "
                    "params as writable HA `number` entities.", before, after)


def run_remove_ha(cfg: dict) -> None:
    """Clear every retained HA discovery config this bridge publishes (plus
    retired ones), so HA removes the entities. Safe to re-run; start the
    full bridge again to recreate them."""
    bridge = RamsesMqttBridge(cfg["mqtt_host"], cfg["mqtt_port"], cfg["gateway_id"],
                               cfg["mqtt_username"], cfg["mqtt_password"])
    publisher = HaDiscoveryPublisher(bridge, cfg["ha_discovery_prefix"],
                                     cfg["fan_id"], cfg["remote_id"])
    bridge.connect()
    bridge.loop_start()
    time.sleep(1)
    topics = publisher.config_topics()
    publisher.remove_all()
    time.sleep(1)
    bridge.loop_stop()
    logger.info("Cleared %d retained discovery topics. HA should drop the "
                "'Orcon HRC' entities within a few seconds. Run "
                "`python src/main.py` to recreate them.", len(topics))


def _restart_process() -> None:
    """Re-exec ourselves in place (same PID, systemd not involved). Wired to
    the HA 'Restart bridge' button so a wedged bridge can be kicked without
    SSH. The small delay lets the 'offline' availability publish flush so HA
    visibly blips the entities unavailable -> available."""
    logger.warning("Restarting bridge now (re-exec %s %s)", sys.executable, sys.argv)

    def _boom() -> None:
        try:
            os.execv(sys.executable, [sys.executable, *sys.argv])
        except Exception:
            logger.exception("re-exec failed; exiting for systemd to restart")
            os._exit(1)

    t = threading.Timer(1.0, _boom)
    t.daemon = True
    t.start()


def run_full_bridge(cfg: dict) -> None:
    add_file_logging(cfg)
    _require_payloads()
    bridge = RamsesMqttBridge(cfg["mqtt_host"], cfg["mqtt_port"], cfg["gateway_id"],
                               cfg["mqtt_username"], cfg["mqtt_password"])
    bridge.set_will(f"orconbridge/{cfg['fan_id'].replace(':', '_')}/availability",
                    "offline")
    discovery = HaDiscoveryPublisher(bridge, cfg["ha_discovery_prefix"],
                                     cfg["fan_id"], cfg["remote_id"],
                                     _activity_for(cfg, bridge),
                                     on_restart=_restart_process)

    # Trust fan state only from the fan; CO2 (1298) comes from the remote.
    trusted = {cfg["fan_id"]: None, cfg["remote_id"]: {"1298"}}

    watchdog = None
    port, minutes = cfg["gateway_serial"], cfg["gateway_watchdog_minutes"]
    if port and minutes > 0:
        if os.path.exists(port):
            watchdog = GatewayWatchdog(port, minutes * 60)
        else:
            logger.warning("Gateway watchdog disabled: %s not found.", port)

    def on_frame(frame: str, ts: str) -> None:
        if watchdog:
            watchdog.feed()  # any rx (incl. echoes of our own RQs) = gateway alive
        f = split_frame(frame)
        if not f or f.src not in trusted:
            return
        allowed = trusted[f.src]
        if allowed is not None and f.code not in allowed:
            return
        decoded = decode_frame(frame)
        if decoded:
            discovery.on_decoded(f.code, f.src, decoded)

    def poll_loop() -> None:
        # The fan broadcasts 31D9/31DA on its own; the 2411 params it does
        # not, so we RQ them. They rarely change — refresh every 15 min.
        while True:
            for pid in PARAMS:
                bridge.send_frame(build_param_read(cfg["remote_id"], cfg["fan_id"], pid))
                time.sleep(1.0)
            time.sleep(900)

    def status_poll_loop() -> None:
        # Keep the 31DA-derived sensors (incl. the boost countdown) fresh —
        # the fan's own 31DA broadcasts are too sparse to rely on.
        interval = cfg["status_poll_seconds"]
        if interval <= 0:
            return
        while True:
            time.sleep(interval)
            bridge.send_frame(REQUEST_STATUS.build(cfg["remote_id"], cfg["fan_id"]))

    bridge.on_rx_frame(on_frame)
    bridge.connect()
    bridge.loop_start()
    time.sleep(1)
    discovery.setup_all()
    discovery.publish_online()
    bridge.send_frame(REQUEST_STATUS.build(cfg["remote_id"], cfg["fan_id"]))  # prime the sensors now
    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=status_poll_loop, daemon=True).start()
    if watchdog:
        watchdog.start()
    logger.info("Full bridge running: publishing state to HA via MQTT discovery.")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.loop_stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-only", action="store_true",
                         help="Subscribe and print decoded frames only, never send.")
    parser.add_argument("--all", action="store_true",
                         help="With --read-only: show every frame, not just our fan/remote.")
    parser.add_argument("--send", metavar="COMMAND",
                         help=f"Send one known command and exit. Options: {list(KNOWN_COMMANDS)}")
    parser.add_argument("--boost", metavar="MIN[:TARGET]",
                         help="Send a timed 22F3 boost, e.g. --boost 30 or --boost 30:high.")
    parser.add_argument("--scan-params", action="store_true",
                         help="RQ every known 2411 unit parameter and print the results.")
    parser.add_argument("--set-param", metavar="PP:VALUE",
                         help="EXPERIMENTAL: write a 2411 param, then read it back "
                              "to check it took. E.g. --set-param 75:21.0 (comfort °C).")
    parser.add_argument("--remove-ha", action="store_true",
                         help="Delete all retained HA discovery configs (incl. retired "
                              "entities) and exit. Re-run without flags to recreate.")
    args = parser.parse_args()

    cfg = load_config()

    if args.read_only:
        run_read_only(cfg, show_all=args.all)
    elif args.send:
        run_send_once(cfg, args.send)
    elif args.boost:
        run_boost(cfg, args.boost)
    elif args.remove_ha:
        run_remove_ha(cfg)
    elif args.scan_params:
        run_scan_params(cfg)
    elif args.set_param:
        run_set_param(cfg, args.set_param)
    else:
        run_full_bridge(cfg)


if __name__ == "__main__":
    main()
