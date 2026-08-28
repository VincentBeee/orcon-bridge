import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from parser import decode_frame, parse_frame, split_frame  # noqa: E402
from commands import build_param_write  # noqa: E402


def test_split_frame_strips_rx_signal_strength_number():
    f = split_frame("084  I --- --:------ --:------ 10:135201 1FD4 003 0088AE")
    assert f is not None
    assert f.verb == "I"
    assert f.code == "1FD4"
    assert f.payload == "0088AE"
    assert f.src == "10:135201"


def test_split_frame_handles_numeric_sequence_field():
    # some codes (e.g. 31D9) arrive with a 0-255 seq number where "---" sits
    f = split_frame(
        "062  I 129 32:153651 --:------ 32:153651 31D9 017 000A030020202020202020202020202008"
    )
    assert f is not None
    assert f.verb == "I"
    assert f.code == "31D9"
    assert f.src == "32:153651"


def test_split_frame_reply_with_sequence_field():
    f = split_frame(
        "052 RP 130 32:153651 37:014452 --:------ 31D9 017 000A030020202020202020202020202008"
    )
    assert f is not None
    assert f.verb == "RP"
    assert f.src == "32:153651"
    assert f.dst == "37:014452"
    assert f.code == "31D9"


def test_split_frame_without_signal_strength_number():
    f = split_frame(" I --- 37:014452 32:153651 --:------ 22F1 003 000307")
    assert f is not None
    assert f.src == "37:014452"
    assert f.dst == "32:153651"
    assert f.code == "22F1"
    assert f.payload == "000307"


def test_parse_fan_mode_orcon_scheme():
    # "...07" dialect: index 03 == high (matches CLAUDE.md's table)
    got = parse_frame("073  I --- 37:014452 32:153651 --:------ 22F1 003 000307")
    assert got == {"type": "fan_mode", "value": "high",
                   "from": "37:014452", "to": "32:153651"}


def test_parse_fan_mode_itho_scheme():
    # real frame from the house remote: "...04" dialect, index 04 == high
    got = parse_frame("062  I --- 37:014452 32:153651 --:------ 22F1 003 000404")
    assert got == {"type": "fan_mode", "value": "high",
                   "from": "37:014452", "to": "32:153651"}


def test_decode_frame_31da_exposes_live_state():
    d = decode_frame(
        "025  I --- 32:153651 --:------ 32:153651 31DA 030 "
        "00EF007FFF424209BA09880962098B6001000C5018003BEF0007B409DF00"
    )
    assert d is not None
    assert d["indoor_temp"] == 24.02
    assert d["bypass_position"] == 0.0


def test_parse_frame_ignores_code_it_does_not_surface():
    # ramses_rf can decode 3EF0, but parse_frame's narrow contract ignores it
    assert parse_frame(
        "082 RP --- 10:135201 01:178771 --:------ 3EF0 006 0000100000FF"
    ) is None


def test_parse_frame_rejects_junk():
    assert parse_frame("") is None
    assert parse_frame("not a frame") is None


def test_2411_write_frame_round_trips_through_ramses_rf():
    # The W 2411 we build for the comfort-temp param must decode back cleanly
    # via ramses_rf: the value we asked for, plus the range/precision the fan
    # declares for param 75. This round-trip is the stand-in self-check for a
    # real captured W 2411 (CLAUDE.md "Still to do" #5) — it proves the
    # encoding, not that the fan will act on it.
    frame = build_param_write("37:014452", "32:153651", "75", 21.0)
    assert decode_frame(frame) == {
        "parameter": "75",
        "description": "Comfort temperature (°C)",
        "value": 21.0,
        "min_value": 0.0,
        "max_value": 30.0,
        "precision": 0.01,
    }
