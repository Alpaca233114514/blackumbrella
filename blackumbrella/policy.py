"""Adaptive host budget in CPU seconds. No I/O or global controller."""
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class Policy:
    baseline: float
    burst: float
    low: float = 35
    high: float = 180
    capacity: float = 360
    max_delay: float = .3

    def __post_init__(self):
        if not all(isfinite(x) for x in vars(self).values()) or not (
            0 < self.baseline <= self.burst and 0 <= self.low < self.high
            <= self.capacity and self.max_delay > 0
        ):
            raise ValueError("invalid CPU budget, thresholds or delay")


class Governor:
    def __init__(self, policy):
        self.policy = policy
        self.last = None
        self.credit = self.background = self.clean = 0.
        self.hold = self.serial_until = self.smooth_until = 0.
        self.spikes = []
        self.fast = self.protected = False
        self.choose(.86 * policy.baseline, "warmup")

    def choose(self, rate, mode):
        self.rate, self.mode = rate, mode
        return rate

    def backoff(self, now, mode="invalid", severe=True):
        self.clean = self.credit = 0.
        self.fast = False
        self.protected = True
        self.hold = max(self.hold, now + (60 if severe else 20))
        self.smooth_until = max(self.smooth_until, self.hold)
        if severe:
            self.serial_until = max(self.serial_until, now + 20)
        if mode == "invalid":
            self.last = None
        return self.choose(.56 * self.policy.baseline, mode)

    def batch(self, now):
        if self.protected or now < self.smooth_until:
            return 1
        return 2 if self.credit < min(12, self.policy.high) else 4

    def sample(self, now, used, fields, hz, cores, quiet=True):
        """fields are the first eight cumulative Linux cpu counters, in ticks."""
        p = self.policy
        base = p.baseline
        if (len(fields) != 8 or not all(isfinite(x) and x >= 0 for x in
                (*fields, now, used, hz, cores)) or not hz or not cores):
            return self.backoff(now)
        before = self.last
        self.last = now, used, tuple(fields), hz, cores
        if before is None:
            return self.choose((.56 if self.protected else .86) * base, "warmup")
        then, previous, old, old_hz, old_cores = before
        dt = now - then
        delta = [a - b for a, b in zip(fields, old)]
        ticks = sum(delta)
        expected = dt * hz * cores
        if (dt <= 0 or used < previous or min(delta) < 0 or
                (hz, cores) != (old_hz, old_cores) or
                not .85 * expected <= ticks <= 1.15 * expected):
            return self.backoff(now)
        work = (ticks - delta[3] - delta[4] - delta[7]) / hz
        self.credit = min(p.capacity, max(0., self.credit + base * dt - work))
        alpha = min(.35, 1 - .9 ** dt)
        self.background += alpha * (max(0., work - (used - previous)) / dt - self.background)
        steal = delta[7] / ticks
        self.spikes = [t for t in self.spikes if now - t <= 10]
        if steal >= .02:
            self.spikes.append(now)
            self.smooth_until = max(self.smooth_until, now + 8)
            self.clean = 0.
            if steal >= .08 or len(self.spikes) >= 3:
                return self.backoff(now, "pressure", steal >= .20 or len(self.spikes) >= 5)
            self.hold = max(self.hold, now + (4 if len(self.spikes) == 1 else 12))
        else:
            self.clean = self.clean + dt if dt <= 2.5 else 0.
        if now >= self.hold and self.clean >= 15:
            self.protected = False
        steady = max(.56 * base, min(.98 * base, .99 * base - self.background))
        if self.credit <= p.low:
            self.fast = False
        if self.protected and (self.clean < 8 or now < self.serial_until):
            return self.choose(.56 * base, "cooldown")
        if self.protected or now < self.hold:
            return self.choose(min(steady, .86 * base), "cooldown")
        if not quiet or self.background > .19 * base:
            return self.choose(steady, "background")
        if self.credit < min(8, p.low):
            return self.choose(min(.81 * base, steady), "refill")
        if self.credit >= p.high and self.clean >= 10:
            self.fast = True
        if self.fast:
            return self.choose(min(cores, p.burst), "fast")
        return self.choose(steady, "cruise")
