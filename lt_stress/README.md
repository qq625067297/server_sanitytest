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
```

工程级串行（flash / reboot / perf / stress）用 `comm/config/workflow_sanitytest.yaml`，不要用 lt_stress 内流水线：

```bash
python3 sanitytest.py run --job comm/config/workflow_sanitytest.yaml
```

`--tool` 使用工程统一的 `comm.tool_resolve` / reboot diagnostics 上传，不依赖本目录内的 diagnostics zip（合入时已排除大包）。
