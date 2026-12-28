# PCIe LT Loop Test 使用说明

本目录脚本用于对 **PCIe Switch 的 USP / DSP** 做 Link Training 循环测试（Intel lt_loop Type0~7），并生成日志与 JSON 报告。

拓扑：`RP -> USP -> DSP -> EP`。链路主控在 Downstream 端（RP 管 RP-USP，DSP 管 DSP-EP）；电源/SBR 打在被测端口自身。

## 脚本

- `pcie_lt_test.py`：主入口（`core/` 模块化实现）
- `core/map_switch_port_bdf.py`：Switch diagnostics Port ↔ Host PCI BDF 映射
- `pcie_lt_test_dsp.py`：历史单体拷贝，已废弃

## 依赖与权限

- 需要 root 权限（读取/写入 PCIe 配置空间等）：请用 `sudo` 运行
- 依赖系统命令：`setpci`、`lspci`（一般来自 `pciutils`）
- （可选）网卡打流还需要：`ip`、`ss`、`iperf3`
- 脚本启动前会检查并尝试停止 Xorg/显示服务；若无法停止会直接退出

## 基本用法

```bash
sudo python3 pcie_lt_test.py --list
sudo python3 pcie_lt_test.py --config ./lt_loop_config.json --auto-devices --min-auto-dsp 1 --all
sudo python3 pcie_lt_test.py --config ./lt_loop_config.json --auto-usp --all
sudo python3 pcie_lt_test.py --config ./lt_loop_config.json --auto-devices --auto-usp --min-auto-dsp 1 --all
sudo python3 pcie_lt_test.py -d 0000:03:00.0 --all
```

- `--auto-devices`：只收集下游挂了外设的 **DSP**
- 命令行写了 `-d`/`--device` 时，只测指定设备；入口默认带上的 `--auto-devices` 不再生效。BDF 会规范成 `0000:bb:dd.f`，`0000:a9:0.0` 按 `0000:a9:00.0` 执行
- `-d` 与 `--auto-devices` 都跳过两类 DSP：下游全是 Switch 虚拟功能，或下游没有设备。虚拟功能是 vendor `0x205e` 且 device id 为 `0000`/`0010`/`0020`/`0030`。同 vendor 的其它 device id（`5104`/`5144`/`5048` 以及后续型号）都算 Switch 口。`--switch-device-id` 留空即全部接受；要只测某几款时再写成 `5104,5144`
- `--auto-usp`：只发现 **USP**（可单独使用）
- 两个都加：两者都收集；**每个模式内先跑完所有 DSP，再跑 USP**
- **DSP 和 USP 的并行度都由 `-j` / `--parallel` 控制**（默认 `-j 1` 串行）

USP 相关测试（SBR/D3hot 等）会影响下游 EP；同场混测时已按 DSP→USP 分阶段调度。

**并行说明（默认串行）：**
- **默认 `-j 1`**：所有模式按 device **串行**执行
- **并行**：`--parallel`（等价 `-j 0`，全部 device）或 `-j N`
- **Type2**：并行时全局 `/sys/bus/pci/rescan` 与 port rescan **仍串行加锁**
- **Type0 SBR / Type3 D3hot**：跟 `-j`。`-j 1` 串行，`-j 0` 全并行。USP Type0 并行时各口先做完脉冲和「rescan 前 EP 不可读」，再共用一次 `pci_rescan`。`pci_rescan` 与 diagnostics 的 LTSSM 查询仍全局加锁
- **整场驱动策略**：仅当本场 mode **含 Type0/2/3**（SBR / LinkDisable / D3hot）时关 `drivers_autoprobe`、unbind 外设 EP，并用 `driver_override=pcie_lt_nobind` 阻止自动绑定（整场开头**仍保留 MEP**）。只跑 Type1/4/5/6/7 时**不解绑**外设驱动。结束清 override、恢复 autoprobe
- **UART 与 MEP 共存**：LTSSM 优先串口 `lt_his`，失败可回退带内；平常保留 MEP，失败现场可 dump fwlog
- **AER CE 提示**：开跑前采宿主机 `aer_dev_correctable` + 串口 `aer all`；每个 Type 测完再采并对比。有新增 CE 只打 WARNING 并写入 `logs/<session>/aer_ce/`，**不作判定**
- **MEP 临时卸载**：仅在 **USP SBR / Link Disable**（以及同类会断树/断链的操作）**前**卸 MEP 并 sysfs remove，避免复位/断链时仍有 NVMe 数据交互把系统搞挂；操作后再 revive。与是否开 UART 无关
- **USP Type0 / Type2 / Type3**：恢复后重新 bind MEP。Type2/Type3 的 LTSSM：UART 优先串口，否则带内

并行风险：多路同时复位/掉链路可能放大 AER。不稳保持默认串行即可。

端口类型默认按 PCIe Express Capabilities Port Type 自动识别（USP=5, DSP=4/6/8）。可用 `--no-auto-detect --port-type DSP` 强制覆盖。

## 八种模式（Switch USP/DSP）

| Type | 操作点 | 关键断言 |
|------|--------|----------|
| 0 SBR | DSP/USP 的 Bridge Control bit6（Secondary Bus Reset） | 见下方 Type0 说明。USP 需要内核 `pci=assign-busses` |
| 1 Retrain | DSP 或 USP 上游 RP 的 LnkCtl Retrain | 宽度/速率不降；有 LnkCap.DLLLARC 才要求 DLL Active |
| 2 Link Disable | 同上 Link Disable bit。Disable 前可再 unbind；Enable 并枚举后只允许 MEP NVMe bind | 链路 down 且下游配置空间不可读；Enable 后 **pci rescan**，再等下游恢复 |
| 3 D3hot | **PMCSR**：DSP 测试只写下游每个带 PM Cap 的功能（含 GPU 音频功能），DSP 保持 D0；USP **只写自身**。回到 D0 后只恢复 MEP | 协议由链路上游组件发起 `PM_Enter_L1`。缺 PM Cap 则跳过。多功能设备必须全部进 D3hot 才会进 L1。USP D3hot 时下游掉枚举；回 D0 不降速/降宽。**驱动**：整场已含 Type3 时开头就会 unbind 全部外设 EP（保留 MEP）；单口操作前再按 DSP/USP 规则 detach，结束后仍只 bind MEP |
| 4 TxEq | DSP/RP 的 PerformEq (RW1SC) | **每档** Gen1 置 PerformEq（**不等**自清）→ 切 Gen3/4/…/Max。Current 未到目标 Gen 即失败，不再用 LTSSM 翻盘。已到目标后 LTSSM 未见 Equalization 只告警（能力不足 Gen3 则跳过；Type5 才是纯切速） |
| 5 Speed All | DSP/RP Target Speed + Retrain | Gen1..min(DSP,EP) Cap 全路径 |
| 6 Speed MinMax | 同上 | Gen1 ↔ Max ↔ Gen1 |
| 7 ASPM L1 | **链路两端 LnkCtl**（DSP+EP 或 RP+USP） | 两端 LnkCap 都要报 L1 才写；两端都写成 ASPM=L1 后再关闭；缺一端则跳过 |

- 选定设备后、任何 SBR / unbind 之前，先检查本场端口：宿主机 LnkSta 已起来，DSP/USP 下游外设配置空间可读；有 Port 映射时再读 Switch `port N` 的 Link Status / Width。残留断链（例如 DSP `x0`、下游 EP 头 `0xff`）直接停测，并写出该口当前状态。显式 `-d` 只检查指定口。
- 整场开始、每个 mode 开始、每一轮 loop 执行前/后都会检查链路：DUT 配置空间可读、非 training、width/speed>0；**仅当 LnkCap 报 DLLLARC 时**才要求 DLL Active（部分 USP 不报 DLLLARC，LnkSta 常为 `DLActive-`，这不表示链路失败）。DSP 还要求下游 EP 可读。width 低于该 mode 开始时的基准即 FAIL，立刻停该模式。
- 能力/环境不满足时记为 **SKIP**（不算 success）：如 Type7 两端 LnkCap 均无 ASPM L1、Type4 共同能力 < Gen3、Type3 缺 PM Cap。汇总里有 `skipped=`；仅有 skip 无 fail 时 `RESULT.txt` 为 `SKIP`（exit 0）。
- 因其它设备失败触发全局 stop 而中断的口记为 **ABORT**（`aborted=`），即使前面已有成功轮也不打 PASS，**不算本口 FAIL**；根因看 `failed_devices` 与对应 `device.log` 里的 `[ERROR]`。

### Type0 SBR（对齐 PCIe Conventional Reset）

Bridge Control bit6 把该桥的 **secondary 接口**送进 Conventional Reset。桥自身配置空间仍可读；软件负责再枚举。规范**不要求**下游功能设备的 Memory BAR/MMIO 在父桥也一起复位时仍然可用。

| 被测端口 | 复位范围 | 软件动作 | 通过标准 |
|----------|----------|----------|----------|
| **DSP** | 仅该 DSP 的 secondary bus（下游 EP） | 复位前 unbind（非 MEP 的 NVMe 再 sysfs remove）；复位后 rescan、D0；**仅 MEP 可 bind** | DSP 可读，下游配置空间再枚举；外设驱动保持卸除 |
| **USP** | USP 下游整棵 Switch 树（所有 DSP + EP） | 复位前 unbind（NVMe 再 sysfs remove；GPU 只 unbind、不 remove，以便断言配置空间掉线）；复位后 rescan + 配置空间，**只恢复 MEP NVMe** | USP 可读；rescan 前外设 EP 配置空间不可读；rescan 后 DSP/EP **配置空间**恢复。**不检查、不恢复 GPU/数据盘功能**。Switch 虚拟功能 `205e:0000/0010/0020/0030` 不参与「掉枚举」断言；级联 Switch 要参与 |

USP SBR 后 GPU 配置空间可能回来，但 Memory BAR 常仍为 `0xff`，nvidia/nvme bind 会失败或打 dmesg；要恢复功能一般需要 **reboot**。这是复位域（父 DSP 与 EP 同时复位）的结果，不是测试漏恢复。

金标准对照：`LT_LOOP/LoopTest` 的 `test_pcie_sys_rst_003` 只断言 USP 可读 + rescan 前 EP 配置空间不可读。

## 日志输出

每次运行在 `--log-dir`（默认 `./logs`）下自动创建会话目录：

```
logs/
  20260904_101530/                 # 会话：YYYYMMDD_HHMMSS
    RESULT.txt                     # 首行 PASS/FAIL，便于快速扫结果
    summary.log                    # 汇总统计
    run.log                        # 总控日志
    devices/
      DSP_0000-17-00.0/
        device.log                 # 该端口 Type0~7 详细日志
        report.json                # 该端口 JSON 报告
      USP_0000-16-00.0/
        device.log
        report.json
```

查阅建议：先看 `RESULT.txt` → 失败再进对应 `devices/<PORT>_<BDF>/device.log`。

```bash
sudo python3 pcie_lt_test.py --config ./lt_loop_config.json
```

命令行参数优先级高于配置文件。`device` 支持 BDF、逗号分隔、文件路径或 `@file`。

## Switch Port ↔ BDF 与 LTSSM

**默认 diagnostics**：与 reboot / mixed_stress / multi_stress 共用 `comm/tools/` 里的包，包名只写在 `comm/config/lab_config.yaml` 的 `diagnostics_tools`。首次使用自动解压到 `lt_loop_test/.cache/diagnostics_tool/<包名>/`。也可用 `--diagnostics` / `DIAG_HOME` 覆盖。

注意：diagnostics 会在 **当前工作目录** 找 `config.json`。本目录测试配置已命名为 `lt_loop_config.json`，避免与 diagnostics 自带 `config.json` 冲突。脚本调用 diagnostics 时也会把 cwd 设到工具目录。

在已安装 / 自带 diagnostics 的机器上（root）：

```bash
# 列出 switch（推荐 -m；根目录 shim 也可）
sudo python3 -m core.map_switch_port_bdf --list

# 映射全部 switch（自动找 diagnostics；表内含 LTSSM 命令）
sudo python3 -m core.map_switch_port_bdf

# 只映射 index=0，并写 JSON（含每口 ltssm_cmd）
sudo python3 -m core.map_switch_port_bdf -i 0 -o /tmp/port_bdf.json
sudo python3 -m core.map_switch_port_bdf --diagnostics /opt/diagnostics_debug_ubuntu_x86_64_20260306/diagnostics -i 0

# 按 BDF 反查 Port，打印 LTSSM 命令；加 --dump 执行一次状态机（-c 1）
sudo python3 -m core.map_switch_port_bdf --ltssm-bdf 0000:17:02.0
sudo python3 -m core.map_switch_port_bdf --ltssm-bdf 0000:17:02.0 --dump

# 已知 switch/port 时直接查看（务必带 -c 1；不加 -c 工具默认采 16 次）
sudo python3 -m core.map_switch_port_bdf -i 0 --ltssm-port 8 --dump
# 等价: ./diagnostics -i 0 ltssm -p 8 -c 1
```

匹配规则：`diagnostics port N` 的 Primary/Secondary Bus 与 PCI Bridge 的 PRIMARY_BUS/SECONDARY_BUS 一致 → 该 Bridge BDF 即 Port BDF；Secondary Bus 上的设备列为 Downstream。EP BDF 反查 LTSSM 时映射到其上游 Port。

注意：`diagnostics` 的 `port` 查询**必须串行**（工具非并发安全）；并发会导致多个 Port 映到同一 BDF。`--list` 若漏 switch，会再 probe `-i N port all` 补齐。

`pcie_lt_test.py` 开跑时若本机有 diagnostics，会写入会话目录 `port_bdf.json`，并在日志中打印每个测试 BDF 对应的 `diagnostics -i N ltssm -p P -c 1`；失败时默认 dump：

- `ltssm_<BDF>.txt`：状态机（配置 UART 后优先串口 `lt_his`；未配串口则带内 diagnostics）
- `fwlog_cur_i<N>.txt` / `.bin`：仅非 UART 模式；`./diagnostics -i N fwlog cur`

### UART（测试中优先串口；开跑前仍要带内）

**开跑前**：带内 MEP 必须正常（`diagnostics --list` / `port all`），用来建 **Port↔BDF**（否则不知道 BDF 对应哪个 diagnostics port，也就算不出 `lt_his` 的 station/id）。建图失败直接退出。

**建图之后**：MEP **保持绑定**（与 UART 共存）。测试中 LTSSM 优先 UART。仅 USP SBR / Link Disable 等操作前临时卸 MEP（防 I/O 异常），事后 revive。

**并行**：同一 tty **禁止并行**（同 Switch 多 DSP 的 `lt_his` 会排队拿锁）；两颗 Switch 两根串口可并行。

对齐 `server_sanitytest`：扫 `ttyUSB*`/`ttyACM*`，`diagnostics -uart <dev> -b 230400 devinfo` 认 **Switch ID**。

```json
"serial_enable": true,
"serial_port": "auto",
"serial_baud": 230400,
"serial_timeout_s": 5.0,
"serial_password": "sudo@2025",
"serial_port_by_switch": {}
```

或 `--serial`。`serial_port_by_switch` 键为 **Switch ID**。映射写入 `uart_switch_map.json` / `port_bdf.json`。`lt_his`：**station=`port all` 的 Stn**；**id=`port%modulus+1`**，`modulus` 按站间距自动 **4**（x4 四槽）或 **8**（x2 八槽）。例：站间距 4 时 Port 8 → `lt_his 2 1`；站间距 8 时 Port 16 → `lt_his 2 1`（不是 4）。需 `pyserial`。

**Type5/6 切速判定**：仍优先用 LnkSta Current==Target 采样（快）。仅当对端是 **NVIDIA / AMD / Intel GPU**（vendor `10de`/`1002`/`8086` 且 class `03h`），并且寄存器失败、**Current 已落到 Gen1** 时，才读 LTSSM 兜底。网卡、NVMe 和其它 EP 落到 Gen1 或停在 Gen2/3/4 都直接失败。STATE 号越小越新；历史按 **组** 分段（Gen 变化或 `Recovery.Speed` 开新组）。只在 **当前组 + 上一组** 内找 `L0@Gen目标` / `Recovery.Speed@Gen目标`。

## 网卡打流

Type0/2/3/7 不打流（会打断或掉链路）。其余模式可用 `--iperf-local-bdf` / `--iperf-peer-bdf`。

## 退出行为

任意 device 任意模式 `failed > 0` 即以退出码 1 结束。`Ctrl+C` 为 130。

## 风险提示

Link Disable / SBR / USP D3hot 会打断 PCIe 链路或整棵 Switch 树，可能掉卡或 AER。不要对系统盘/管理网口对应链路执行。

整场开始已卸掉外设驱动且不再 bind。**USP Type0 SBR** 后 GPU/数据盘往往只剩配置空间；要恢复功能一般需要 **reboot** 或手动 bind。
