# GPU 混合压测脚本说明

本目录提供 GPU 混合压测自动化脚本，用于执行 GPU 压测和周期性 kill（可选），并通过 `nvidia-smi` + `dmesg` 监控掉卡。套件内不再做网口打流；GPU 压测期间的网络压测由工程并行拉起的 `net_perf` 负责。

## 脚本

- `gpu_mixed_stress_auto.py`：主控脚本
- `gpu_press.sh`：脚本压测模式示例（可选）
- `gpu-burn/`：内置 gpu-burn 源码与构建文件（如需用 GPU Burn 压测）

## 依赖与权限

- 需要 root 权限运行：`sudo python3 gpu_mixed_stress_auto.py ...`
- 系统命令依赖：
  - `nvidia-smi`
  - `dmesg`（使用 `dmesg -w` 跟随）
  - `fuser`（killer 模式使用：`fuser -kv /dev/nvidia*`）
  - （可选）`ipmitool`（如启用 SEL 采集相关逻辑）

## 日志输出

每次运行在 `--log-dir`（默认 `--workdir/logs`）下自动创建会话目录：

```
logs/
  20260904_103000_scenario/          # 或 scenario_kill / random / only_kill
    RESULT.txt                       # 首行 PASS/FAIL
    summary.log
    control/                         # 总控与监控
      runner.log
      press.log
      monitor.log
      dmesg_follow.log
      killer.log                     # 启用 killer 时
      ipmi_sel.log
      temp.log                       # Switch 温度/频率，以及 GPU 温度
      diagnostics.log                # diag_profile=1 时
    temps/                           # Switch 温度/频率，以及 GPU 温度
      temperature.csv
      temperature.jsonl
      gpu_temperature.csv
      temperature_summary.json
    phases/                          # 各压测阶段 tee 输出
      P2P_NCCL_IPERF_1_p2p.log
      P2P_NCCL_IPERF_1_nccl.log
      BURN_IPERF_1_burn.log
      ...
    events/                          # 掉卡等事件 dump
      dmesg_gpu_event_*.log
```

查阅建议：先看 `RESULT.txt` → `control/runner.log` / `control/monitor.log` → 对应 `phases/`。

说明：

- `--log-dir` 为日志根目录，每次运行会再嵌一层时间戳会话目录
- 测试结束后会自动删除会话下的 `.cache/diagnostics_tool/`（diagnostics 解压缓存）
- 默认每 60 秒采集全部 Switch 温度（`pvt getall`）和频率（`sysinfo` 的 CPU/APB/XBAR MHz）。有 GPU 时同时写入 `temps/gpu_temperature.csv`。`--temp-interval` 可改间隔，`--no-switch-temp` 只关闭 Switch 采集。频率基线取该 Switch 首次采集值，调试版本可以不是常见的 1.2GHz。之后频率低于基线时，`control/temp.log` 和 `control/runner.log` 记 WARNING。采集异常只记录，不改本次 PASS/FAIL，也不中断执行

## 配置文件（JSON/TOML）

支持通过 `--config` 从配置文件传参（命令行参数优先级高于配置文件）。配置文件支持两种格式：

- 直接在顶层写参数
- 或者使用 `{"args": {...}}` 包一层（两种都支持）

路径说明：

- `--workdir` 默认是脚本所在目录（本目录）
- 配置里或参数里给到的相对路径（例如 `--press ./gpu_press.sh`、`--iperf-script ./iperf_press.sh`、`--diag-zip ./xxx.zip`、`--log-dir ./logs`）都会以 `--workdir` 为基准进行解析

使用方式：

```bash
sudo python3 gpu_mixed_stress_auto.py --config ./mixed_stress_config.json
```

配置文件勿命名为 `config.json`：diagnostics 会读取 **CWD 下的 config.json**，与压测配置撞名会报 `KeyError: 'debug'`。本目录已改为 `mixed_stress_config.json`（杀进程场景见 `mixed_stress_config_kill.json`）。脚本执行 diagnostics 时 cwd 固定为工具解压目录。

**配置继承（避免路径配两次）：** 子配置可用 `extends` / `base` 指向基配置，只写差异项；相对路径相对「子配置所在目录」。

```bash
# 正常场景（维护 p2p/nccl/burn/diag/iperf 等路径）
sudo python3 gpu_mixed_stress_auto.py --config ./mixed_stress_config.json

# 杀进程场景（继承上面路径，只覆盖 kill 相关项）
sudo python3 gpu_mixed_stress_auto.py --config ./mixed_stress_config_kill.json
```

`mixed_stress_config_kill.json` 示例：

```json
{
  "extends": "./mixed_stress_config.json",
  "kill_in_scenario": true,
  "phase_duration": 7200,
  "no_burn": true
}
```

示例（JSON，完整基配置）：

```json
{
  "plan": "scenario",
  "kill_in_scenario": true,
  "dmesg_pattern": "GPU has fallen off the bus|Xid|RmInitAdapter failed|rm_init_adapter|CmpltTo",

  "diag_profile": 0,

  "iperf_bdf1": "0a:00.0",
  "iperf_bdf2": "0a:00.1",
  "iperf_base_ip": "10.0.0",
  "iperf_time": 200,
  "iperf_parallel": 1,

  "phase_duration": 7200,
  "phase_p2p_nccl_repeats": 2,
  "phase_burn_repeats": 2
}
```

字段说明：

- `iperf_bdf1`：本机网口1 的 PCI BDF（例如 `0a:00.0`）
- `iperf_bdf2`：本机网口2 的 PCI BDF（例如 `0a:00.1`）
- `diag_profile`：diagnostics 开关：`0` 关闭；`1` 自动设置（测试前仅执行一次）
- `gpu_count`：可选，掉卡检测基准 GPU 数量。未指定时会自动探测（优先 `CUDA_VISIBLE_DEVICES`，否则 `nvidia-smi -L`；探测失败才回退默认值）

## 模式与退出规则

### 1) plan=random（默认）

随机在两类负载间切换：

- P2P + NCCL
- GPU Burn

> 此模式与早期脚本逻辑保持一致，适合快速跑混合负载。

### 2) plan=scenario（推荐）

按阶段执行（每个阶段默认 2 小时）：

- 阶段 A：P2P +（可选）NCCL + iperf
- 阶段 B：（可选）GPU Burn + iperf

可用 `--no-nccl` / `--no-burn` 控制只跑部分场景。

### 3) 仅 kill（only-kill）

只执行 `fuser -kv /dev/nvidia*` + 监控，不启动压测命令：

```bash
sudo python3 gpu_mixed_stress_auto.py --only-kill
```

### 退出规则

#### 未加 `--kill-in-scenario`

- scenario 下：只要压测命令（p2p/nccl/burn/iperf）异常退出（返回码非 0）会立即退出（exit_code=1）

#### 加了 `--kill-in-scenario`

- 认为 kill 会影响命令稳定性，因此不以“单次命令失败”作为退出依据
- 只要判定“掉卡”就退出（exit_code=2）
- 另外增加“持续失败”判定，避免一直跑但任务已不可用（exit_code=1）：
  - p2p 与 nccl 均连续失败 >= 10 次
  - iperf 连续失败 >= 10 次
  - burn 连续失败 >= 10 次

说明：

- killer 影响窗口默认为 10 秒：窗口内若判断本次失败可能由 kill 引起，会忽略该次失败计数
- 日志会打印“捕获异常计数：第几次/还剩几次触发退出”，便于观察当前距离阈值还有多少次

### 掉卡判定（monitor.log 可见）

当前只使用“GPU 数量减少”来判定掉卡：

- **GPU 数量减少**：`nvidia-smi -L` 的 GPU 数量连续 10 次小于基准数量后判定

基准数量来源优先级（高→低）：

- `--gpu-count`
- 配置文件 `gpu_count`
- `nccl_cmd` 中的 `-g`（若显式写了）
- 自动探测（优先 `CUDA_VISIBLE_DEVICES`，否则 `nvidia-smi -L`）
- 默认值 8

如果 `nvidia-smi -L` 的初始数量与基准数量不一致，会打印 warning。

> 触发掉卡后，是否需要额外 dmesg 关键字匹配，取决于是否加了 `--kill-in-scenario`。

### dmesg 关键字

默认关键字（支持 `|` 或 `,` 分隔多个）：

- `GPU has fallen off the bus`
- `NVRM`
- `Xid`
- `RmInitAdapter failed`
- `rm_init_adapter`
- `CmpltTo`

可通过 `--dmesg-pattern` 自定义：

```bash
--dmesg-pattern "GPU has fallen off the bus|NVRM|Xid|pcie bus error|AER"
```

说明：

- dmesg 跟随默认不会逐行刷屏；每 10 秒打印一次“alive”，首次命中关键字后会记录并退出 dmesg 跟随线程，避免 `NVRM` 等日志刷屏导致 I/O 拖慢。

## diagnostics（可选）

脚本支持在压测开始前执行一次 diagnostics 工具（例如 crosslink 配置），通过以下参数控制：

- `--diag-profile 0/1`：0 关闭；1 开启（仅在启动时执行一次）
- `--diag-zip`：diagnostics 工具 zip 包路径（相对路径以 `--workdir` 为基准）
- `--crosslink`：与全工程统一，三种写法。未传则不配置 fabric
  - `auto`：先看 `port all`。已有 F-USP/F-DSP 则不改；否则 `cs get` 自动选两片各一口再 `cs set`
  - `crosslink.json`：先看 `port all`。已有 F-USP/F-DSP 则不改；否则按配置文件 `cs set`
  - `"0 20 0 1 4 0"`：先看 `port all`。已有 F-USP/F-DSP 则不改；否则六个整数直接 `cs set`
- `--diag-cs-config`：兼容旧参数，等同 `--crosslink <json>`

## 常用命令示例

### 1) scenario：P2P+NCCL+iperf（2h×2）+ burn+iperf（2h×2）

```bash
cd /opt/stress_for_verification/mixed_stress
sudo python3 gpu_mixed_stress_auto.py \
  --plan scenario \
  --iperf-bdf1 0a:00.0 --iperf-bdf2 0a:00.1 --iperf-base-ip 10.0.0 \
  --phase-duration 7200 \
  --phase-p2p-nccl-repeats 2 \
  --phase-burn-repeats 2
```

### 2) scenario：只跑 P2P+iperf（不跑 NCCL / 不跑 burn）

```bash
sudo python3 gpu_mixed_stress_auto.py \
  --plan scenario \
  --no-nccl --no-burn \
  --iperf-bdf1 0a:00.0 --iperf-bdf2 0a:00.1 --iperf-base-ip 10.0.0 \
  --phase-duration 7200 \
  --phase-p2p-nccl-repeats 2
```

### 3) scenario：启用 kill（只掉卡才退出）

```bash
sudo python3 gpu_mixed_stress_auto.py \
  --plan scenario \
  --kill-in-scenario \
  --iperf-bdf1 0a:00.0 --iperf-bdf2 0a:00.1 --iperf-base-ip 10.0.0
```

## internal 默认命令路径提示

当 `--press-mode internal`（默认）时，脚本会直接执行以下三类命令：

- `--p2p-cmd`（默认路径可能因环境不同需要修改）
- `--nccl-cmd`（默认路径可能因环境不同需要修改；`-g` 会按上述 GPU 数量基准自动追加/同步）
- `--nccl-random-gpus`：NCCL **每轮**随机抽部分 GPU
  - 空：关闭（默认，全卡跑 NCCL）
  - `4`：每轮固定随机抽 4 张
  - `2-6`：每轮先随机张数∈[2,6]，再随机抽卡
  - 实现：设 `CUDA_VISIBLE_DEVICES` 并同步 `all_reduce_perf -g`
  - **仅影响 NCCL**；P2P / burn / 掉卡基准仍用全卡 `gpu_count`
- `--burn-cmd`（默认路径可能因环境不同需要修改）

如果你希望使用本目录内的 gpu-burn，可显式指定：

```bash
sudo python3 gpu_mixed_stress_auto.py --plan scenario --burn-cmd "./gpu-burn/gpu_burn 200"
```

## 退出码

- `0`：正常结束（例如达到 `--duration` 或场景跑完）
- `1`：命令报错退出（未加 `--kill-in-scenario` 的 scenario）；或 killer 模式下持续失败（p2p/nccl/iperf 连续失败达到阈值）
- `2`：判定掉卡退出
- `130`：用户 Ctrl+C 中断
- `143`：收到 SIGTERM 退出
