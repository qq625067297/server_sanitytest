# switch_stress（工程内副本）

来源：`/autotest/switch_stress`。外置目录保持独立，互不影响。

入口：

```bash
python3 sanitytest.py switch_stress_main HOST USER PASS --priority P0
python3 sanitytest.py switch_stress_main HOST USER PASS --case TC-P0-08 --soak 43200
python3 sanitytest.py switch_stress_main HOST USER PASS --local --priority P0 --no-fabric
```

`--tool` 解析为 DUT 上 `--diag`。`--crosslink` 默认用 workflow 顶层值，本入口或对应 step 写了则覆盖。

## 日志契约

- 入口：`resolve_run_log_dirs` → 单独跑 `artifacts/logs/switch_stress/<run>/`，workflow 下 `WORKFLOW_RUN_DIR/steps/<step_id>/`
- 时间戳：`YYYYMMDDHHMMSS`（`run_stamp()` / 套件内 `--log-dir`）
- 套件产物：当次目录下 `suite/`（远端拉回同名）；判定只认该次 `RESULT.txt`，**不**扫历史 mtime
- 结束：`_emit_final_verdict` → 当次 `result.json`

## 与现有能力的关系（去重说明）

| 能力 | 本包 | 其它入口 | 处理 |
|------|------|----------|------|
| Crosslink set/clear 往返 + Gen5 x16 | — | `crosslink_fun_main` (FUN_023) | **不重复实现**；本包只在开跑前可选 `cs set` |
| GPU 带宽报表 sw4/nofabric/fabric | — | `gpu_perf_main` | **保留两边**：gpu_perf 出报表；本包 P0 **相对门禁** / pcie_pattern / AER |
| mixed/multi 里 p2p+allreduce 压测 | — | `lt_stress_main` | 场景不同，保留 |
| 测试用例.csv | 未拷入 | 与 `测试用例.md` 重复 | **去掉 csv**，以 md 为准 |

详细用例与门禁比例见 `测试用例.md`。
