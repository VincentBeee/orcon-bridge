import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from gateway_watchdog import GatewayWatchdog  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make(reset_fn=None):
    clock = FakeClock()
    calls = []
    wd = GatewayWatchdog("/dev/fake", 900, reset_fn=reset_fn or calls.append, clock=clock)
    return wd, clock, calls


def test_no_reset_while_rx_flows():
    wd, clock, calls = make()
    for _ in range(100):
        clock.t += 60
        wd.feed()
        assert not wd.check()
    assert calls == []


def test_reset_after_silence():
    wd, clock, calls = make()
    clock.t = 899
    assert not wd.check()
    clock.t = 900
    assert wd.check()
    assert calls == ["/dev/fake"]


def test_waits_full_window_between_resets():
    wd, clock, calls = make()
    clock.t = 900
    wd.check()
    clock.t = 1500
    assert not wd.check()
    clock.t = 1800
    assert wd.check()
    assert len(calls) == 2


def test_failed_reset_does_not_raise():
    def boom(port):
        raise OSError("no such device")

    wd, clock, _ = make(reset_fn=boom)
    clock.t = 1000
    assert wd.check()  # logged, not raised


def test_feed_after_reset_clears_counter():
    wd, clock, calls = make()
    clock.t = 900
    wd.check()
    wd.feed()
    assert wd._resets == 0
