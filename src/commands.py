"""
Known-good raw RAMSES-II frames, reverse-engineered and confirmed working
against this specific Orcon HRC unit. See CLAUDE.md for the full table and
provenance.

Frame shape: " <verb> --- <from_id> <to_id> --:------ <code> <len> <payload>"
Sender is always the bound remote (REMOTE_ID), never the gateway (GATEWAY_ID)
— the fan ignores commands from an unrecognized sender.
"""

import struct
from dataclasses import dataclass


@dataclass(frozen=True)
class RawCommand:
    verb: str  # " I" or " W"
    code: str
    payload: str

    def build(self, from_id: str, to_id: str) -> str:
        length = f"{len(self.payload) // 2:03d}"
        return f" {self.verb.strip()} --- {from_id} {to_id} --:------ {self.code} {length} {self.payload}"


# Fan speed / mode (code 22F1) — permanent mode set.
#
# Payload is "00 <index> <max>", max byte 04, index 0..4 (ramses_rf's "itho"
# scheme). Index->speed CONFIRMED 2026-08-27 by 31DA `fan_info` read-back:
#
#   000004  index 0  off                   -> fan_info "off"            CONFIRMED
#   000104  index 1  away / idle           -> fan_info "away", fans 0%  CONFIRMED
#   000204  index 2  low                   -> fan_info "speed 1"        CONFIRMED
#   000304  index 3  medium                -> fan_info "speed 2, medium" CONFIRMED
#   000404  index 4  high                  -> fan_info "speed 3, high"  CONFIRMED
#
# CLAUDE.md's old "00 <index> 07" table was wrong: the fan keys off the
# index byte and ignores the max byte, so "000307" = index 3 = MEDIUM, not
# high. That's why an earlier `--send high` only reached medium.
#
# There is NO "auto" command on the wire. The 15RF remote's auto positions
# (economisch / BuitenGewoonGoed) just send 000404 (== high) to kick the
# fan, then the REMOTE does the CO2 regulation itself and streams demand
# updates (31E0). The eco-vs-BGG setpoint lives in the remote, not in any
# frame. ramses_rf mislabels 000104 as "auto" — on this unit it's idle.
# The Stand 1/2/3 buttons send timed 22F3 boosts, not 22F1. The bridge uses
# permanent 22F1 on purpose (right for HA).
FAN_AWAY = RawCommand("I", "22F1", "000104")  # fan_info "away"; 000004 is "off"
FAN_OFF = RawCommand("I", "22F1", "000004")
FAN_LOW = RawCommand("I", "22F1", "000204")
FAN_MEDIUM = RawCommand("I", "22F1", "000304")
FAN_HIGH = RawCommand("I", "22F1", "000404")

# Bypass valve (code 22F7, write). Confirmed 2026-08-27: --send bypass_open
# moved 31DA bypass_position 0.0 -> 0.91.
BYPASS_OPEN = RawCommand("W", "22F7", "00C8EF")
BYPASS_CLOSE = RawCommand("W", "22F7", "0000EF")
BYPASS_AUTO = RawCommand("W", "22F7", "00FFEF")

# Filter counter (code 10D0).
#   RQ "0000"      -> RP "00 <rem_days> <life_days> <rem_pct> 0000"  (ramses_rf decodes)
#   W  "00FF"      -> reset the counter to full life (from ramses_rf source)
REQUEST_FILTER_STATUS = RawCommand("RQ", "10D0", "0000")
FILTER_RESET = RawCommand("W", "10D0", "00FF")

# Ask the fan for an immediate status frame. CONFIRMED 2026-08-28: the unit
# answers `RQ 31DA 00` with a full `RP 31DA` (fan_info, remaining_mins, fan
# speeds) within ~150 ms — used to confirm a command actually landed rather
# than waiting for the fan's own sparse broadcast.
REQUEST_STATUS = RawCommand("RQ", "31DA", "00")

# Timed boost / temporary override (code 22F3). Structure from live 15RF
# captures:  00 <unit> <count> <target> 04 04 04
#   unit   0x12 = count is minutes, 0x52 = count is hours  (bit 0x40 = hours)
#   count  1..255
#   target fan mode — SAME 0..4 index as 22F1 (0=off 1=away 2=low 3=medium
#          4=high), NOT the 0..3 "ORCON scheme". CONFIRMED live 2026-08-28 by
#          31DA fan_info read-back: target 2 -> "speed 1" (19%), 3 -> "speed 2"
#          (40%), 4 -> "speed 3, high" (100/85%). The earlier 0..3 mapping
#          sent "high" as byte 3 and the fan only went to medium.
# Observed from the remote: Stand 1 = 60min/low, Stand 2 = 13h/medium,
# Stand 3 = 60min/high. Hand-built durations still to be verified live.
_BOOST_TARGETS = {"away": 1, "low": 2, "medium": 3, "high": 4}


def build_boost(from_id: str, to_id: str, minutes: int, target: str = "high") -> str:
    if target not in _BOOST_TARGETS:
        raise ValueError(f"boost target must be one of {list(_BOOST_TARGETS)}")
    if 1 <= minutes <= 255:            # fits in a byte as minutes (like the remote)
        unit, count = 0x12, minutes
    elif minutes % 60 == 0 and minutes // 60 <= 255:
        unit, count = 0x52, minutes // 60
    else:
        raise ValueError("minutes must be 1..255, or a whole number of hours up to 255")
    payload = f"00{unit:02X}{count:02X}{_BOOST_TARGETS[target]:02X}040404"
    return f" I --- {from_id} {to_id} --:------ 22F3 007 {payload}"


# Unit parameters (code 2411). ramses_rf ships a schema for the ones the
# Orcon/ClimaRad HRC exposes; we mirror the useful subset here. Each entry:
#   id  -> (description, min, max, precision/step, data_type, unit)
# Values on the wire are int32 = round(real_value / precision).
PARAMS: dict[str, tuple] = {
    "31": ("Filter change interval", 0, 1800, 30, "10", "days"),
    "3D": ("Away supply fan rate", 0.0, 0.4, 0.005, "0F", "%"),
    "3E": ("Away exhaust fan rate", 0.0, 0.4, 0.005, "90", "%"),
    "3F": ("Low supply fan rate", 0.0, 0.8, 0.005, "0F", "%"),
    "40": ("Low exhaust fan rate", 0.0, 0.8, 0.005, "0F", "%"),
    "41": ("Medium supply fan rate", 0.1, 1.0, 0.005, "0F", "%"),
    "42": ("Medium exhaust fan rate", 0.1, 1.0, 0.005, "0F", "%"),
    "43": ("High supply fan rate", 0.1, 1.0, 0.005, "0F", "%"),
    "44": ("High exhaust fan rate", 0.1, 1.0, 0.005, "0F", "%"),
    "4B": ("Bypass valve (0=auto,1=open,2=closed)", 0, 2, 1, "00", ""),
    "4E": ("Moisture scenario (0=medium,1=high)", 0, 1, 1, "00", ""),
    "52": ("Sensor sensitivity", 0, 25.0, 0.1, "01", "%"),
    "54": ("Moisture sensor overrun", 15, 60, 1, "00", "min"),
    "75": ("Comfort temperature", 0.0, 30.0, 0.01, "92", "°C"),
    "95": ("Boost fan rate", 0.0, 1.0, 0.005, "0F", "%"),
}


def build_param_read(from_id: str, to_id: str, param_id: str) -> str:
    """
    RQ a single 2411 parameter. Payload is "0000<PP>" (per ramses_rf's
    build_get_fan_param). Response is an RP 2411 that ramses_rf decodes.
    """
    return f" RQ --- {from_id} {to_id} --:------ 2411 003 0000{param_id.upper()}"


# 2411 payload layout for a W (write), big-endian, 23 bytes (from ramses_rf
# HvacFanParamPayload / build_set_fan_param):
#   00 | param_id(uint16) | 00 | data_type(uint8) | value(int32) |
#   min(int32) | max(int32) | precision(int32) | trailer(2 bytes)
# The int32s are the engineering value scaled per data_type; min/max/precision
# are echoed back from what the fan reported on the RQ. Trailer is 0x0001 for
# most types, 0x0032 for the "%" types (0F/01) — again copied from ramses_rf.
_2411_STRUCT = ">BHBBiiii2s"


def build_param_write(from_id: str, to_id: str, param_id: str, value: float) -> str:
    """
    Build a ``W 2411`` frame that sets unit parameter ``param_id`` (e.g. "75")
    to ``value`` in its engineering unit (°C for 75, a 0..100 percentage for
    the fan-rate params, a plain integer for the counters/enums).

    Ported from ``ramses_rf.commands.builders.hvac.build_set_fan_param`` — the
    per-data-type scaling and trailer bytes are its, not reverse-engineered
    here. NOT yet confirmed against a real captured W 2411: send it, then RQ
    the same param straight back and check the value took (``--set-param``
    does exactly this). See CLAUDE.md "Still to do" #5.
    """
    pid = param_id.strip().upper()
    if pid not in PARAMS:
        raise ValueError(f"unknown parameter {pid!r}; known: {list(PARAMS)}")
    desc, min_val, max_val, precision, data_type, unit = PARAMS[pid]

    if data_type == "01":            # sensitivity %, 0.1 % steps
        v, lo, hi = (round(float(x) / precision) for x in (value, min_val, max_val))
        prec_scaled = round(precision * 10)
        trailer = b"\x00\x32"
    elif data_type == "0F":          # fan rate; caller passes a percentage 0..100
        v = round((float(value) / 100.0) / precision)
        lo, hi = (round(float(x) / precision) for x in (min_val, max_val))
        prec_scaled = round(precision * 200)
        trailer = b"\x00\x32"
    elif data_type == "92":          # temperature °C, 0.01 °C steps
        v, lo, hi = (int(round(float(x) * 100)) for x in (value, min_val, max_val))
        prec_scaled = int(round(precision * 100))
        trailer = b"\x00\x01"
    elif data_type in ("00", "10", "20", "90"):  # days / minutes / enums / flags
        v, lo, hi = (int(round(float(x))) for x in (value, min_val, max_val))
        prec_scaled = 1
        trailer = b"\x00\x01"
    else:
        raise ValueError(f"parameter {pid}: unsupported data type {data_type!r}")

    if not lo <= v <= hi:
        raise ValueError(
            f"parameter {pid} ({desc}): {value} is outside "
            f"{min_val}..{max_val} {unit}".rstrip())

    payload = struct.pack(_2411_STRUCT, 0x00, int(pid, 16), 0x00,
                          int(data_type, 16), v, lo, hi, prec_scaled,
                          trailer).hex().upper()
    return f" W --- {from_id} {to_id} --:------ 2411 {len(payload) // 2:03d} {payload}"


KNOWN_COMMANDS = {
    "off": FAN_OFF,
    "away": FAN_AWAY,
    "low": FAN_LOW,
    "medium": FAN_MEDIUM,
    "high": FAN_HIGH,
    "bypass_open": BYPASS_OPEN,
    "bypass_close": BYPASS_CLOSE,
    "bypass_auto": BYPASS_AUTO,
    "filter_reset": FILTER_RESET,
}
