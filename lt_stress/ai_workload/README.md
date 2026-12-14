# AI 服务器模拟 Workload（A → B → C）

面向 **8×L20、双 Switch、无 Fabric**：用可控脚本复现训练/推理会打到的算力、集合通信、H2D 路径。

| 层 | 含义 | 入口 |
|----|------|------|
| **A** 微基准 | 单路径标定存档 | `suite_baseline` / `suite_quick` |
| **B** 混合 | 多 lane 抢 Switch / 上联 | `suite_mixed` / 单 profile |
| **C** 框架 | 真实训练/推理验收 | `framework/`（模板，不绑模型） |

## 目录

| 文件 | 作用 |
|------|------|
| `profiles.json` | A/B 画像 + suite |
| `tools_config.json` | 203 工具路径 + 同 SW / 跨 SW 拓扑 |
| `ai_workload_runner.py` | 编排：并行 lane、tee、掉卡/dmesg、busbw 门限、嵌套 suite |
| `run_profile.sh` | 便捷入口 |
| `monitor.sh` | `nvidia-smi dmon` + dmesg |
| `probe_topology.sh` | 核对同 SW / 跨 SW 绑卡 |
| `framework/` | C 层 torchrun / vLLM 等模板 |

## 依赖与路径

编辑 `tools_config.json`，或：

```bash
export NCCL_TESTS_DIR=/root/nccl-tests-master/build
export CUDA_SAMPLES_P2P=/path/to/p2pBandwidthLatencyTest
export GPU_BURN=/opt/stress/mixed_stress/gpu-burn/gpu_burn
export NVBANDWIDTH=/root/nvbandwidth-0.8/build/nvbandwidth   # 可选
```

拓扑默认（请用 `./probe_topology.sh` 核对后改）：

- `same_sw_a` = 0–3　`same_sw_b` = 4–7
- `cross_sw_pair` = 0,4　`all8` = 0–7

## 画像一览

### A 微基准

| profile | 目标 |
|---------|------|
| `micro_p2p` | P2P 矩阵存档 |
| `micro_nvbw_*` | D2D / H2D / incast |
| `micro_same_sw_a/b` | 同 SW 4 卡 AR（门限 ≈70% 基线） |
| `micro_same_sw_a2a4` | 同 SW 4 卡 A2A |
| `micro_cross_sw_pp` | 跨 SW 2 卡 AR |
| `micro_allreduce_8` | 8 卡 AR（`busbw_min_gbs`≈13） |
| `micro_alltoall_moe` | 8 卡 A2A |
| `micro_allreduce_8_nop2p` | 关 P2P 对照（`busbw_max_gbs`≈12） |

### B 混合

| profile | 目标 |
|---------|------|
| `mixed_dp` | B1：AR + burn + H2D |
| `mixed_switch_pressure` | B2：A2A + 同 SW AR + H2D |
| `mixed_tp_pp` | 同 SW TP + 跨 SW PP |
| `mixed_decode_like` | B3：小包 LL（decode） |
| `aging_72h` | B4：长稳 |

### Suite

| suite | 内容 |
|-------|------|
| `suite_quick` | 冒烟：P2P + 同SW AR + 8AR + A2A + nop2p |
| `suite_baseline` | A 全套存档 |
| `suite_mixed` | B1+B2+B3 |
| `suite_acceptance` | 关键 A + B1/B2 |
| `suite_day` | 嵌套：`suite_baseline` → `suite_mixed` |

## 一键执行（推荐）

在 203 上：

```bash
cd /opt/stress/ai_workload

./run_oneclick.sh              # 默认：验收 suite_acceptance
./run_oneclick.sh quick        # 冒烟（约数分钟）
./run_oneclick.sh baseline     # A 全套基线存档
./run_oneclick.sh mixed        # B 混合
./run_oneclick.sh day          # 一日全流程 A→B
```

| 别名 | 实际 profile |
|------|----------------|
| `quick` / `smoke` | `suite_quick` |
| `baseline` / `a` | `suite_baseline` |
| `mixed` / `b` | `suite_mixed` |
| `day` / `full` | `suite_day` |
| `accept`（默认） | `suite_acceptance` |

可选环境变量：

```bash
DURATION=300 ./run_oneclick.sh quick   # 覆盖各步时长
DRY_RUN=1 ./run_oneclick.sh day        # 只打印命令
NO_MONITOR=1 ./run_oneclick.sh accept  # 不后台起 monitor
```

日志：`logs/oneclick_<ts>_<profile>.log`，结果在 `logs/<ts>_<profile>/RESULT.txt`。

## 通过标准（摘要）

- `nvidia-smi -L` 数量不掉
- dmesg 无 Xid / fallen off the bus（画像可配）
- `micro_allreduce_8`：busbw max ≥ `pass.busbw_min_gbs`（默认 13；203 历史≈18.5）
- `micro_allreduce_8_nop2p`：busbw max ≤ `pass.busbw_max_gbs`（默认 12；关 P2P 应明显变差）
- one-shot 全部结束后提前结束，不等满 `duration_s`

## 落地顺序

1. 改 `tools_config.json` + `./probe_topology.sh`
2. `--dry-run` 确认绑卡与 `NCCL_P2P_DISABLE` 等 env
3. `suite_quick` → `suite_baseline` 存档
4. `suite_mixed` / `suite_acceptance`
5. 长稳 `aging_72h`
6. C 层按 `framework/README.md` 做真实框架验收

## 与现有脚本

| 已有 | 关系 |
|------|------|
| `mixed_stress/` | 通用混合；本目录按业务画像编排 |
| `multi_stress/` | 72h 轮替；可用本目录做专项 Switch 加压 |
