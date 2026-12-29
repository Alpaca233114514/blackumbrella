# blackumbrella

让 Linux 上的批处理任务根据主机忙碌程度调整 CPU 用量。适合能在小批次之间主动等待的计算程序，例如渲染队列、数据处理和仿真。Python 3.10+，运行时只用标准库。

## 快速开始

在仓库根目录运行 `python -m pip install .`，也可以直接在源码目录试用。

```python
from blackumbrella import Pacer, Policy

# 平时按全机 0.5 核估算预算，空闲积累足够后允许工作进程使用 1 核。
with Pacer(Policy(baseline=0.5, burst=1.0)) as pace:
    for batch in range(2000):
        result = sum(i * i for i in range(30000))
        pace.wait()
    print(pace.g.mode, pace.g.rate, pace.g.credit)
```

默认计量当前进程的所有线程。多进程任务请给 `Pacer` 传入 `cgroup="/sys/fs/cgroup/my-worker"`，指向包含工作进程的 cgroup v2 目录。需要读取其中的 `cpu.stat`。只由一个协调者在每批工作结束后调用调速器，等待期间应暂停派发。计量源丢失或用量回退会抛异常。

异步程序可用 `await asyncio.sleep(pace.delay())` 代替 `pace.wait()`。每批只调用其中一个，放在计时区域和锁之外。强抢占时 `pace.serial` 为真，调用方可以临时把并发降到 1。

## 参数与行为

- `baseline` 和 `burst` 用核数表示。1 核表示每秒消耗 1 CPU 秒。按主机可持续预算设置前者，按工作负载实际可用核数设置后者。单线程通常最多使用 1 核。
- 每 0.5 至 1 秒根据 Linux `/proc/stat` 更新余量。余量增加量为 `baseline × 经过秒数 − 全机忙碌核秒`，限制在 0 到 `capacity`（默认 360 核秒）。它是本地估算，与云平台积分可能不同。
- 默认余量达到 `high=180` 且连续平稳至少 10 秒才加速，降到 `low=35` 退出。背景任务繁忙时降速。可传入 `quiet` 回调，返回 False 暂停加速，例如前台队列有积压时。
- 主机 steal 占比达到 2% 开始逐批结算，达到 8% 或 10 秒内出现 3 次时清除余量并进入保护。正常每 4 批结算一次，低余量每 2 批一次。等待上限 `max_delay=0.3` 秒，未等待的部分留到后续批次。
- 可选 `state` 和 `status` 分别指定不同的本地 JSON 文件。使用已存在的可写父目录，每个实例独占文件。同一次系统启动且配置一致时可恢复余量。状态包含时间、模式、目标核数、余量和串行建议，约每 3 秒更新，正常退出记录 stopped。异常退出时请检查时间戳。
- 无法读取主机计数器时按保守速率运行。容器中的主机计数器可能覆盖其他租户，程序不会自动推断容器配额。调速下限约为基线的 56%。长批次、独立运行的子进程或持续背景负载都可能使实际用量超出目标。严格限额请另配 cgroup。

## 验证

```sh
python -m unittest discover -s tests
python -m tests.linux_smoke
```

第二条在 Linux 上消耗约 1.2 核秒并报告实际耗时。测试中的抢占和多核场景使用合成计数器。

基于原有 Python 工作进程调速器改造，移除了业务判定、固定主机路径和分时策略。采用仓库的 Apache-2.0 许可。
