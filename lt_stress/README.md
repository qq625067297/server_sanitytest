# lt_stress（工程内副本）

来源：`/autotest/lt_loop_mix_stress/stress`。外置目录保持独立，互不影响。

| 子目录 | 说明 | `--suite` |
| --- | --- | --- |
| `lt_loop_test/` | PCIe LT loop | `lt_loop` |
| `mixed_stress/` | GPU 混合压测 | `mixed_stress` |
| `multi_stress/` | 多工具轮转/并行 | `multi_stress` |
| `ai_workload/` | AI workload（暂无独立入口，可本机直接跑） | — |

入口：

```bash
python3 sanitytest.py lt_stress_main HOST USER PASS --suite lt_loop
python3 sanitytest.py lt_stress_main --local --suite mixed_stress
python3 sanitytest.py lt_stress_main HOST USER PASS --suite multi_stress --companion require --duration 3600
```

业务压测（`mixed_stress` / `mixed_stress_kill` / `multi_stress` / `gpu_stab`）默认每 60 秒采集全部 Switch 温度（`diagnostics pvt getall`）和频率（`diagnostics sysinfo` 的 CPU/APB/XBAR）。有 GPU 时同时记录各卡 `temperature.gpu`。频率以该 Switch 首次采集值为基线，调试版本可以不是常见的 1.2GHz。频率低于基线或其他采集异常只记日志，不改压测判定，也不中断执行。`--no-switch-temp` 只关闭 Switch 采集。

`--companion auto` 为默认兼容行为。`--companion require` 读取 DUT 资源清单，要求 GPU、NVMe、网卡都在目标 Switch 下；缺前置条件时 `result.json` 为 `ERROR`。GPU 套件启动后最多等待 300s 再开始累计混载；`mixed_stress_kill` 用 PCI 在位代替 `nvidia-smi`。每套件证据在 `companion/<suite>/`。

工程级串行（flash / reboot / perf / stress）用 `comm/config/workflow_sanitytest.yaml`，不要用 lt_stress 内流水线：

```bash
python3 sanitytest.py run --job comm/config/workflow_sanitytest.yaml
```

`--tool` 使用工程统一的 `comm.tool_resolve` / reboot diagnostics 上传，不依赖本目录内的 diagnostics zip（合入时已排除大包）。
