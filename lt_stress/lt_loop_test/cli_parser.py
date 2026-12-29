"""Argument parser for pcie_lt_test. Stdlib only, so --help can import it."""
import argparse


def build_parser():
    parser = argparse.ArgumentParser(
        description="PCIe Link Training Loop Test - Unified Entry (Intel lt_loop Type0~7)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
端口类型说明:
  DSP - Downstream Port (Switch/Root Complex 下游端口)
  USP - Upstream Port (Switch 上游端口)
  EP  - Endpoint (终端设备如 GPU/NIC)

测试模式 (mode 编号严格对应 Intel lt_loop Type0~7):
  0  - Type0 SBR (Secondary Bus Reset)          - Bridge Control bit6
      DSP: 只复位该端口下游 EP；unbind 后 rescan/D0/bind，检查 DSP 可读且下游恢复
      USP: 复位整棵 Switch 树；需 pci=assign-busses。只断言配置空间
           （USP 可读、rescan 前外设 EP 掉线、rescan 后 DSP/EP 配置空间回来）。
           不恢复 GPU/NVMe 功能（MMIO 常仍为 0xff，需 reboot）
  1  - Type1 Basic Link Retrains                - Link Control bit5 Retrain
  2  - Type2 Link Enable/Disables                - Link Control bit4 Disable
  3  - Type3 D3hot (PM L1)                     - PMCSR bit1:0 PowerState
      DSP: 先 unbind 下游驱动，只写下游 EP 的全部分功能，DSP 保持 D0，回到 D0 后 bind；USP: 先 unbind 下游 EP，只写 USP 自身
  4  - Type4 TxEq Retrains (Gen3/4/5)          - Secondary PCIe Ext Cap PerformEq
      每档 Gen1 置 PerformEq（不等自清）→ Gen3/4/…/Max → 等自清（重点测 EQ；纯切速见 Type5）
  5  - Type5 Speed Change (Gen1-Gen5)           - LinkCtl2 TargetSpeed + Retrain
  6  - Type6 Speed Change (Gen1↔Max Only)     - Gen1↔Max 上下切路径
  7  - Type7 ASPM L1 Check                     - Link Control bit1:0 ASPM=L1

  链路检查：仅当 LnkCap 报 DLLLARC 时才要求 DLL Active（部分 USP 无 DLLLARC）。

DSP 测试示例:
  # 测试 Switch DSP (如 0000:03:00.0)
  sudo %(prog)s -d 0000:03:00.0 --port-type DSP 0

  # 自动检测端口类型并测试
  sudo %(prog)s -d 0000:03:00.0 --auto-detect 0

  # 测试 Root Port - 跑 Intel 8项 Type0~7
  sudo %(prog)s -d 0000:00:01.0 --port-type DSP --all
        """,
    )
    parser.add_argument("--config", default="", help="配置文件路径（支持 JSON/TOML；默认可放 lt_loop_config.json，勿命名为 config.json 以免与 diagnostics 冲突；命令行优先）")
    parser.add_argument("mode", nargs="?", type=str, help="测试模式（0-7，逗号分隔例如 0,1,2,3,4,5,6,7 或用 --all")
    parser.add_argument("-d", "--device", action="append", required=False, help="目标 PCIe 设备 BDF（可重复指定或用逗号分隔，支持传入文件路径或 @file 读取列表）。下游全是 Switch 虚拟功能(205e:0000/0010/0020/0030)的 DSP 会跳过；级联 Switch 会测")
    parser.add_argument("-s", "--socket", type=int, default=0, help="Socket 编号")
    parser.add_argument("-p", "--port", type=int, default=0, help="Port 编号")
    parser.add_argument("-n", "--count", type=int, default=None,
                        help="每个测试模式的循环次数；未指定时默认 Type5/6=100、其他模式=10")
    parser.add_argument("--port-type", choices=["DSP", "USP", "EP"], default="EP",
                        help="端口类型 (默认: EP)")
    parser.add_argument("--auto-detect", dest="auto_detect", action="store_true", default=True,
                        help="按 PCIe Exp Flags 自动识别 DSP/USP/EP（默认开启，Switch 测试建议保持）")
    parser.add_argument("--no-auto-detect", dest="auto_detect", action="store_false",
                        help="禁用端口类型自动识别，强制使用 --port-type")
    parser.add_argument("--all", action="store_true", help="运行所有测试")
    parser.add_argument("-l", "--list", action="store_true", help="列出测试模式")
    parser.add_argument("--log-dir", default="./logs",
                        help="日志根目录（默认 ./logs；每次运行自动创建 logs/YYYYMMDDHHMMSS/；"
                             "若已是当次 stamp 目录则不再嵌套）")
    parser.add_argument("-j", "--jobs", type=int, default=1,
                        help="并行执行的 device 数（默认 1=全模式串行；0=全部 device 并行；N=最多 N 路）")
    parser.add_argument("--parallel", action="store_true", default=False,
                        help="多 device 全并行（等价于 -j 0）；默认 -j 1 串行。Type0/Type3 也由 -j 控制")
    parser.add_argument("--iperf-script", default="./iperf_press.sh", help="网卡打流脚本路径（mode!=2 时运行）")
    parser.add_argument("--iperf-local-bdf", default="", help="iperf 本机网口1 的 BDF (例如 0a:00.0)")
    parser.add_argument("--iperf-peer-bdf", default="", help="iperf 本机网口2 的 BDF (例如 0a:00.1)")
    parser.add_argument("--iperf-base-ip", default="192.168.200", help="iperf 使用的网段前缀，例如 192.168.200（会使用 .1/.2）")
    parser.add_argument("--iperf-prefix-len", type=int, default=24, help="iperf IPv4 前缀长度")
    parser.add_argument("--iperf-port", type=int, default=5201, help="iperf3 端口")
    parser.add_argument("--iperf-time", type=int, default=30, help="iperf3 单次时长(秒)(-t)")
    parser.add_argument("--iperf-parallel", type=int, default=1, help="iperf3 并发流数量(-P)")
    parser.add_argument("--iperf-interval", type=int, default=1, help="iperf3 每轮间隔(秒)")
    parser.add_argument("--iperf-reverse", action="store_true", help="iperf reverse 模式(-R)")
    parser.add_argument("--iperf-keep-netns", action="store_true", help="iperf 脚本退出后保留 netns")
    parser.add_argument("--no-iperf", dest="use_iperf", action="store_false", default=True,
                        help="完全禁用 iperf 打流（即使 iperf_local_bdf/peer_bdf 已配置也跳过）")
    parser.add_argument("--stop-xorg", dest="stop_xorg", action="store_true", default=True, help="测试前尝试停止 Xorg/Xwayland/display-manager（默认开启）")
    parser.add_argument("--no-stop-xorg", dest="stop_xorg", action="store_false", help="不停止 Xorg/Xwayland/display-manager（可用于桌面环境下运行）")
    parser.add_argument("--auto-devices", action="store_true",
                        help="自动发现 switch 上带外设的 DSP（不含 USP）。"
                             "默认 vendor 205e，device id 不限（排除虚拟功能 0000/0010/0020/0030）")
    parser.add_argument("--auto-usp", dest="auto_usp", action="store_true", default=False,
                        help="自动发现 USP（可单独使用；与 --auto-devices 同时指定则先跑 DSP 再跑 USP。"
                             "USP 测试会影响下游 EP）")
    parser.add_argument("--switch-vendor-id", default="205e", help="switch vendor id (hex)，用于 --auto-devices/--auto-usp")
    parser.add_argument(
        "--switch-device-id",
        default="",
        help="switch device id (hex)，用于 --auto-devices/--auto-usp。"
             "留空则匹配该 vendor 下除虚拟功能以外的全部型号（5104/5144/5048 及后续）。"
             "要收窄时写一个或逗号分隔多个，例如 5104,5144,5048",
    )
    parser.add_argument("--min-auto-dsp", type=int, default=1,
                        help="--auto-devices 时 DSP 数量下限（少于则报错，默认 1；不含 USP）")
    parser.add_argument(
        "--diagnostics",
        default="",
        help="Switch diagnostics 路径；留空则用 comm/tools 里 "
             "lab_config.yaml diagnostics_tools 指定的包（自动解压），"
             "其次 DIAG_HOME / DIAGNOSTICS_BIN / 系统常见路径",
    )
    parser.add_argument(
        "--ltssm-on-fail",
        dest="ltssm_on_fail",
        action="store_true",
        default=True,
        help="失败时 dump LTSSM + fwlog cur 到会话目录（默认开启，需本机有 diagnostics）",
    )
    parser.add_argument(
        "--no-ltssm",
        dest="ltssm_on_fail",
        action="store_false",
        help="禁用 Port↔BDF / LTSSM / fwlog 映射与失败 dump",
    )
    parser.add_argument(
        "--port-bdf-json",
        default="",
        help="当次 workflow 的 port_bdf.json。给出则不再现场重建 Port↔BDF",
    )
    parser.add_argument(
        "--uart-map-json",
        default="",
        help="当次 uart_map.json。给出则不再现场扫串口",
    )
    parser.add_argument(
        "--serial",
        dest="serial_enable",
        action="store_true",
        default=False,
        help="启用 Switch UART：自动识别 ttyUSB/ttyACM 对应哪个 Switch，"
             "LTSSM 优先走 lt_his（station=port all 的 Stn；id=port%%mod+1，mod=4/8）",
    )
    parser.add_argument(
        "--serial-port",
        default="",
        help="UART 设备：留空+--serial 则自动扫描；填 auto 同自动扫描；"
             "也可指定 /dev/ttyUSB0 作为候选。配置后 LTSSM 优先串口",
    )
    parser.add_argument(
        "--serial-baud",
        type=int,
        default=230400,
        help="UART 波特率（默认 230400，对齐 server_sanitytest / serial_check）",
    )
    parser.add_argument(
        "--serial-timeout",
        dest="serial_timeout_s",
        type=float,
        default=5.0,
        help="UART 读写超时秒数（默认 5）",
    )
    parser.add_argument(
        "--serial-password",
        default="sudo@2025",
        help="Switch UART CLI 密码（默认 sudo@2025，对齐 server_sanitytest）",
    )
    return parser
