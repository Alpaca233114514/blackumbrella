import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from blackumbrella import Governor, Pacer, Policy, usage


def ticks(t, cores=2, busy=0, steal=0):
    return (busy, 0, 0, t * cores * 100 - busy - steal, 0, 0, 0, steal)


class Tests(unittest.TestCase):
    def setUp(self):
        self.p = Policy(.5, 1, low=1, high=5)
        self.g = Governor(self.p)
        self.now = self.used = 0

    def pacer(self, **kwargs):
        return Pacer(self.p, clock=lambda: self.now, cpu=lambda: self.used,
                     read_host=lambda: (ticks(self.now), 100, 2), **kwargs)

    def test_cores(self):
        for cores in [1, 2, 8, 64]:
            g = Governor(self.p)
            for t in range(11):
                g.sample(t, 0, ticks(t, cores), 100, cores)
            self.assertEqual(g.mode, "fast")
            g.sample(11, 0, ticks(11, cores), 100, cores, False)
            self.assertEqual(g.mode, "background")

    def test_hysteresis(self):
        for t in range(11):
            self.g.sample(t, 0, ticks(t), 100, 2)
        for i in range(1, 9):
            self.g.sample(10+i, i, ticks(10+i, busy=i*100), 100, 2)
            self.assertEqual(self.g.fast, i < 8)

    def test_background(self):
        for t in range(20):
            self.g.sample(t, 0, ticks(t, busy=t*50), 100, 2)
        self.assertEqual(self.g.mode, "background")
        self.assertAlmostEqual(self.g.rate, .28)

    def test_steal(self):
        for t in range(6):
            self.g.sample(t, 0, ticks(t, steal=5*t), 100, 2)
        self.assertEqual(self.g.mode, "pressure")
        self.assertEqual(self.g.batch(5), 1)
        self.assertGreater(self.g.serial_until, 5)
        for t in range(6, 66):
            self.g.sample(t, 0, ticks(t, steal=25), 100, 2)
        self.assertEqual(self.g.mode, "fast")

    def test_invalid(self):
        for fields in [(), ticks(0), ticks(1, 8), ticks(1, busy=-1)]:
            g = Governor(self.p)
            g.sample(0, 0, ticks(0), 100, 2)
            g.sample(1, 0, fields, 100, 2)
            self.assertEqual(g.mode, "invalid")
            self.assertEqual(g.credit, 0)

    def test_debt(self):
        for batch in [1, 2, 4]:
            pacer = self.pacer()
            pacer.g.batch = lambda now: batch
            pacer.check = 100
            pacer.g.rate = .25
            for _ in range(40):
                self.used += .01
                self.now += .01
                self.now += pacer.delay()
            self.assertAlmostEqual(self.now, 1.6)
            self.now = self.used = 0

    def test_cap(self):
        pacer = self.pacer()
        self.used = 1
        self.assertEqual(pacer.delay(), 0)
        self.assertEqual(pacer.delay(), .3)
        self.now += .3
        self.assertEqual(pacer.delay(), .3)
        self.used = 0
        with self.assertRaises(ValueError):
            pacer.delay()

    def test_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "cpu.stat").write_text("user_usec 20\nusage_usec 250000\n")
            self.assertEqual(usage(root), .25)
            state, status = root / "state", root / "status"
            with patch.object(Path, "read_text", autospec=True,
                              side_effect=lambda path, **kw: "boot" if path.name == "boot_id"
                              else path.read_bytes().decode()):
                with self.pacer(state=state, status=status) as pacer:
                    self.now = 1
                    pacer.delay()
                self.assertEqual(json.loads(status.read_bytes())["mode"], "stopped")
                self.now = 2
                self.assertEqual(self.pacer(state=state).g.credit, 1)
                state.write_text("bad")
                self.assertEqual(self.pacer(state=state).g.credit, 0)

    def test_restart_keeps_deadline(self):
        with tempfile.TemporaryDirectory() as d, patch.object(
                Path, "read_text", autospec=True,
                side_effect=lambda path, **kw: "boot" if path.name == "boot_id"
                else path.read_bytes().decode()):
            state = Path(d) / "state"
            with self.pacer(state=state) as pace:
                pace.g.backoff(0, "pressure")
            self.now = 58
            with self.pacer(state=state) as restored:
                self.assertEqual(restored.g.hold, 60)
                self.assertEqual(restored.g.smooth_until, 60)
                self.assertLessEqual(restored.g.serial_until, 60)
                self.assertEqual(restored.g.credit, 0)
            self.now = 59
            self.assertEqual(self.pacer(state=state).g.hold, 60)

    def test_host_failure_then_recovery(self):
        pace = self.pacer()
        with patch.object(pace, "read_host", side_effect=OSError):
            self.now = 1
            pace.delay()
            self.assertEqual(pace.g.mode, "invalid")
            self.assertTrue(pace.serial)
        for t in range(2, 63):
            self.now = t
            pace.delay()
        self.assertFalse(pace.serial)
        self.assertFalse(pace.g.protected)
        self.assertEqual(pace.g.mode, "fast")

    def test_policy(self):
        for value in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                Policy(value, 1)
