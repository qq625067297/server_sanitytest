# 平台 / 人可读契约（命名 · 结果 · 用例关联）

本文约束后续所有导入脚本与入口开发。智能平台与测试人员应能**只读约定文件**完成解析，无需理解内部实现。

相关：`docs/IMPORT_FEATURE.md`（如何导入功能）、`comm/result_contract.py`（写结果的实现）。

### 平台最小串行任务

平台选定 DUT 后，只在顶层写一次 `dut`，再按执行顺序写功能名。使用各功能原有默认值；
需要工具、固件、BMC 或其它前置条件的项目仍须满足其原有要求。示例中不包含真实凭据。

```yaml
dut: {host: example.invalid, username: example_user, password: "example_only"}
workflow:
  steps:
    - switchinfo_baseline
    - gpu_perf
    - entry: multi_stress
      extra: "--duration 300"
      case_id: PLATFORM_CASE_001
```

没有覆盖项时，`steps: [switchinfo_baseline, gpu_perf, multi_stress]` 即可。
顶层公共参数由各步继承，详细步骤可覆盖；简写使用功能名作为步骤 ID，重名时追加
`_2`、`_3` 等后缀，并避开详细步骤的 ID。平台需要固定 ID 时使用原有 `id` / `entry` 写法。
失败停止规则与详细写法相同。先预览，再由平台决定是否执行：

```bash
python3 sanitytest.py run --job comm/config/workflow.minimal.example.yaml --list-steps
python3 sanitytest.py run --job /path/to/platform-generated-job.yaml
```

预览只检查步骤解析，不验证 DUT、固件或工具是否就绪；不会执行门禁或硬件测试。

---

## 1. 命名与目录（强制）

### 1.1 时间戳

| 允许 | 禁止 |
|------|------|
| `YYYYMMDDHHMMSS`（如 `20261130203823`） | `20261130_203823`、`2026-11-30` 作目录名 |

辅助函数：`comm.logger.run_stamp()` / `comm.result_contract.run_stamp()`。

### 1.2 单入口一次执行

```text
artifacts/logs/<entry_category>/<entry_category>_<可选标签>_<stamp>/
  <entry>_*.log
  result.json                 # 必有（入口结束时）
  summary.json                # 若有细分用例（gpu/net 等）
  …其它产物
```

### 1.3 workflow 一次执行（同一次跑只一个树）

```text
artifacts/logs/workflow/workflow_<name>_<stamp>/
  workflow_*.log
  switchinfo_std.json           # 当次拓扑基线（若有）
  steps_index.txt               # step_id → 日志路径索引
  workflow_result.json          # 必有：整次流水线汇总
  steps/<step_id>/              # 各步日志与 result.json 均在此树内
    result.json
    …
  gates/                        # 拓扑 pre/post 门禁日志
```

**禁止**：同一次执行再写到 `artifacts/logs/flashfw/`、`reboottest/` 等其它分类根（workflow 内必须走 `resolve_run_log_dirs`）。

### 1.4 拉取的远端子目录

远端 run 目录名也用：`<feature>_<stamp>` 或 `<feature>_<mode>_<stamp>`（无日期下划线）。  
例：`gpu_perf_20261130203823`、`net_20261130210504`。

---

## 2. 测试结果怎么让平台 / 人更好解析

### 2.1 两层结果

| 文件 | 位置 | 谁写 | 用途 |
|------|------|------|------|
| `result.json` | 每个 entry / step 日志目录 | 入口结束（`_emit_final_verdict`） | 单能力 PASS/FAIL |
| `workflow_result.json` | workflow 一级目录 | `run_workflow` 结束 | 整次任务 + 逐步列表 |
| `summary.json` | 可选，能力内部 | gpu_perf / net_perf 等 | 细项/带宽表 |
| `FINAL RESULT` 文本块 | `.log` 末尾 | 同上 | 人眼扫一眼 |

平台推荐解析顺序：

1. 有 workflow → 读 **`workflow_result.json`**
2. 每个 step 的 `log_dir/result.json`
3. 需要细节再读同目录 `summary.json` / 报告

**分阶段诊断（net_perf）**：存在异常时，`result.json` 可带 `extra.diagnostics` 数组。
每项有 `stage`、`code`、`detail`。平台按前两项分组，详情供人排查；
不要把所有非零退出码都解释成 DUT 硬件故障。

| 阶段 | 典型原因码 | 含义 |
|------|------------|------|
| `prepare` / `upload` | `prepare_timeout`、`upload_failed` | 创建工作目录或传脚本时出错，测试尚未开始。 |
| `execute` | `execution_timeout` | 控制端执行期限到达；不代表 DUT 上的任务一定已停止。 |
| `execute` | `command_nonzero` | SSH 或远端程序返回非零；仅凭退出码不能区分两者。 |
| `collect` | `artifact_timeout`、`artifact_transfer_failed` | 当次日志可能缺失或不完整；不单凭此项改判测试。 |
| `evaluate` | `summary_failed` | 当次报告判定失败；有细项时附用例、端口、实测指标及阈值。 |

一次运行可以同时有执行失败和日志回收失败，保留两条记录。没有该字段不代表所有入口都检查过上述阶段。

### 2.2 `result.json` 字段（schema_version = `"1.0"`）

```json
{
  "schema_version": "1.0",
  "kind": "entry_result",
  "entry": "net_perf_main",
  "step_id": "net_perf",
  "case_id": "TC-NET-ETH-001",
  "case_ids": ["TC-NET-ETH-001"],
  "status": "PASS",
  "exit_code": 0,
  "host": "192.168.10.175",
  "message": "host: …; mode: net",
  "started_at": null,
  "ended_at": "2026-11-30T13:05:07Z",
  "metrics": {},
  "artifacts": ["summary.json", "report.html"],
  "log_dir": "/…/steps/net_perf"
}
```

**status** 只允许：`PASS` | `FAIL` | `ERROR` | `SKIP`（不要混用 PASSED/FAILED 字符串给机器；人看的 FINAL RESULT 仍可用 PASSED/FAILED）。

### 2.3 `workflow_result.json`

```json
{
  "schema_version": "1.0",
  "kind": "workflow_result",
  "name": "server_test",
  "status": "FAIL",
  "stop_on_fail": false,
  "started_at": "…",
  "ended_at": "…",
  "log_dir": "/…/workflow_server_test_…",
  "case_ids": ["TC-FLASH-001", "TC-NET-ETH-001"],
  "steps": [
    {
      "step_id": "flash",
      "entry": "flashfw_main",
      "status": "PASS",
      "exit_code": 0,
      "case_id": "TC-FLASH-001",
      "case_ids": ["TC-FLASH-001"],
      "log_dir": "/…/steps/flash"
    }
  ]
}
```

测试人员：打开一级目录 → `workflow_result.json` 看总览 → `steps/<id>/` 看详情。  
智能平台：只解析上述 JSON，用 `exit_code` / `status` 回写用例，用 `artifacts` 挂附件。

---

## 3. 测试脚本 ↔ 测试用例如何关联（方便平台解析）

平台侧管理用例；本工程**不实现平台**，只提供稳定关联键。

### 3.1 关联键：`case_id` / `case_ids`

在 **workflow step**（或环境变量）声明平台用例 ID：

```yaml
workflow:
  steps:
    - id: flash
      entry: flashfw_main
      case_id: TC-FLASH-001          # 一个 step ↔ 一个用例

    - id: reboot_warm
      entry: reboot_main
      case_ids: [TC-RB-WARM-001]      # 或多个 ID
      reboot: { mode: warm, count: 5 }

    - id: net_perf
      entry: net_perf_main
      case_id: TC-NET-ETH-001
      net_mode: net
```

单独跑入口时，平台可注入环境变量：

```bash
TEST_CASE_ID=TC-NET-ETH-001 \
python3 sanitytest.py net_perf_main HOST root PASS --mode net
```

或：`TEST_CASE_IDS=TC-A,TC-B`。

写入 `result.json` 的 `case_id` / `case_ids` 后，平台用 **ID 相等** 匹配用例库即可，无需解析脚本路径。

### 3.2 推荐映射模型

```text
平台测试用例.case_id  ==  workflow.steps[].case_id
平台执行任务           →  一次 sanitytest.py run --job …（或单 entry）
平台读回               →  workflow_result.json / result.json
```

| 平台概念 | 本工程字段 |
|----------|------------|
| 用例 ID | `case_id` / `case_ids` |
| 执行动作 | `entry`（如 `net_perf_main`） |
| 步骤显示名 | `step_id`（workflow `id`） |
| 通过与否 | `status` + `exit_code` |
| 日志/附件 | `log_dir` + `artifacts[]` |
| 套件/流水线 | `workflow.name` + `workflow_result.json` |

### 3.3 粒度建议

- **简单能力**（烧录、reboot 一种 mode）：**1 平台用例 ↔ 1 workflow step**
- **一脚本多数据**（gpu_perf / net_perf）：见下一节，用 **`cases[]` 细项**，不要只靠顶层一个 `case_id`
- 不要用目录名、日志文件名当用例 ID

### 3.4 一脚本多结果 ↔ 多条平台用例（推荐设计）

典型：`gpu_perf_main` 一次跑出 sw4 / nofabric / fabric、多项 NCCL/P2P…，平台里可能是十几条用例。

#### 原则（三层）——**先 map，再按 map 写结果**

| 层 | 作用 | 例子 |
|----|------|------|
| A. **脚本稳定子项 ID** `item_id` | 脚本内约定、版本间尽量不变；目录见 `comm/config/case_item_catalog.yaml` | `gpu.sw4.d2h`、`gpu.scenario.sw4` |
| B. **映射表** `case_map` | **先制定**：平台 `case_id` → `item_id` | `TC-GPU-SW4-D2H: gpu.sw4.d2h` |
| C. **`result.json.cases[]`** | **按 case_map 写入**：每条平台用例一条，带本次 status | 见下 |

正确顺序：定平台用例 → 填 `case_map` → 跑脚本 → `cases[]` 按 map 回写。  
不是：先跑完再从 `item_id` 反推要不要入库。

不要：把平台 `TC-xxx` 硬编码进 gpu_perf 源码；也不要平台去正则扫 `report.html`。

#### `result.json` 增加 `cases[]`（与顶层总判定并存）

```json
{
  "schema_version": "1.0",
  "kind": "entry_result",
  "entry": "gpu_perf_main",
  "step_id": "gpu_perf",
  "status": "FAIL",
  "exit_code": 1,
  "case_ids": ["TC-GPU-SW4", "TC-GPU-FABRIC", "TC-GPU-NCCL-AR"],
  "cases": [
    {
      "item_id": "gpu.scenario.sw4",
      "case_id": "TC-GPU-SW4",
      "name": "双 GPU sw4",
      "status": "PASS",
      "metrics": { "p2p_uni_gbps": 48.2 },
      "message": ""
    },
    {
      "item_id": "gpu.scenario.fabric",
      "case_id": "TC-GPU-FABRIC",
      "name": "fabric 8GPU",
      "status": "FAIL",
      "metrics": {},
      "message": "NCCL all_reduce below threshold"
    },
    {
      "item_id": "gpu.check.nccl_allreduce",
      "case_id": "TC-GPU-NCCL-AR",
      "name": "NCCL all_reduce",
      "status": "FAIL",
      "message": "…"
    }
  ],
  "artifacts": ["summary.json", "report.html"]
}
```

- **顶层 `status`**：整步是否放行 workflow（任一关键细项 FAIL → 通常 FAIL）。
- **`cases[]`**：有 `case_map` 时**先按 map 顺序**写出平台用例；某条 PASS、某条 FAIL 互不影响对方回写。
- map 里声明但本次未产出的 `item_id` → 该条 `status: ERROR`（`item_id not produced by this run`）。
- 跑出但未映射的 `item_id`：仍追加进 `cases[]`（`case_id: null`），便于对照 catalog，平台可忽略。

#### workflow / job 里写映射（不改脚本）

```yaml
- id: gpu_perf
  entry: gpu_perf_main
  # 方向：平台 case_id → 脚本 item_id（先定用例，再绑测量项）
  case_map:
    TC-GPU-SW4-D2H: gpu.sw4.d2h
    TC-GPU-SW4-P2P-UNI: gpu.sw4.p2p_uni
    TC-GPU-SW4-NCCL-AR: gpu.sw4.all_reduce_perf
    TC-GPU-FABRIC-P2P-UNI: gpu.fabric.p2p_uni
    TC-GPU-SW4-ALL: gpu.scenario.sw4          # 可选整场景汇总
```

`item_id` 约定见 `comm/config/case_item_catalog.yaml`；gpu 细项为 `gpu.<场景>.<指标>`，指标名与
`report_rows` / NCCL 一致，例如：`d2h` `h2d` `d2d_write` `d2d_read` `p2p_uni` `p2p_bi` `all_reduce_perf` …

实现约定（脚本侧）：

1. **job/YAML 先带好 `case_map`**（或环境 `CASE_MAP_JSON`）。
2. 跑完后从 `summary.json` 得到全部 `item_id + status + metrics`。
3. **按 `case_map` 逐条写入** `result.json.cases[]`（查表填 status）；顶层 `case_ids` = map 的 key ∪ 显式 `case_id(s)`。

兼容：旧写法 `gpu.sw4.d2h: TC-…`（item→case）仍会自动识别并翻转。

平台侧：

```text
读 steps/gpu_perf/result.json
for c in cases:
  if c.case_id:  回写平台用例(c.case_id, c.status, metrics=c.metrics, log=artifacts)
```

#### 三种粒度怎么选

| 做法 | 何时用 | 缺点 |
|------|--------|------|
| **A. 拆成多个 workflow step**（同一 entry，不同参数） | 细项很少、参数差很大 | step 爆炸；gpu 一次跑完更划算时不适用 |
| **B. 一次跑 + `cases[]`（推荐）** | gpu_perf / net_perf 这种「一次采集多项」 | 要维护 item_id 与 case_map |
| **C. 只绑一个套件用例** | 平台暂时只要「GPU 性能过没过」 | 无法区分哪一项挂了 |
| **D. 多个 case_id 共用同一次结果** | reboot 压测 500 次已覆盖功能 5 次 | 两条用例状态必然相同 |

**D 示例（reboot）**：不必再单独跑功能 5 次；压测一步写：

```yaml
- id: reboot_warm
  entry: reboot_main
  case_id: TC-RB-WARM-FUNC,TC-RB-WARM-STRESS   # 逗号分隔 = 两条
  reboot: { mode: warm, count: 500 }
```

`result.json` 会生成两条 `cases[]`（同一 `status`），平台分别回写。也可用 `case_ids: [TC-A, TC-B]`。

可组合：套件用顶层 `case_id`，细项用 `cases[]`（平台既有总览用例也有分项用例）。

#### `item_id` 命名建议

```text
gpu.<scenario>.<metric>   # 首选细项，如 gpu.sw4.d2h
gpu.scenario.<scenario>   # 整场景汇总
gpu.check.<slug>          # 跨场景 check（少用）
net.<kind>.<name>
ib.<kind>.<name>
shared.run
```

完整清单维护在 `comm/config/case_item_catalog.yaml`，**写 case_map 前查表，不必先跑一遍**。  
脚本升级时：**尽量不改已有 item_id**；新增项用新 id。map 未声明的新项只出现在未映射列表，不阻断解析。

### 3.5 平台最小集成伪流程

```text
1. 平台选中用例 → 查表得到 entry + 参数 + case_id
2. 生成/填充 job YAML（或 CLI 环境变量 TEST_CASE_ID）
3. 执行：python3 sanitytest.py run --job job.yaml
4. 已知 collect 目录（stdout 中 `log: …`，或当次 `workflow_result.json` 的 `log_dir`）
5. 读 workflow_result.json
6. for step in steps: 用 case_ids 回写用例状态；上传 log_dir 下 artifacts
```

---

## 4. 开发检查清单（后续脚本必须遵守）

- [ ] 时间戳只用 `run_stamp()` / `%Y%m%d%H%M%S`
- [ ] 日志经 `resolve_run_log_dirs`；workflow 内不写分类根目录
- [ ] 入口结束走 `_emit_final_verdict`（自动写 `result.json`）
- [ ] 细分项可另写 `summary.json`，但总判定以 `result.json.status` / exit code 为准
- [ ] 支持 `case_id`（YAML 或 `TEST_CASE_ID`）
- [ ] 远端输出失败原因打到本地日志（勿只留「没有 logs 目录」）
- [ ] 不扫历史 `artifacts/logs/**` 做「最新一次」判定

---

## 5. 已发现问题与修正

| 问题 | 处理 |
|------|------|
| gpu_perf 子目录 `20261130_203823` | 改为 `gpu_perf_YYYYMMDDHHMMSS` |
| net_perf `net_YYYYMMDD_HHMMSS` | 改为 `net_YYYYMMDDHHMMSS`（ib 同理） |
| 入口只有 FINAL RESULT 文本 | 统一写 `result.json`；workflow 写 `workflow_result.json` |
