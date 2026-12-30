# server_sanitytest

整机测试组（Server Sanity）自动化工程：固件烧录、reboot 压测、GPU/网卡性能、LT/mixed 压测与 workflow 编排。  
（原目录名 `reboot_new_20260724`；入口仍为 `sanitytest.py`。）

## 第一次使用

推荐入口只有 `sanitytest.py`。先改自己的机器信息，再按下面三条之一执行。

1. 先看有哪些用例，不连机器：
   ```bash
   python3 sanitytest.py switch_stress_main --list
   python3 sanitytest.py gpu_perf_main --help
   ```
2. 在一台机器上短测：
   ```bash
   python3 sanitytest.py gpu_perf_main HOST USER PASS --quick
   python3 sanitytest.py switch_stress_main HOST USER PASS --priority P0
   ```
   人就在 GPU 机器上时，把 `HOST USER PASS` 换成 `--local`。
3. 跑整条发布线：先把 `comm/config/workflow.example.yaml` 里的地址和口令改成目标机器，再执行：
   ```bash
   python3 sanitytest.py run --job comm/config/workflow.example.yaml --list-steps
   python3 sanitytest.py run --job comm/config/workflow.example.yaml
   ```

平台或脚本调用可以用 `sanitytest.py run --job FILE --entry <入口>`。`scripts/run_*.sh` 只是上述命令的包装。结果和失败原因在当次 `artifacts/logs/` 目录，结束时的 `FINAL RESULT` 会写出这个路径。

## 目录约定

- `comm/`：通用通信与基础设施
  - `ssh.py`：SSH 底层（连接、读远端输出、SFTP）与长连接 `SSHClient`（别名 `ssh_client`）。`real_time_output` 经 logger 同时写入控制台与 `.log`（含远端 switchinfo 警告）
  - `ssh_ops.py`：一次性调用（`remotecmd` / `remotecp` / `reboot_host` / `host_isalive` / 本机 `callcmd`）；`remotecmd` 拆分 `connect_timeout` / `cmd_timeout`（超时 124、断连 255）
  - `remote_client.py` / `local_client.py`：兼容转发到 `ssh` / `ssh_ops`（旧 import 与 DUT 上传仍可用）
  - `switchinfo.py`：寄存器级 switchinfo 采集与 AER/DEVSTA 校验，独立 slot 上报 `aer_cmpltto`
  - `serial_check.py`：远端串口命令执行（`--timeout` 控制单条命令等待；`--save` 可落盘原始响应）
  - `resolve_uart_map.py`：按 `diagnostics -uart … devinfo` 的 Switch ID 映射 `/dev/ttyUSB*` ↔ `sw-0`..`sw-3`（最多 4 路）
  - `lane_margin_test.py`：PCIe Switch Rx lane margin（有串口走 `lm`，无串口走带内 `rxm`）；reboot 可选收集，也可独立跑
  - `map_port_bdf.py`：Port ↔ BDF 映射（异常抓取 LTSSM 时使用；Root Port 可回退 USP）
  - `logger.py` / `filemanager.py` / `paths.py`：日志、文件、目录统一入口
- `flash_fw/`：固件来源（执行机本地压缩包 / `.bin`，或 SVN/git）、上传到 DUT、远端串口并行刷写、版本校验
  - `flashfw_main.py`：烧录主控；复用 reboot 的 `collect_switch_inventory` / `resolve_uart_map`；烧录 SSH 跟随 `--flash-timeout`；git 编译 SSH 跟随 `--compile-timeout` / `compile_cmd_timeout`
  - `comm/config/lab_config.yaml`：实验室配置（编译机账号 `compile_*`、`compile_cmd_timeout`、git/svn、diagnostics）
  - `comm/config/fw_products.yaml`：按 platform/project 的 git clone/build/pack 与 svn 路径
  - `comm/config/job.example.yaml`：共用运行参数模板（DUT/固件/modes/timings；入口由 CLI 指定）
  - `comm/job_config.py`：job YAML 加载与扁平化（供 `sanitytest.py run --job --entry`）
  - `flash_fw.py`：DUT 上串口烧录执行，`--flash-timeout` 透传
- `stress/`：重启压测核心（`reboottest_asic.py` / `reboottest/`）
- `gpu_perf/`：GPU 性能测试（自 `/autotest/gpu_perf` 纳入；外置目录仍独立）。入口 `gpu_perf_main`
- `switch_stress/`：双 Switch 八卡 fabric 相对门禁压测（自 `/autotest/switch_stress` 纳入；外置仍独立）。入口 `switch_stress_main`
- `net_perf/`：网卡带宽/时延（自 `/autotest/net_perf_test` 纳入；外置仍独立）。入口 `net_perf_main --mode net|ib`。不写 `--bdf` 时脚本按网线自动配对整机网卡，也可再指定 BDF
- `nvme_perf/`：switch 下 NVMe 单盘/多盘读写，含性能和数据校验。入口 `nvme_perf_main`。默认按 switchinfo 选盘，可用 `--disk` / `--disks` 指定。未挂载盘默认最多测前 4096MB 且不超过盘容量，系统盘不测
- `lt_stress/`：LT loop / mixed / multi 压测（自 `/autotest/lt_loop_mix_stress/stress` 纳入；外置仍独立）。入口 `lt_stress_main --suite …`。默认 `--companion auto`：GPU 压测期间按现场设备决定是否并行盘和网络。`--companion require` 或 `switch_system_burnin` 要求三类负载都在，缺资源清单或设备记 `ERROR`
- `docs/IMPORT_FEATURE.md`：**第三方功能导入规范**（对照 gpu_perf/net_perf，约半天可挂上 CLI + workflow）
- `docs/PLATFORM_CONTRACT.md`：**命名 / result.json / case_id / case_map**（平台与人解析契约；细节以本文为准）
- `comm/config/case_item_catalog.yaml`：脚本稳定 `item_id` 目录（写 `case_map` 前查表，不必先跑一遍）
- `comm/config/workflow_sanitytest.yaml`：多 step 编排模板（含 `case_map` 示例）；`workflow.yaml` 为同内容软链，旧命令仍可用
- `comm/result_contract.py`：`result.json` / `workflow_result.json` 写入与 `case_map` 应用
- `comm/tool_resolve.py`：工具短名 → 搜索 / 校验 / 补全路径（见 `comm/config/tools.example.yaml`）
- `scripts/`：统一启动与清理脚本

## 失败即停止（Fail-fast）停测条件

`--fail-policy`：
- `continue`（默认，旧行为兼容）：除致命错误外继续后续 iteration
- `stop`：任何失败立即停止

**致命错误，即使 `continue` 也强制停测**：
- script / crosslink 阶段失败（且 124/255 不重试）
- `boot_id` iteration 内变化 → `unexpected_reboot`
- IPMI / BMC / PDU 动作失败或状态超时
- switchinfo **致命项**：`switch_or_ep_lost`、`aer_cmpltto`（寄存器级 CmpltTO）
- dmesg 文本命中 `CmpltTO` 或 `device recovery failed / can't recover / Uncorrected (Fatal|Non-Fatal)`
- `host_not_up`（`waitforos` 总超时）、`boot_id_failed`（boot_id 读不到）

**非致命 switchinfo 项（fail-policy=continue 时不会停测）**：
- `driver_lost_or_mismatch`、`current_speed_not_match_cap_speed`、`current_width_not_match_cap_width`
- `ce_error`（CESta）、`devsta_error`（DevSta）、`other_error` 等通用计数槽位

所有错误按 code/stage 聚合写入 `error_msg_summary.json` 与报告 JSON（`--report-file`）。

## 串口命令约定（`--uart-cmd`）

- 多个串口共享同一组命令；多个串口逐个 board 串行，命令间逗号分隔
- 每条命令末尾 token 若为纯数字则作为该条专属超时（秒），否则默认 5s
- 自动在末尾追加 `aer all 5`，若已显式指定则不重复
- 该超时实际透传至远端 `serial_check.py --timeout N`，并附加 10s SSH buffer
- **UART 映射**：每轮用 `diagnostics -uart … devinfo` 按 Switch ID `0..3` 绑定 `sw-0`..`sw-3`（最多 4 路；应对 USB 重枚举后 tty 名变化）；串口登录密码 `sudo@2025`
- **未指定 `--uart1`..`--uart4` 但写了 `--uart-cmd`**：自动扫描 `/dev/ttyUSB*` / `/dev/ttyACM*` 并按 Switch ID 映射；扫不到可用串口则本轮串口检查失败
- 示例：`"aer all 3,rst clr 10"` → 第一条 3s，第二条 10s，然后追加默认 `aer all 5`

### `aer all` 结果归档（抓 CE）

配置了串口检查（含默认追加的 `aer all`）时：

1. 本轮先把 `aer all` 原始输出暂存到 `_serial_staging_<tag>_<i>/aer_all_sw-*.txt`
2. **本轮失败**：归档到 `anomaly_<tag>_<i>/aer_all_sw-0.txt` … `aer_all_sw-3.txt`（有几路串口就留几个）
3. **本轮通过**：删除 staging，不保留

## 链路异常诊断抓取

当 switchinfo / error_info 检出**降 gen、掉 lane、CE、掉卡**等时，best-effort 在日志目录下生成：

```text
artifacts/logs/reboot/<tag>/anomaly_<tag>_<i>/
  anomaly.json          # 异常摘要（switch / bdf / message）
  switchinfo.json       # 本轮 switchinfo 快照（若有）
  dmesg.txt
  aer_all_sw-0.txt      # 若本轮执行了 aer all（最多 sw-0..sw-3）
  aer_all_sw-1.txt
  aer_all_sw-2.txt
  aer_all_sw-3.txt
  ltssm_sw<i>_p<port>_<bdf>.txt
  fwlog_sw<i>_cur.bin   # fwlog cur，仅 .bin
```

- LTSSM：按 Port↔BDF 映射抓取；Root Port 无直接映射时可回退 USP
- 抓取失败只打 warning，不影响原失败判定

## switchinfo 策略相关参数

- `--ignore-gpu-link-speed` / `--no-ignore-gpu-link-speed`：默认忽略 **NVIDIA / AMD / Intel** GPU 链路组 `current_speed`（含其父 DSP / 同链 sibling；width 仍检查）
- `--ignore-link-speed`：忽略所有设备 `current_speed`（width 仍检查）
- `--ignore-mep-driver`：对 MEP 跳过 driver 检查
- `--switchinfo-speed-retries` / `--switchinfo-speed-retry-delay`：仅 link speed 不一致时的重试

远端 `switchinfo.py` 打出的 `speed/width not match`、`no driver found`、`ignored by link-speed policy` 等警告，经 `ssh` / `ssh_ops` 写入 reboottest **日志文件**（不仅出现在终端）。

## SSH 超时分层（B 策略）

- `--ssh-timeout`：连接 / banner / auth 阶段（底层 paramiko 三项均配置）
- `--cmd-timeout`：脚本、crosslink、串口、dmesg 等命令执行阶段（默认 120s，**不要**拿它当编译超时）
- `--wait-os-timeout`：`waitforos` 等待 OS ping+SSH 就绪的总超时；开机后等 SSH 时也会作为下限
- `--ipmi-status-timeout`：`ensure_power_status` 硬超时；等 OS 就绪时与 `--wait-os-timeout` 取较大值
- `--flash-timeout`：单路串口烧录超时（默认 1800s）；并行烧录时远端 SSH 预算为 `max(300, flash_timeout+300)`
- `--compile-timeout` / `lab_config.yaml` 的 `compile_cmd_timeout`：编译机上 clone/build/pack 的 SSH 预算（**默认 1800s / 30 分钟**）；也可用环境变量 `REBOOT_COMPILE_TIMEOUT` 覆盖。固件编译远超默认 `remotecmd` 120s，勿混用 `--cmd-timeout`
- `remotecmd_retry` 对 124（超时）/ 255（SSH 断连）**不再重试**，避免异常复跑假 PASS；script 阶段强制 retries=0

## 烧录入口：`flashfw_main`（仅烧录 + 重启检查）

与 `reboot_main` 命名对齐。**在执行机上跑**，经 SSH 操作 DUT。流程：上传固件 → 串口刷写 → DUT reboot → 版本检查。**不含** reboot 压测循环。

固件放到执行机本地（例如 `/tmp/`）。

### 固件输入（三选一，优先显式路径）

| 参数 | 说明 |
| --- | --- |
| `--fw-tar` | 执行机本地压缩包（`.tar.gz` / `.tgz` / `.tar` / `.zip`）：本机解压 → 找 `all_image*.bin` → 上传 DUT |
| `--fw-image-path1` .. `--fw-image-path4` | 执行机本地 `.bin` 或压缩包（对应 sw-0..sw-3，最多 4 路）；也可是 DUT 上已有绝对路径 |
| 未指定上述参数 | 走 `--git-or-svn`（git 编译 / svn 拉取）。拉取或编译失败则本次烧录失败，不回退其它目录里的旧包 |
| `--fw-branch` | **仅 git 编译**：短名即可（默认 `master`），自动对应 `remotes/origin/<name>`；clone 后强制 checkout 并举证 `HEAD == remotes/origin/<name>`，不存在或切不过则**编译前失败**。job YAML 写 `fw_branch` |

> `./build-platform.sh <platform> ...` 的第一个参数是 `--platform`，**不是** git 分支；分支是否切成功看日志里的 `[fw-git] proven_branch=...` / `branch switch proven`。

### 串口与校验

- **UART**：默认自动映射（复用 reboot 的 `resolve_uart_map`），一般**不需要** `--uart1/--uart2`
- **数量**：烧录前重新统计带内 `diagnostics --list` 的 Switch 数，以及串口 `devinfo` 真正应答的口数。没有串口设备时，带外烧录记为 skip。串口少于带内时按串口异常停止。只有单独跑带外烧录时，才允许带内少于或等于串口，并按串口继续烧录；烧录后若带内仍看不到该 Switch，改用串口 `devinfo` 核对版本。workflow 带外烧录在有串口时要求带内 Switch 正常且数量与串口一致（reboot 压测的串口检查仍宽松）
- **基线**：workflow 在 `switchinfo_baseline` 生成一次 `switchinfo_std.json`，后续步骤共用这一份，不再另采。采集前先唤醒 GPU 链路。设备还在树上但实时配置空间不可用、PCIe 类型读不出，或该形成链路的端口宽度为 x0 / 未读到，基线不生成。测后对比使用同一条不可用规则。单独跑入口时，测试前先唤醒再采一份 switchinfo，有同样问题就停测；测试后再唤醒、对比，并检查设备是否仍可用。采集顺序与单独跑 reboot 相同：先采 switchinfo，再建 `port_bdf`，再把双上行的 USP 序号改写成 diagnostics Index，然后发布。Switch 带内异常（看不到 Switch）时不生成。有串口时可以对比；串口看到的 Switch 多于带内则不生成。没有串口时不拿串口数量判定
- **版本**：镜像偏移 `0x1000` 读期望版本（按核心 `N.N.N.N` 比对）
- **SSH 超时**：烧录远端会话 `max(300, flash_timeout+300)`，与 `--flash-timeout` 区分；git 编译另见 `--compile-timeout`
- **`--cfg`**：包内仅一种配置 → 不筛选；多种（任意 `cfgN`，兼容新旧目录/文件名）→ 默认 `cfg1`。多 sw 按路径/文件名 `swN` 配对；仅一个 `all_image` 时各 switch 共用

### 调用方式

```bash
# 本地包烧录（正式入口，与 reboot_main 同风格）
python3 sanitytest.py flashfw_main \
    192.168.10.175 root 1 \
    --fw-tar /tmp/huazhi_yunduv_release_20261014.tar.gz \
    --tool /opt/diagnostics_release_ubuntu_x86_64_20260717/diagnostics \
    --release release \
    --flash-timeout 1800

# 编译机 git 拉源码编译后再烧（需 lab_config.yaml 中 compile_* 账号正确）
python3 sanitytest.py flashfw_main \
    192.168.10.175 root 1 \
    --git-or-svn git \
    --fw-branch huazhi \
    --platform huazhi --projectname yunduv \
    --release release \
    --compile-timeout 1800

# 等价
bash scripts/run_flashfw.sh HOST USER PASS --fw-tar /tmp/xxx.tar.gz --tool /opt/.../diagnostics
# 或直接模块：python3 flash_fw/flashfw_main.py HOST USER PASS ...
```

### 烧录链路关键保证

1. 执行机本地 `--fw-tar` / `--fw-image-path*` → 解压/上传 DUT
2. Flash：没有串口设备时带外烧录记为 skip。串口少于带内则按串口异常停止。只有单独烧录允许带内少于或等于串口；workflow 有串口时要求带内与串口数量一致
3. 未指定本地固件时 SVN/git 必须拿到本次对应包；失败则停止，不烧 `artifacts/build/latest` 里的旧包
4. 并行烧录 SSH 超时覆盖整段 `--flash-timeout`；git clone/build/pack 使用 `compile_cmd_timeout`（默认 1800s）
5. git：`--fw-branch`（默认 master）→ `remotes/origin/<branch>`；编译机命令一律 `bash -c "..."`（登录壳可能是 sh/csh）
6. 烧录后：`reboot_and_wait_os(after_flash=True)`（有 BMC 优先 IPMI power cycle，并举证 boot_id）→ 版本检查

## 前置检查（preflight）

`flashfw_main` / `reboot_main` 在烧录或压测循环前跑 `stress/reboottest/preflight.py`，失败直接退出（不进入长流程）：

| 检查 | 说明 |
| --- | --- |
| 控制器 PATH 工具 | **一律**检查 `ping`；cold/AC 强制 `ipmitool`；AC 强制 `snmpset`（`snmpget` 可选告警）；warm/PC 对 `ipmitool`/`snmp*` 只做可选探测日志 |
| SSH + `boot_id` | DUT 可登录且能读 boot_id |
| DUT PATH 工具 | `ipmitool` 可选探测（SEL clear 用；缺失只告警） |
| 模式参数 | cold 要 BMC；ac 要 BMC+PDU |
| BMC 会话 | **仅 cold/AC 强制**（控制器已有 `ipmitool`）；warm/PC 有凭据时可选探测 |
| PDU | ac：`snmpset` + ping + 只读 snmpget（不 OFF/ON） |
| `--uart*` | 显式路径在 DUT 上 `test -c` |
| `--script` | 整段当远端 shell 命令（可带参数）。只解析/检索**第一个程序 token**；路径在 DUT 上不存在时按 **basename** 自动搜索（PATH → find），找到后**原参数复用**；多候选歧义则前置失败 |

### Lane margin（工程内副本，便于 reboot 使用）

工程内：`comm/lane_margin_test.py`（有串口时复用同目录 `serial_check.py` / `resolve_uart_map.py`）。  
无串口设备，或 UART 映射为空 / 某片 Switch 没有串口时，改用 diagnostics 带内 `rxm -s <stn> -p <port> -l 0xff -r <rec>`（USP rec=6，DSP/Fab rec=1）。阈值与报告和串口路径相同。默认按 Switch 串行；需要时再加 `--parallel`。  
外置 `/autotest/lane_margin_test` **保持独立、互不影响**；reboot 默认用工程内副本。

- **fabric**：开测前用 `port all` 检查是否已有 F-USP/F-DSP。已设置则直接测，不再 `cs set`。未设置时默认按 `auto` 做 `cs set`，再测；`--crosslink` 或 job 的 `crosslink` 可换成 json 或六个整数。只有一片 Switch 时不配 fabric。默认 `auto` 时，如果机型没有 fabric 功能、`cs get` 没有可用 port，则忽略并继续测；`cs set` 失败仍算失败。其它要配 fabric 的步骤同样先检查，已设置则不重配
- **随 reboot 收集**：`--lane-margin` / `--no-lane-margin`（默认关闭）；每轮 OS 起来并完成 post-check 后执行
- 结果：`<log_dir>/lane_margin/iter_<n>/`；**失败只告警**，不判本轮 reboot 失败
- job YAML：`lane_margin: true`（仅开关压测内收集）
- **独立入口**（不跑 reboot 循环）：
  ```bash
  python3 sanitytest.py lane_margin_main HOST USER PASS
  python3 sanitytest.py run --job /path/job.yaml --entry lane_margin_main
  bash scripts/run_lane_margin.sh --host HOST --user root --password PASS
  python3 comm/lane_margin_test.py --host 192.168.10.175 --user root --password 1
  ```
  独立结果默认：`artifacts/logs/lane_margin/lane_margin_<ip>_<YYYYMMDDHHMMSS>/`（含 `result.json` / `summary.json`）

## 常用入口与参数

### 固件产品目录（git / svn）

按「平台 + 项目」维护在 `comm/config/fw_products.yaml`（可用 `REBOOTTEST_FW_PRODUCTS` 覆盖路径）：

| --platform | --projectname | SVN（相对 `lab_config.yaml` 的 `svn_url`） |
| --- | --- | --- |
| yunxi | yunduv | `fw_versions/yunxi/yunduv/{release}` |
| huazhi | yunduv | `fw_versions/huazhi/yunduv/{release}` |
| lenovo | yunduv | `fw_versions/lenovo/yunduv/{release}` |
| yunduh | h144 / h104 | `fw_versions/yunduh/h144\|h104/{release}` |
| swb02 | yunduv | `fw_versions/SWB02/yunduv/{release}` |

git：同一仓库 URL，但**每次编译用独立 `work_dir`**（`{repo}__{run_id}`），clone/build/pack 互不踩目录；拉回本地后清理远端该目录。编译脚本两条（见 `defaults.git.build_cmd`）：

- 默认：`./build-platform.sh <platform> <project> all <release|debug>`
- `--platform asic`：`./build-firmware.sh all <project> <platform> pack all <release|debug>`
- pack：非 asic 打整个 `platform/output`；asic 打 `work_dir/output`

本地产物落在 `artifacts/build/runs/<run_id>/`，`artifacts/build/latest` 指向最近一次成功结果，只作本机留存，不作为 SVN 失败后的烧录来源。

**编译机与账号**（`comm/config/lab_config.yaml`）：

| 键 | 含义 |
| --- | --- |
| `compile_ip` / `compile_username` / `compile_password` | 执行机 SSH 登录编译机；密码变更后必须同步改这里，否则 `AuthenticationException` / `source compile fail` |
| `compile_cmd_timeout` | clone/build/pack SSH 超时秒数，默认 `1800`（可用 `--compile-timeout` / `REBOOT_COMPILE_TIMEOUT` 覆盖） |
| `git_ip` / `git_user` | 编译机上 `git clone ssh://{git_user}@{git_ip}:29418/...`（需编译机侧已配好对该 git 的密钥） |
| `svn_url` | svn 根地址 |
| `diagnostics_tools` | 默认 diagnostics 包名（唯一配置处；zip 只放 `comm/tools/`） |

svn 路径按平台/项目分别维护。

### 工具名约定（统一搜索）

用户/job 只写**短名**或 diagnostics **包名**，由 `comm.tool_resolve` 补全：

1. 显式路径 → 2. 环境变量 → 3. 目录 glob → 4. 有限 walk  
多个同分候选 → **报错列出**，不静默选错。在**实际跑工具的那台机器**上解析（远端 DUT 先上传 `--tool`）。

已知名：`diagnostics` / `all_reduce_perf` / `nvbandwidth` / `p2pBandwidthLatencyTest` / `gpu_burn` / `iperf3` / `nccl_home`。模板：`comm/config/tools.example.yaml`。

入口的 CLI 选项在 `comm/cli_options.py` 统一维护，按组组合：

| 选项组 | 内容 | 使用入口 |
| --- | --- | --- |
| `tool_uart_options` | `--tool` / `--uart1`..`--uart4` | flashfw / reboot |
| `flash_options` | 固件路径 / platform / cfg / `--fw-branch` / `--flash-timeout` / `--compile-timeout` | flashfw |
| `reboot_core_options` | `--mode` / `--count` / `--fail-policy` / `--uart-cmd` / `--lane-margin` | reboot_main |
| `reboot_timing_options` | SSH/OS/PDU 时序与 switchinfo 开关 | reboot |
| `lane_margin_cli` | HOST/USER/PASS / `--local` / `--tool` / `--timeout` / `--output` / `--crosslink` | `lane_margin_main` |
| `gpu_perf_cli` | HOST/USER/PASS / `--local` / `--tool` / `--quick` / `--scenarios` / `--crosslink` | `gpu_perf_main` |
| `lt_stress_cli` | `--suite` / `--tool` / `--local` / `--companion` / `--extra` | `lt_stress_main` |

### 1. `flashfw_main`（仅烧录）

见上一节；对应 `flash_fw/flashfw_main.py` / `sanitytest.py flashfw_main`。

### 2. 烧录 + warm / DC / AC（workflow）

`flash_reboot_main` 已去掉。烧录后再跑多种重启，用 `comm/config/workflow_sanitytest.yaml`：`flash` → `switchinfo_baseline` → `reboot_warm` / `reboot_dc` / `reboot_ac`。不需要的 step 设 `enabled: false`。

| 模式 | step | 含义 | 额外参数 |
| --- | --- | --- | --- |
| `warm` | `reboot_warm` | 仅 OS soft `reboot`（不会 IPMI power cycle） | — |
| `cold` / `dc` | `reboot_dc` | soft `poweroff` → 确认 off → IPMI/上电 | BMC |
| `ac` | `reboot_ac` | 关机 → PDU OFF/ON → 上电 | BMC + PDU |

`stop_on_fail` 默认 **false**：普通步骤 FAIL（例如 reboot 跑完次数，但有非致命失败）仍继续后续。下面几项始终停掉后面的步骤，与这个开关无关：

- `flashfw_main` 失败
- 采基线时 Switch 带内异常，或有串口且串口看到的 Switch 多于带内（不生成 `switchinfo_std.json`）
- reboot 命中强制停测（`script` / 掉卡 / `host_not_up` / IPMI·PDU 失败等；该步退出码 2），或 reboot 前置检查失败
- 某步测后的 switchinfo 门禁命中强制停测（掉 SW/EP），或门禁没做成（没有基线、基线拷贝/推送失败）。width、driver、CE、速率只让这一步失败；下一项开测前必须复查，复查仍不健康则停测。测后始终对比当次基线。结论缺失、过期或不健康时，下一项开测前做完整复查；否则只检查基线里需要形成链路的端口是否仍能读到配置和宽度，这项检查失败再做完整复查。烧录和 crosslink 会把结论标为过期。成功的 reboot_main 若已经对比过 switchinfo，可以把结论记为健康；失败的 reboot 保持过期

要任何一步失败都停，写成 `stop_on_fail: true`。

```bash
python3 sanitytest.py run --job comm/config/workflow_sanitytest.yaml
```

### 3. `reboot_main`（仅 reboot 压测）

```bash
python3 sanitytest.py reboot_main --help
# 或
python3 stress/reboottest_asic.py \
    HOST USERNAME PASSWORD [BMC_IP BMC_USER BMC_PASS] [PDU_IP PDU_PORTS] \
    --mode warm|cold|ac --count N --fail-policy stop|continue \
    --uart-cmd "aer all 3,rst clr 10" \
    --diag-tools diagnostics_debug_ubuntu_x86_64_20260130 \
    --ignore-gpu-link-speed
```

仅写 `--uart-cmd`、不写 `--uart1`..`--uart4` 时，会自动扫串口并按 Switch ID `0..3` 映射。

`reboot_main` 已暴露：`--uart-cmd` / `--uart1`..`--uart4`、`--fail-policy`、`--ssh-timeout` / `--cmd-timeout` / `--wait-os-timeout` 等。

`--crosslink` 指向 json 时与 FUN_023 共用同一套路径：控制端按指定路径查找 `.json`，找到则上传到 DUT `/var/tmp/crosslink.json`，DUT 对该路径 `cs set`。`/var/tmp` 重启后仍保留。控制端没有、但 DUT 上该指定路径存在，则直接用 DUT 上的文件。不搜索其它目录。workflow 里 reboot 复用顶层 `crosslink` 的配置文件或参数。`reboot.crosslink` 或该 reboot 步自己的 `crosslink` 可以覆盖。重启后 fabric 已清除，再按这份配置设置。单独跑 reboot 时，不写 `--crosslink` 就不配置 fabric。

### 4. `lane_margin_main`（仅 lane margin）

不跑 reboot 循环，直接对 DUT 做一次 PCIe lane margin。开测前检查 fabric；未设置时默认按 `auto` 配置后再测。默认 `auto` 时，如果机型没有 fabric 功能、`cs get` 没有可用 port，则忽略并继续测；`cs set` 失败仍算失败。**`--tool` 与 reboot/flashfw 相同**（默认 lab 配置包名）；远端会先上传该包，固定用 `/home/<pkg>/diagnostics`，不自动挑其它版本。压测内 `--lane-margin` 同样绑定本轮 `--tool`。

```bash
python3 sanitytest.py lane_margin_main 192.168.10.175 root 1
python3 sanitytest.py lane_margin_main HOST USER PASS --tool <包名>
python3 sanitytest.py lane_margin_main --local --tool /home/.../diagnostics
bash scripts/run_lane_margin.sh HOST USER PASS --tool <pkg>
bash scripts/run_job.sh /path/job.yaml --entry lane_margin_main
```

### 5. `gpu_perf_main`（GPU 性能测试）

工程内副本：`gpu_perf/`（外置 `/autotest/gpu_perf` 不动）。`--tool` 写入 `diag_home`，与 reboot 共用 diagnostics。开测前先用 `port all` 检查 fabric。已有 F-USP/F-DSP 则不再 `cs set`。未设置且未写 `--crosslink` 时与 lane margin 相同，默认 `auto`：按当次 `cs get` 选空闲口再 `cs set`，不用 diagnostics 目录里的固定 `crosslink.json`。`nofabric` 场景仍会关掉 fabric，测完再按开测前状态恢复。完整跑约 1–2 小时，调试加 `--quick`。NVIDIA 在 warmup 之后、H2D/D2H 前后采 PCIe 快照：负载后 Width 须达到链路最小能力；当前 Gen 为 Gen1 且低于链路最小 speed cap 时按空闲降速，不单独失败；Gen2 及以上仍低于该 cap 则失败。Width 前后不能下降，掉到 Gen1 以外的 speed 下降也失败，replay 增量默认不超过 10。H2D/D2H、同 Switch D2D 读和同 Switch P2P 默认按该卡到根端口路径上的最小 speed cap 理论带宽 × `--pcie-theory-pct`（默认 65）判定，不用空闲后的 current Gen。D2D 写会降频，只记录带宽，不按这个比例失败；读不到链路或 MPS 时回退 `40 GB/s`。显式 `--h2d-min` / `--d2h-min` / `--d2d-min` / `--p2p-min` 仍按绝对 GB/s。`--skip-pcie-path` 可关掉链路检查，带宽回退 40 GB/s。

```bash
python3 sanitytest.py gpu_perf_main 192.168.10.175 root 1 --quick
python3 sanitytest.py gpu_perf_main HOST USER PASS --pcie-theory-pct 70
python3 sanitytest.py gpu_perf_main HOST USER PASS --scenarios sw4,nofabric --no-fabric
python3 sanitytest.py gpu_perf_main --local --quick          # 在 GPU 机本机跑
bash scripts/run_gpu_perf.sh HOST USER PASS --quick
bash scripts/run_job.sh /path/job.yaml --entry gpu_perf_main
```

结果：远端日志拉回 `artifacts/logs/gpu_perf/gpu_perf_<YYYYMMDDHHMMSS>/`；本机默认同目录。细项进 `result.json.cases[]`；平台回写靠 step 上的 `case_map`（见 §8）。

### 6. `lt_stress_main`（LT / mixed / multi 压测）

工程内：`lt_stress/`（外置 `/autotest/lt_loop_mix_stress/stress` 不动）。`mixed_stress`、`multi_stress`、`gpu_stab` 默认每 60 秒采集全部 Switch 温度（`pvt getall`）和频率（`sysinfo` 的 CPU/APB/XBAR）；有 GPU 时同时记录各卡温度。频率以首次采集值为基线，调试版本可以不是常见的 1.2GHz；低于基线只记日志，不影响执行。

```bash
python3 sanitytest.py lt_stress_main HOST USER PASS --suite lt_loop
python3 sanitytest.py lt_stress_main HOST USER PASS --suite mixed_stress
# 套件参数直接透传；HOST/USER/PASS 请写在套件参数前（或紧跟 --suite 后）
python3 sanitytest.py lt_stress_main HOST USER PASS --suite mixed_stress --duration 300
python3 sanitytest.py lt_stress_main --suite mixed_stress HOST USER PASS --duration 300
# 集合：顺序跑多个 suite（只上传一次），一次 FINAL RESULT 汇总
python3 sanitytest.py lt_stress_main HOST USER PASS --suite all
python3 sanitytest.py lt_stress_main HOST USER PASS --suite lt_loop,mixed_stress
# mixed 正常 + 杀进程 串行（可带共用 --duration）
python3 sanitytest.py lt_stress_main HOST USER PASS --suite mixed_stress_all --duration 300
python3 sanitytest.py lt_stress_main HOST USER PASS --suite mixed_stress_kill
python3 sanitytest.py lt_stress_main --local --suite multi_stress
bash scripts/run_lt_stress.sh HOST USER PASS --suite lt_loop
bash scripts/run_job.sh /path/job.yaml --entry lt_loop    # 自动 suite=lt_loop
```

### 7. 平台调用：共用 job YAML + 显式入口（推荐）

**一份** YAML 放 DUT/BMC/PDU/固件/modes/timings；入口不写在文件里，由 CLI 指定。未用到的段会被对应入口忽略。

模板：`comm/config/job.example.yaml`

```yaml
dut: { host: 192.168.10.175, username: root, password: "1" }
bmc: { ip: ..., user: ..., pass: ... }
pdu: { ip: ..., ports: "1,2" }
# tool 省略时用 lab_config.yaml 的 diagnostics_tools
timings: { wait_os_timeout: 1800 }
flash: { fw_tar: /tmp/xxx.tar.gz, platform: huazhi, projectname: yunduv }
# git 编译时：flash: { git_or_svn: git, fw_branch: huazhi, platform: huazhi, projectname: yunduv }
reboot: { mode: warm, count: 5 }   # reboot_main；多种模式用 workflow 的多个 step
```

```bash
# 平台推荐：共用 job + --entry
python3 sanitytest.py run --job /path/job.yaml --entry reboot_main
bash scripts/run_job.sh /path/job.yaml --entry flashfw_main
bash scripts/run_job.sh /path/job.yaml --entry reboot_main

# 或子命令名即入口（--job 写在子命令前；CLI 显式参数优先）
python3 sanitytest.py --job /path/job.yaml reboot_main
python3 sanitytest.py --job /path/job.yaml flashfw_main --fw-tar /tmp/other.tar.gz

# 环境变量指定 job 路径，入口仍要显式给
export REBOOT_JOB_CONFIG=/path/job.yaml
python3 sanitytest.py run --entry reboot_main
```

优先级：**CLI 显式参数 > job YAML > 代码/defaults 默认值**。  
编译机账号等实验室配置仍在 `comm/config/lab_config.yaml`（`--config`），与 job 分离。

### 8. workflow 编排 + 平台用例映射（`case_map`）

多入口串联用 `comm/config/workflow_sanitytest.yaml`（或自建 job 的 `workflow:`）。默认是自研 Switch 发布线：带外烧录、带内升降级、拓扑基线、crosslink、warm/DC/AC、独立 lane margin、`switch_stress` P0，然后 GPU / 网卡 / LT / 压测。`mixed_stress` 和 `multi_stress` 跑 GPU 压测时，switch 下有 NVMe 就同时做多盘压测和数据校验；switch 下网卡连通就同时做网络压测。套外盘压测或网络压测失败、掉盘或已测网卡掉线时，整场 GPU 压测立即停止。GPU 掉卡仍按各套件原来的掉卡规则处理。网络脚本仍按网线自动配对整机网卡。`crosslink` 写在顶层作为默认；某一步写了 `crosslink` 则该步覆盖顶层。开测先用 `port all` 检查 fabric：已有 F-USP/F-DSP 则不再 `cs clear` / `cs set`；未设置时才按该步生效值配置，然后采集基线。reboot 复用顶层 `crosslink` 的配置文件或参数。`reboot.crosslink` 或该步自己的 `crosslink` 可以覆盖。重启后 fabric 已清除，再按这份配置做 `cs set`，然后和基线比较。FUN_023 会主动 set/clear，结束后若 fabric 已不在，再恢复基线 fabric。流量步骤期间会监视 USP/DSP/EP 链路，中途掉 lane 即使恢复也判该步失败，并写出 `switch_faults.json`（Switch / Port / BDF）。GPU 及其父 DSP 的空闲降速不记为链路故障，掉 lane 仍失败。入口：

```bash
python3 sanitytest.py run --job comm/config/workflow_sanitytest.yaml
# stop_on_fail 默认 false：普通 FAIL 继续；烧录失败、reboot 强制停测、switchinfo 掉卡或门禁未完成仍中断后续
```

**顺序：先定平台用例 → 写 `case_map` → 再跑；结果按 map 回写。**

| 概念 | 含义 |
| --- | --- |
| `item_id` | 脚本侧稳定子项（如 `gpu.sw4.d2h`），见 `case_item_catalog.yaml` |
| `case_id` | 平台用例编号（如 `TC-GPU-SW4-D2H`） |
| `case_map` | **`case_id → item_id`**（YAML / `CASE_MAP_JSON`） |
| `result.json` | 每步目录下机器可读结果；含顶层 `status` 与 `cases[]` |
| `workflow_result.json` | 当次 workflow 一级目录总览 |

```yaml
- id: gpu_perf
  entry: gpu_perf_main
  case_map:                          # 先制定，方向：平台 → 脚本
    TC-GPU-SW4-D2H: gpu.sw4.d2h
    TC-GPU-SW4-P2P-UNI: gpu.sw4.p2p_uni
    TC-GPU-SW4-NCCL-AR: gpu.sw4.all_reduce_perf
```

写入规则（`comm/result_contract.apply_case_map`）：

1. 有 `case_map` → **按 map 顺序**生成 `cases[]`（查本次跑出的 item 填 `status`）
2. map 声明了但本次未产出该 `item_id` → 该条 `ERROR`（`item_id not produced by this run`）
3. 跑出但未映射的项 → 仍追加进 `cases[]`（`case_id: null`），平台可忽略
4. reboot 等无细项：`case_id: TC-A,TC-B`（逗号）→ 两条 `cases[]` 共用同一次 `shared.run` 结果

兼容：旧写法 `gpu.sw4.d2h: TC-…`（item→case）会自动翻转。完整约定见 `docs/PLATFORM_CONTRACT.md` §3.4。

### 9. 常用 shell 脚本

- `scripts/run_job.sh` → `sanitytest.py run --job FILE --entry …`（平台）
- `scripts/run_flashfw.sh` → `flashfw_main`（仅烧录）
- `scripts/run_reboot.sh`：仅 reboot 单模式压测
- 烧录 + 多种重启：`python3 sanitytest.py run --job comm/config/workflow_sanitytest.yaml`
- `scripts/run_lane_margin.sh` → `lane_margin_main` / `comm/lane_margin_test.py`
- `scripts/run_gpu_perf.sh` → `gpu_perf_main` / `gpu_perf/run_gpu_perf.py`
- `scripts/run_lt_stress.sh` → `lt_stress_main` / `lt_stress/`
- `scripts/cleanup_workspace.sh`：清理缓存与临时文件

## 产物与日志

- 默认根目录：`artifacts/`，可通过 `REBOOT_ARTIFACTS_DIR` 覆盖
- **时间戳**：一律 `YYYYMMDDHHMMSS`（`comm.logger.run_stamp()` / `result_contract.run_stamp()`），禁止 `%Y%m%d_%H%M%S`
- **机器可读结果**（平台以它为准，勿扫历史目录 mtime）：
  - 单入口 / 每 workflow step：当次日志目录下的 `result.json`（`status`: `PASS|FAIL|ERROR|SKIP`，可选 `cases[]`）
  - workflow 一级目录：`workflow_result.json` + `steps/<step_id>/…`
- **workflow 内日志**必须落在 `WORKFLOW_RUN_DIR/steps/<step_id>/`（`resolve_run_log_dirs`），不要再写到 `artifacts/logs/<其它分类>/`
- 单独跑 reboot 时日志目录：`artifacts/logs/reboot/<tag>/`（或现场等价路径），通常含：
  - logger 文本（`.log`，含远端 switchinfo 警告/错误行）
  - `result.json`（入口结束由 `_emit_final_verdict` 写出）
  - `error_info.json`、`error_msg_summary.json`
  - `switchinfo_*.json` / `switchinfo_std.json`
  - `host_inventory.txt` / `host_inventory.json`：测试初始化时抓取的系统版本与硬件信息（CPU/内存/磁盘/PCI/DMI；服务器含 FRU）
  - `iteration_report.xlsx` / `iteration_report.json`：每轮刷新的串口 CE + 问题汇总；Excel 含「运行概览/主机信息/PCI设备/硬件详情」等 sheet，会同步写入上述主机信息
  - `aer_captures/iter_<n>/`：每轮 `aer all` 原始输出（通过轮次也会保留）
  - `anomaly_<tag>_<i>/`：失败轮次的诊断归档（见上文）

依赖：生成 Excel 需要 `openpyxl`（`pip install openpyxl`）。
- 报告：`--report-file` 指定位置，结构为 `{host,tag,count,success_total,fail_total,error_code_summary,error_stage_summary,events[]}`
- 构建/固件（多人并行隔离）：
  ```text
  artifacts/build/runs/<run_id>/     # 每次 git/svn/--fw-tar 独立目录
    output.tar.gz / output/ / fw_extract/ / svn/
  artifacts/build/latest -> runs/<run_id>   # 最近成功，仅本机留存
  ```
  编译机远端为 `{repo}__<run_id>/`（如 `yundu__20261123…`，结束后删除）；勿多人共用旧固定 `yundu/` / `output/`。
- **日志横幅按入口区分**：`flashfw start` / `reboot stress test start` / `crosslink_fun start`
- **flash 每次执行独立目录**（与 reboot 一致）：
  ```text
  artifacts/logs/flashfw/flashfw_<host>_<YYYYMMDDHHMMSS>/
    flashfw_*.log
    result.json
    switch_inventory.json
    version_all
    devinfo_i0.txt / devinfo_i1.txt
  ```
  workflow 把 warm/DC/AC 分到 `steps/reboot_warm`、`steps/reboot_dc`、`steps/reboot_ac`，总结果在当次目录的 `workflow_result.json`
- **gpu_perf / net_perf** 子目录同样用无下划线 stamp：`gpu_perf_YYYYMMDDHHMMSS` / `net_YYYYMMDDHHMMSS`（ib 同理）；细项进 `result.json.cases[]`

> 同步代码到执行机时**不要覆盖** `artifacts/`、现场日志与 `nohup.out`。现场改过的 `comm/config/lab_config.yaml`（尤其 `compile_password`）也不要被仓库旧文件盖掉。

## 硬约束（Hard Constraints）备忘

GPU 套件的伴随压测只适用于专用 DUT。**未挂载的测试 namespace 仍然裸写（默认最多 4096 MiB，且不超过盘容量），会破坏已有数据**；不要接入需要保留数据的裸盘。已挂载的数据盘使用本次独占文件；无法确认系统盘、有分区而未直接挂载、有活动卷或 swap 的盘不裸写。

伴随网络只在计划内的 Switch 测试网口之间配对，不选择默认路由口、SSH 回程口、有全局地址或已加入上层网络设备的口。独立 `net_perf_main` 的协议矩阵不变；GPU 伴随场景在混载期间持续双向 TCP，盘持续写入，停止后再回读校验。`--companion auto` 在设备不存在时可仅运行 GPU；该 PASS 只代表实际启动的负载。严格验收用 `--companion require` 或入口别名 `switch_system_burnin`，并提供 `comm/config/dut_resources.yaml`（格式见 `dut_resources.example.yaml`）。清单声明目标 Switch、可裸写盘和专用打流口；运行时与实时拓扑核对，GPU、NVMe、网卡必须落在同一颗目标 Switch。缺清单、缺设备或路径不一致时，启动前记 `ERROR`。

每套件证据在 `companion/<suite>/plan.json` 与 `companion/<suite>/result.json`。入口 `result.json` 和同目录 `companion_index.json` 索引这些路径、判定原因和 `run_disk` / `run_net`。

`companion/<suite>/result.json` 记录 `overlap_s` 和 `gpu_window_s`。auto 模式的重叠仍是 GPU 套件存活期间，各盘块计数和网口流量标记同时有进展的采样窗口，不能当成三负载有效时长。require 模式启动前核对本轮 GPU、盘、网卡的现场 BDF 和上游路径。就绪阶段只等盘和网；GPU 套件启动后最多再等 300s，重叠窗口要求各目标 GPU 出现 PCIe 收发或利用率进展，这样 `gpu_burn` 这类计算阶段不会被当成空闲。`mixed_stress_kill` 改看 GPU 的 PCI 在位。require 按 GPU 开始工作后的窗口判定重叠，`gpu_stab` 允许最多提前 45s 收尾，其它套件允许 5s。远端 SSH 时限读取套件配置或场景时长，再加上准备、收尾和余量，不再固定停在 24h；超时会按当次 `suite.pid` 停掉 DUT 负载。`--local` 且清单里只有一台 DUT 时，可以不写 host。连续 60s 无共同进展失败，准备与收尾分别限时 300s、150s。DUT 侧环境变量 `COMPANION_MAX_SECONDS` 可设置 GPU 混载阶段的硬时限。显式 `--resource-inventory` 只读取该文件，文件不存在或不可读时不改用其它清单。require 缺少可解析的本轮 `plan.json` 或 `result.json` 时记 `ERROR`，原因是验收证据不足。

- BMC SEL 清理：每个 mode 开始前远端 `ipmitool sel clear` 一次（best-effort）；PC/无 BMC 失败只告警，不中止测试
- **warm ≠ DC**：warm 只发 soft `reboot`，失败不升级 IPMI power cycle；DC/AC 才走 BMC/PDU
- soft `reboot` / `poweroff`：明文命令 + 足够 SSH 预算（勿再用短超时误杀）；压测用前后 `boot_id` 举证重启
- AC cycle：断电前确认 `chassis policy always-on`（读回 chassis status）。PDU ON 后先等 chassis 自己起来；整段窗口仍是 off 时，BMC 已经起来，再补一次 `power on`。多 port `snmpset ON` 不插间隔
- `host_not_up`（wait_os 超时）与 `boot_id_failed`（boot_id 读不到）一律按致命错误处理
- 任何阶段 rc 为 124/255 视为不可恢复，不参与后续重试判定
- 控制器 `ipmitool`：**仅 cold/AC 前置强制**；warm/PC 可不装
- **用例主键**用 `case_id` / `case_ids` / `case_map`（或 `TEST_CASE_ID`），不要用目录名或脚本路径
- **判定**以当次 `result.json` / `workflow_result.json` 为准，禁止扫历史日志「最新 mtime」
