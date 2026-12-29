"""Cooperative CPU pacing for a process or a cgroup v2 subtree."""
import json
import logging
import os
from pathlib import Path
import tempfile
import time

from .policy import Governor, Policy

__all__ = ["Governor", "Policy", "Pacer"]


def host():
    with open("/proc/stat", encoding="ascii") as f:
        line = f.readline().split()
    if line[:1] != ["cpu"]:
        raise ValueError("missing aggregate CPU counters")
    return tuple(map(int, line[1:9])), os.sysconf("SC_CLK_TCK"), os.cpu_count()


def usage(root):
    if root is None:
        return time.process_time()
    for line in (Path(root) / "cpu.stat").read_text().splitlines():
        key, value = line.split()
        if key == "usage_usec":
            return int(value) / 1e6
    raise ValueError("missing usage_usec")


def publish(path, data):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_text(json.dumps(data), encoding="utf8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class Pacer:
    """One owner per workload. Call delay or wait after each unit of work."""

    def __init__(self, policy, *, cgroup=None, status=None, state=None,
                 quiet=lambda: True, clock=time.monotonic, cpu=None, read_host=host):
        if status and state and Path(status).resolve() == Path(state).resolve():
            raise ValueError("status and state need separate files")
        self.g = Governor(policy)
        self.clock, self.cpu = clock, cpu or (lambda: usage(cgroup))
        self.read_host, self.quiet = read_host, quiet
        self.state, self.status = state, status
        self.boot = None
        self.used = self.cpu()
        if not 0 <= self.used < float("inf"):
            raise ValueError("invalid workload CPU counter")
        self.target = now = clock()
        self.check = now + .5
        self.relief = self.save_at = self.report_at = now
        self.pending = 0
        self._sample(now)
        if state and self.g.last:
            self._restore(now)

    def _sample(self, now):
        try:
            fields, hz, cores = self.read_host()
            if not cores or self.g.policy.baseline > cores:
                raise ValueError("invalid host capacity")
            self.g.sample(now, self.used, fields, hz, cores, self.quiet())
        except (OSError, ValueError, AttributeError):
            self.g.backoff(now)

    def _snapshot(self):
        now, _, fields, hz, _ = self.g.last
        busy = (sum(fields) - fields[3] - fields[4] - fields[7]) / hz
        return [self.boot, vars(self.g.policy), now, busy, self.g.credit, self.g.hold]

    def _restore(self, now):
        try:
            self.boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            boot, policy, then, busy, credit, hold = json.loads(
                Path(self.state).read_text(encoding="utf8"))
            current = self._snapshot()[3]
            p = self.g.policy
            if (boot == self.boot and policy == vars(p) and 0 <= then <= now
                    and 0 <= busy <= current and 0 <= credit <= p.capacity
                    and 0 <= hold <= then + 61):
                if hold > now:
                    self.g.protected = True
                    self.g.hold = self.g.smooth_until = hold
                    self.g.serial_until = min(hold, now + 20)
                    self.g.choose(.56 * p.baseline, "cooldown")
                else:
                    self.g.credit = min(p.capacity, max(0., credit + p.baseline *
                                                        (now - then) - (current - busy)))
        except (OSError, ValueError, TypeError, OverflowError):
            pass

    @property
    def serial(self):
        return self.clock() < self.g.serial_until

    def _report(self, now, closing=False):
        try:
            if self.status and (closing or now >= self.report_at):
                self.report_at = now + 3
                publish(self.status, dict(time=time.time(), mode="stopped" if closing else self.g.mode,
                                          rate=self.g.rate, credit=self.g.credit, serial=self.serial))
        except OSError as exc:
            logging.getLogger(__name__).warning("status unavailable: %s", exc)
        if self.state and self.boot and (closing or now >= self.save_at or
                                         self.g.mode in ("invalid", "pressure")):
            self.save_at = now + 15
            try:
                publish(self.state, self._snapshot() if self.g.last else None)
            except OSError as exc:
                logging.getLogger(__name__).warning("checkpoint unavailable: %s", exc)

    def delay(self):
        now = self.clock()
        self.pending += 1
        if self.pending < self.g.batch(now) and now < self.check and self.target <= now:
            return 0.
        self.pending = 0
        used = self.cpu()
        if used < self.used or not (0 <= used < float("inf")):
            raise ValueError("workload CPU counter reset or invalid")
        self.target = max(now, self.target + (used - self.used) / self.g.rate)
        self.used = used
        if now >= self.check:
            self._sample(now)
            if self.g.mode == "pressure" and now >= self.relief:
                self.target += .9
                self.relief = now + 6
            self.check = now + (.5 if self.g.batch(now) < 4 else 1)
            self._report(now)
        return min(self.g.policy.max_delay, self.target - now)

    def wait(self):
        delay = self.delay()
        if delay:
            time.sleep(delay)
        return delay

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._report(self.clock(), closing=True)
