import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from commands import (  # noqa: E402
    FAN_HIGH,
    FAN_LOW,
    FILTER_RESET,
    BYPASS_OPEN,
    build_boost,
    build_param_read,
    build_param_write,
)

REMOTE_ID = "37:014452"
FAN_ID = "32:153651"


def test_fan_high_matches_remote_scheme_frame():
    # index 04, max byte 04 — the frame this unit's physical remote sends
    # for its top speed. (The old "...07" table drove the fan to medium.)
    frame = FAN_HIGH.build(REMOTE_ID, FAN_ID)
    assert frame == " I --- 37:014452 32:153651 --:------ 22F1 003 000404"


def test_fan_low_matches_remote_scheme_frame():
    frame = FAN_LOW.build(REMOTE_ID, FAN_ID)
    assert frame == " I --- 37:014452 32:153651 --:------ 22F1 003 000204"


def test_bypass_open_matches_known_good_frame():
    frame = BYPASS_OPEN.build(REMOTE_ID, FAN_ID)
    assert frame == " W --- 37:014452 32:153651 --:------ 22F7 003 00C8EF"


def test_filter_reset_frame():
    assert FILTER_RESET.build(REMOTE_ID, FAN_ID) == \
        " W --- 37:014452 32:153651 --:------ 10D0 002 00FF"


def test_build_boost_reproduces_remote_captures():
    # Stand 3 on the physical 15RF: 60 min, target high
    assert build_boost(REMOTE_ID, FAN_ID, 60, "high") == \
        " I --- 37:014452 32:153651 --:------ 22F3 007 00123C03040404"
    # Stand 2: 13 h, target medium
    assert build_boost(REMOTE_ID, FAN_ID, 13 * 60, "medium") == \
        " I --- 37:014452 32:153651 --:------ 22F3 007 00520D02040404"


def test_build_boost_sub_hour_uses_minute_unit():
    assert build_boost(REMOTE_ID, FAN_ID, 30, "high") == \
        " I --- 37:014452 32:153651 --:------ 22F3 007 00121E03040404"


def test_build_param_read_shape():
    # payload is "0000<PP>" per ramses_rf build_get_fan_param
    assert build_param_read(REMOTE_ID, FAN_ID, "75") == \
        " RQ --- 37:014452 32:153651 --:------ 2411 003 000075"
    assert build_param_read(REMOTE_ID, FAN_ID, "3d") == \
        " RQ --- 37:014452 32:153651 --:------ 2411 003 00003D"


def test_build_param_write_comfort_temp_known_vectors():
    # data type 92 (°C): int32 = round(value * 100), min 0 / max 3000 (0x0BB8),
    # precision 1, trailer 0x0001. For param 75 these min/max/precision fields
    # round-trip to exactly what the fan reports on an RQ.
    assert build_param_write(REMOTE_ID, FAN_ID, "75", 20.0) == (
        " W --- 37:014452 32:153651 --:------ 2411 023 "
        "0000750092000007D00000000000000BB8000000010001"
    )
    assert build_param_write(REMOTE_ID, FAN_ID, "75", 21.5) == (
        " W --- 37:014452 32:153651 --:------ 2411 023 "
        "0000750092000008660000000000000BB8000000010001"
    )


def test_build_param_write_integer_param():
    # data type 00 (enum): 4B bypass valve -> 1 (open), range 0..2.
    assert build_param_write(REMOTE_ID, FAN_ID, "4B", 1) == (
        " W --- 37:014452 32:153651 --:------ 2411 023 "
        "00004B0000000000010000000000000002000000010001"
    )


def test_build_param_write_rejects_out_of_range():
    for bad in (40.0, -1.0):
        try:
            build_param_write(REMOTE_ID, FAN_ID, "75", bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for 75={bad}")


def test_build_param_write_rejects_unknown_param():
    try:
        build_param_write(REMOTE_ID, FAN_ID, "ZZ", 1)
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for unknown param")
