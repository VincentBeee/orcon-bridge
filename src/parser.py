"""
Decodes raw RAMSES frames into structured values.

The ramses_rf spike is done (0.60.1): its per-code payload decoders are
exposed cleanly and do NOT need the Gateway/transport stack running. Given a
code and the raw hex payload:

    from ramses_rf.payloads import PAYLOAD_REGISTRY
    cls = PAYLOAD_REGISTRY.get("31DA")          # -> HvacVentilationStatePayload
    cls.from_bytes(bytes.fromhex(payload)).to_dict()

That's what `decode_frame()` below does, for every code ramses_rf knows
(22F1 fan mode, 22F3 boost, 22F7 bypass, 31D9/31DA status, 10D0 filter,
3EF0, 1FD4, ...). `parse_frame()` stays as the small stable dict contract
that main.py / discovery.py consume; it now sources fan_mode from ramses_rf
instead of a hand-rolled byte map. Only hand-roll a code here if ramses_rf
genuinely doesn't cover it.

Note on 22F1: the trailing byte is a *scheme* selector. `...07` = ramses_rf's
"orcon" scheme (00=away,01=low,02=medium,03=high — matches CLAUDE.md's
table), `...04` = its "itho" scheme (00=off,01=auto,02=low,03=medium,
04=high). The physical remote in this house sends the `...04` dialect; the
fan accepts both.
"""

from dataclasses import dataclass

try:  # keep import failures from taking the whole bridge down
    from ramses_rf.payloads import PAYLOAD_REGISTRY as _PAYLOADS
except Exception as _err:  # pragma: no cover
    _PAYLOADS = None
    _IMPORT_ERROR = _err
else:
    _IMPORT_ERROR = None

# True once ramses_rf's payload decoders are importable. When False, every
# decode_frame() returns None and the bridge is effectively blind — callers
# should refuse to run rather than publish nothing. (Seen in the wild: a
# broken ramses_rf wheel from piwheels.org — see requirements.txt.)
PAYLOADS_AVAILABLE = _PAYLOADS is not None


def payloads_import_error() -> str:
    return "" if _IMPORT_ERROR is None else f"{type(_IMPORT_ERROR).__name__}: {_IMPORT_ERROR}"

_NO_ADDR = "--:------"
_VERBS = {"I", "W", "RQ", "RP"}

# Human-readable names for the codes we see on this unit, for --read-only
# output. The actual field decode comes from ramses_rf (see decode_frame).
CODE_NAMES = {
    "22F1": "fan mode",
    "22F3": "fan boost / timer",
    "22F7": "bypass position",
    "31D9": "fan status",
    "31DA": "fan status (extended)",
    "31E0": "vent demand",
    "10D0": "filter days remaining",
    "2411": "parameter (read/write)",
    "1FD4": "gateway heartbeat",
    "3EF0": "actuator state",
    "1298": "CO2 level",
    "12A0": "indoor humidity",
    "30C9": "temperature",
    "1060": "battery",
}


@dataclass
class FanState:
    fan_mode: str | None = None       # away/low/medium/high, from 22F1
    bypass_position: str | None = None  # open/closed/auto-ish, from 22F7/10D0
    filter_days_remaining: int | None = None  # from 10D0


@dataclass
class ParsedFrame:
    verb: str      # "I" / "W" / "RQ" / "RP"
    src: str       # source device id, or "--:------"
    dst: str       # destination device id, or "--:------" for a broadcast
    code: str      # 4-hex-char message code, e.g. "22F1"
    payload: str   # hex payload string


def split_frame(frame: str) -> ParsedFrame | None:
    """
    Normalise a raw RAMSES frame into its fields. Returns None if it doesn't
    look like a RAMSES frame.

    Full shape as it lands on the gateway's rx topic:
        "100  I 129 37:014452 32:153651 --:------ 22F3 007 00123C03040404"
         RSSI verb seq addr0     addr1     addr2   code len payload

      - RSSI: signal-strength number, present on RX, absent on TX / echoes.
      - seq:  "---" for almost everything, or a 0-255 number for the few
              message types that arrive as numbered fragments (e.g. 31D9).
    Both the RSSI number and a numeric seq are tolerated.
    """
    parts = frame.split()
    if parts and parts[0].isdigit():   # drop the RX signal-strength number
        parts = parts[1:]
    # verb, seq, addr0, addr1, addr2, code, len, payload
    if len(parts) < 8 or parts[0] not in _VERBS or len(parts[5]) != 4:
        return None
    verb, _seq, addr0, addr1, addr2, code, _len, payload = parts[:8]
    # RAMSES 3-address scheme: real src/dst are the slots that aren't the
    # "--:------" placeholder. Good enough for the codes we decode here;
    # ramses_rf does the full version if we ever need it.
    addrs = [a for a in (addr0, addr1, addr2) if a != _NO_ADDR]
    src = addrs[0] if addrs else _NO_ADDR
    dst = addrs[1] if len(addrs) > 1 else _NO_ADDR
    return ParsedFrame(verb=verb, src=src, dst=dst, code=code, payload=payload)


def decode_frame(frame: str) -> dict | None:
    """
    Full structured decode of a frame's payload via ramses_rf.
    Returns ramses_rf's payload dict, or None if it can't be decoded
    (unknown code, too-short payload e.g. an RQ, or ramses_rf not installed).
    """
    f = split_frame(frame)
    if f is None or _PAYLOADS is None:
        return None
    cls = _PAYLOADS.get(f.code)
    if cls is None:
        return None
    try:
        return cls.from_bytes(bytes.fromhex(f.payload)).to_dict()
    except Exception:  # live RF data is noisy; never let a bad frame crash us
        return None


def parse_frame(frame: str) -> dict | None:
    """
    Small stable decode contract consumed by main.py / discovery.py.
    Returns None if the frame isn't one we surface yet.
    """
    f = split_frame(frame)
    if f is None:
        return None

    if f.code == "22F1":
        decoded = decode_frame(frame)
        if decoded and decoded.get("fan_mode"):
            return {"type": "fan_mode", "value": decoded["fan_mode"],
                    "from": f.src, "to": f.dst}

    if f.code == "10D0" and len(f.payload) >= 4:
        # Byte 1 (index 2:4) observed as remaining filter days in testing
        # (0xB4 = 180 = default/reset value). Verify against ramses_rf's own
        # parser once that's spiked out — this is a guess based on one
        # confirmed data point (reset -> 180), not the full byte layout.
        try:
            days = int(f.payload[2:4], 16)
            return {"type": "filter_days_remaining", "value": days, "from": f.src}
        except ValueError:
            pass

    return None
