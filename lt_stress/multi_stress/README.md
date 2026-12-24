# multi_stress 使用说明

可配置的 GPU 循环压测：按任务轮替（串行）或并发执行，支持总时长 / 单项时长自定义，每轮检查 GPU 与 dmesg，并按间隔记录全部 Switch 温度和频率，最后汇总各轮结果。

## 脚本

- `multi_stress.py`：入口
- `multi_stress_config.json`：默认配置（请按环境改工具路径）
- `core/`：配置解析、任务执行、健康检查、温度采集、汇总

## 依赖

- root 推荐（写 `/dev/kmsg` marker、读 dmesg、跑 diagnostics）
- `nvidia-smi`
- `dmesg`
- （可选）Switch：`diagnostics`（启动时 `--list` 收集并打印全部 Switch；定时 `pvt getall` 采温、`sysinfo` 采频率）

## 默认压测项（均可改）

| 名称 | 默认时长 | 工具 |
|------|----------|------|
| p2p | 30m | p2pBandwidthLatencyTest |
| all_reduce | 30m | all_reduce_perf |
| alltoall | 30m | alltoall_perf |
| gpu_burn | 30m | gpu_burn |

说明：工具正常退出（rc=0）且单次很快结束时，会在单项时长窗口内自动重启，直到凑满配置时长。非 0 退出（含 rc=127 命令不存在）立即判该项失败；`stop_on_fail` 为真时停止整场，不再空转到窗口结束。`gpu_burn` 会按剩余窗口重写秒数参数，并在二进制所在目录启动（该目录需要 `compare.ptx`；缺失且存在 Makefile / compare.cu 时会尝试生成）。相对路径的 `gpu_burn` 会改写成绝对路径，避免切换目录后找不到可执行文件。任务输出同时写入该项日志和当前终端，每行带 `[任务名]` 前缀；用回车刷新的进度大约每秒打印一次。

## 执行模式

- `serial`（默认）：一轮内按顺序跑完 a→b→c→d，然后做健康检查，再进入下一轮
- `parallel` / `concurrent`：一轮内四项同时跑满各自时长，全部结束后健康检查，再进入下一轮

循环直到达到总时长（默认 `72h`），或 `stop_on_fail` 触发提前退出。

## 快速开始

```bash
cd /path/to/stress/multi_stress
# 编辑 multi_stress_config.json 中的工具路径后：
sudo python3 multi_stress.py --config ./multi_stress_config.json
```

### 命令行覆盖示例

```bash
# 串行 72h，每项 30min
sudo python3 multi_stress.py --config ./multi_stress_config.json \
  --mode serial --duration 72h --item-duration 30m

# 并压 24h，自定义单项时长
sudo python3 multi_stress.py --config ./multi_stress_config.json \
  --mode parallel --duration 24h \
  --job 'p2p:30m:/path/p2pBandwidthLatencyTest' \
  --job 'all_reduce:30m:/path/all_reduce_perf -b 8 -e 4G -f 2 -g 8' \
  --job 'alltoall:45m:/path/alltoall_perf -b 8 -e 4G -f 2 -g 8' \
  --job 'gpu_burn:30m:/path/gpu_burn 1800'

# 只用配置里的部分任务
sudo python3 multi_stress.py --config ./multi_stress_config.json \
  --disable-job alltoall --duration 12h
```

### 常用参数

| 参数 | 含义 | 默认 |
|------|------|------|
| `--mode` | `serial` / `parallel` | serial |
| `--duration` | 总时长（`72h`/`259200`） | 72h |
| `--item-duration` | 默认单项时长 | 30m |
| `--temp-interval` | Switch 温度/频率采样间隔 | 60s |
| `--gpu-count` | GPU 数（同步 nccl `-g`；0=探测） | 配置/探测 |
| `--job name:dur:cmd` | 追加/覆盖任务 | - |
| `--disable-job NAME` | 禁用任务 | - |
| `--stop-on-fail` / `--no-stop-on-fail` | 任一轮失败是否停 | 停 |
| `--stop-on-drop` / `--no-stop-on-drop` | GPU 掉卡是否判失败 | 是 |
| `--dmesg-pattern` | 每轮结束后扫描关键字 | 见配置 |
| `--no-switch-temp` | 关闭 Switch 温度和频率 | 关 |
| `--diag-zip` | diagnostics zip 路径 | 见配置 |
| `--crosslink` | 设置 fabric。一个参数：`auto`、json 路径，或引号里的 6 个整数 | 不设置 |
| `--no-fabric` | 不设置 fabric | 不设置 |

## Fabric

开跑前用 `diagnostics -i 0 cs get` 打印每颗 Switch 的可用口。默认不改当前 fabric。

设置时先 `cs clear`，再 `cs set`：

```bash
# 不设置，只查看可用口
sudo python3 multi_stress.py --config ./multi_stress_config.json --no-fabric

# --crosslink 只占一个参数：auto / json / 六个整数
sudo python3 multi_stress.py --crosslink auto \
  --config ./multi_stress_config.json --duration 72h
sudo python3 multi_stress.py --crosslink /path/crosslink.json \
  --config ./multi_stress_config.json --duration 72h
sudo python3 multi_stress.py --crosslink "0 20 0 1 4 0" \
  --config ./multi_stress_config.json --mode serial
```

配置文件里同样用一个 `fabric` 字段：`"off"` 不设置，`"auto"` 自动选口，字符串路径表示 json，六个整数表示参数。clock `0` 是 `SYS_CLK`，`1~7` 对应 `STATION0~6`。结果写在会话目录的 `fabric.json`。

时长支持：`30m`、`72h`、`1d`、纯秒数。

## 每轮健康检查

每轮任务结束后：

1. `nvidia-smi -L` 对比基线 GPU 数量（掉卡则本轮 FAIL）
2. 扫描 **本轮 marker 之后** 的 dmesg 关键字并记录（单独命中 `CmpltTo` 等**只记日志**，与掉卡组合才强化失败判定）
3. 落盘 `rounds/round_XXXX/health/`

## 温度与频率记录

后台按 `--temp-interval`（默认 60 秒）采集 **全部 Switch** 温度和频率。机器上有 GPU 时，同一间隔再记各卡温度：

1. `diagnostics --list` 枚举所有 Switch  
2. 对每个 Index 执行 `diagnostics -i <index> pvt getall`，记录各 TS 与 Max TS  
3. 对每个 Index 执行 `diagnostics -i <index> sysinfo`，记录 CPU / APB / XBAR 的 MHz  
4. `nvidia-smi --query-gpu=index,name,uuid,temperature.gpu`；没有 GPU 则跳过  

每颗 Switch 第一次成功采到的频率作为基线。常见 XBAR 频率是 1200MHz，调试版本可以改成其他值，基线按首次采样记录。之后任一频率低于该基线时，在 `control/temp.log` 和 `control/runner.log` 记 WARNING。采集异常也只记日志，不改本轮 PASS/FAIL，也不中断执行。`--no-switch-temp` 只关闭 Switch 采集，GPU 温度仍会记录。

写入：

- `temps/switches_list.json`：list 结果  
- `temps/temperature.csv` / `temperature.jsonl`：各 Switch 温度和频率采样  
- `temps/gpu_temperature.csv`：各 GPU 温度采样  
- `temps/temperature_summary.json`：最近采样、频率基线、降频记录和 GPU 最高温度  

```text
Index/Name    SwitchID    ...    PCIAddr         Type
0) SD85144    0           ...    0000:21:00.0    Switch
1) SD85144    1           ...    0000:93:00.0    Switch
```

## 日志结构

```
logs/
  20260918_103000_serial/
    RESULT.txt                 # PASS/FAIL
    summary.json / summary.log
    rounds_summary.csv         # 各轮汇总表
    control/
      runner.log
      temp.log
      config_resolved.json
    rounds/
      round_0001/
        p2p.log / all_reduce.log / ...
        round_result.json
        health/
    temps/
      temperature.csv
      temperature.jsonl
```

查阅：先看 `RESULT.txt` → `rounds_summary.csv` → 失败轮的 `round_result.json` / 对应 `*.log`。

## 配置文件字段

可用顶层字段，或 `jobs` 数组（推荐）：

```json
{
  "mode": "serial",
  "duration": "72h",
  "item_duration": "30m",
  "temp_interval": "60",
  "jobs": [
    {"name": "p2p", "cmd": "/path/p2pBandwidthLatencyTest", "duration": "30m"},
    {"name": "all_reduce", "cmd": "/path/all_reduce_perf -b 8 -e 4G -f 2 -g 8", "duration": "30m"}
  ]
}
```

也支持扁平字段：`p2p_cmd` / `all_reduce_cmd` / `alltoall_cmd` / `burn_cmd`。

命令行参数优先于配置文件。
