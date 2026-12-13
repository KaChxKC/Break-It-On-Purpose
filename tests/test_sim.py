from sim.runner import Responder


class StubFleet:
    def __init__(self, desired=2, max_size=3):
        self.desired, self.max_size = desired, max_size

    def set_desired(self, n):
        self.desired = max(1, min(n, self.max_size))


def test_scale_out_by_one_then_cooldown_blocks():
    logs = []
    fleet = StubFleet()
    r = Responder(fleet, lambda kind, msg: logs.append((kind, msg)), cooldown_s=1000)
    r.handle("sim-i-01", {})
    assert fleet.desired == 3
    r.handle("sim-i-02", {})                      # inside the cooldown
    assert fleet.desired == 3
    assert any("cooldown" in m for _, m in logs)


def test_never_exceeds_maximum():
    fleet = StubFleet(desired=3, max_size=3)
    r = Responder(fleet, lambda *a: None, cooldown_s=0)
    r.handle("sim-i-01", {})
    assert fleet.desired == 3
