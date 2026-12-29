"""Run from the repository root with python -m tests.linux_smoke."""
import time
from pathlib import Path
from blackumbrella import Pacer, Policy, usage

root = Path("/sys/fs/cgroup")
if (root / "cpu.stat").exists():
    print("cgroup CPU seconds", usage(root))
start = time.monotonic()
cpu = time.process_time()
with Pacer(Policy(.5, 1)) as pacer:
    while time.process_time() - cpu < 1.2:
        sum(i*i for i in range(30000))
        pacer.wait()
    elapsed = time.monotonic() - start
    print("wall", elapsed, "cpu", time.process_time()-cpu, "mode", pacer.g.mode)
    assert pacer.g.last and pacer.g.mode not in ("invalid", "warmup")
    assert elapsed >= 2.2
